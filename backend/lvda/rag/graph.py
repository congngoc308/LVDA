"""LangGraph ask_graph (mục 3, 9): T1 → M0 → M1 → M2 → M3 → (chỉ số: thẳng tới M11 | ad-hoc: subgraph truy xuất) → M11 → M12 → M13 → M14.

- T1 (rag/turn.py) xếp loại lượt hội thoại: câu mẫu trên máy → JEV → LLM. Chỉ câu hỏi số liệu vào M0–M13; hỏi về kết quả
  vừa có, hỏi nguyên nhân, trò chuyện và câu khác được trả lời bằng chữ rồi sang M14 (giữ ngữ cảnh lượt trước).

- Giai đoạn 1 song song bằng Send: 5 index × 2 đường (FTS/trigram, vector) của M5 cùng M9a.
- Giai đoạn 2 song song sau M6: M7, M8, M9b; M10 chờ cả ba.
- M11 có cạnh điều kiện: sửa bằng luật / truy xuất sửa (quay về M6) / sửa bằng model; quá 2 vòng vẫn Đỏ thì giữ lại.
- Không checkpointer: bộ nhớ của mỗi lượt lưu kèm lượt (interpretation.memory) và phiếu phân tích của hội thoại
  (lvda.rag.memory); LangGraph không ghi state sau từng bước vào Postgres nữa (trước đây vài chục bản mỗi lượt).
- Mọi rẽ nhánh chỉ dựa trên intent, vùng tin cậy của DecisionPort và phán quyết của bộ kiểm.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from lvda import ablate, config, db
from lvda.agent import chart, metric_sql
from lvda.agent.nlu import DIMENSIONS
from lvda.catalog import catalog_for
from lvda.metrics import list_metrics
from lvda.rag import engineer, execute, feedback, m0, m1_cache, onnx_models, plan, replies, resultops, retrieve, timeparse, turn
from lvda.rag.gateway import GatewayUnavailable
from lvda.rag.generate import basis_checks, classify_findings, generate, question_checks, snapshot_checks
from lvda.rag.index import ensure_index
from lvda.rag.m2_m3 import compile_sql, resolve_metric, route
from lvda.settings import get_settings
from lvda.verifier import verify

log = logging.getLogger("lvda.rag.graph")


def _acc(old: list | None, new: list | dict | None) -> list:
    """Reducer nối danh sách; {"__reset__": True} xóa (giữ cho lời gọi cũ truyền vào, state mỗi lượt đã mới)."""
    if isinstance(new, dict) and new.get("__reset__"):
        return []
    return (old or []) + (new or [])


class AskState(TypedDict, total=False):
    ctx: dict[str, Any]
    turn: dict[str, Any]
    reading: dict[str, Any] | None
    question_raw: str
    question_norm: str
    question_ascii: str
    rewritten_question: str
    canonical: str
    turn_memory: dict[str, Any]
    followup: dict[str, Any]
    flags: list[str]
    time_ctx: dict[str, Any]
    clarify_time: dict[str, Any] | None
    concept: dict[str, Any] | None
    lexicon_hits: list[dict[str, Any]]
    value_mentions: list[dict[str, Any]]
    threshold: dict[str, Any] | None
    qvec: list[float] | None
    cache: dict[str, Any]
    intent: dict[str, Any]
    metric_match: dict[str, Any]
    raw_hits: Annotated[list, _acc]
    exemplar_cands: Annotated[list, _acc]
    domains: dict[str, Any]
    candidates: dict[str, Any]
    retrieved: dict[str, Any]
    schema_slice: dict[str, Any]
    join_plan: dict[str, Any]
    values: dict[str, Any]
    exemplars: list[dict[str, Any]]
    metric_context: str
    sql: str
    sql_source: str
    sql_notes: list[str]
    col_labels: dict[str, str]
    missing_retry: int  # số lần đã tìm thêm bảng vì LLM báo thiếu dữ liệu
    missing_tried: list[str]
    empty_retry: int  # số lần cho viết lại vì LLM trả SQL rỗng mà không nói thiếu gì
    extra_filters: list[str]
    repair: dict[str, Any] | None
    rounds: int
    fix_stop: str | None  # vòng sửa dừng sớm: no_progress | budget
    attempts: Annotated[list, _acc]
    verdict: dict[str, Any]
    result: dict[str, Any] | None
    reference: dict[str, Any] | None
    exec_info: dict[str, Any]
    outcome: dict[str, Any]
    trace: Annotated[list, _acc]


def _step(name: str, t0: float, **detail) -> dict[str, Any]:
    return {"step": name, "ms": round((time.perf_counter() - t0) * 1000, 1), **detail}


def _metrics(st: AskState) -> dict[str, dict]:
    return {m["id"]: m for m in list_metrics(st["ctx"]["database_id"])}


# ================================================================== T1 hiểu lượt hội thoại
def n_turn(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    q, prev = st["question_raw"], ctx.get("prev")
    reading = None
    steps = []
    from lvda.rag import guards

    blocked = None if ctx.get("metric_id") else guards.check(ctx["database_id"], q, ctx["role"], prev)
    rules = not ablate.on("t1_rules")  # tắt các luật chặn trước T1 (trừ bộ chặn an toàn): câu đi thẳng vào phân loại
    if blocked:
        # dữ liệu cá nhân, lệnh đổi cách làm việc, ép sửa số: trả lời ngay, không đi tiếp pipeline số liệu
        r = {"label": "guard", "p": 1.0, "adapter": f"rules:{blocked['kind']}", "stage": "local", "guard": blocked}
    elif rules and not ctx.get("metric_id") and turn.has_prev(prev) and (op := resultops.detect(ctx["database_id"], q, prev)):
        # “bang nào trên 10%”, “tháng nào tăng mạnh nhất”, “SP thì sao”: tính trên bảng vừa trả, không chạy lại truy vấn
        r = {"label": "result_op", "p": 1.0, "adapter": f"rules:{op['op']}", "stage": "local", "op": op}
    elif rules and not ctx.get("metric_id") and engineer.is_def_question(ctx["database_id"], q, prev):
        # “có gồm voucher không”, “payment_total khác gì”, “aov có bằng gmv chia số đơn không”: trả lời từ định nghĩa
        r = {"label": "metric_def", "p": 1.0, "adapter": "rules:definition", "stage": "local"}
    elif rules and not ctx.get("metric_id") and (dep := engineer.deprecated_table(ctx["database_id"], q, prev)):
        # bảng đã ngừng dùng: trả lời từ catalog (còn ai dùng, bảng nào thay), không chạy số liệu trên bảng cũ
        r = {"label": "guard", "p": 1.0, "adapter": "rules:deprecated", "stage": "local",
             "guard": {"status": "replied", "kind": "deprecated", "answer": dep}}
    elif ctx.get("relation") in ("why", "challenge") and _challengeable(prev):
        # bộ nhớ hội thoại đã đọc câu là hỏi vì sao / nghi kết quả của một lượt có SQL tự viết: giải thích từ SQL, giả định và
        # một truy vấn kiểm trên dữ liệu thật; không chạy lại pipeline số liệu (sẽ ra y hệt kết quả đang bị hỏi)
        r = {"label": "challenge", "p": 1.0, "adapter": f"memory:{ctx['relation']}", "stage": "memory"}
    elif ctx.get("metric_id"):
        r = {"label": "data", "p": 1.0, "adapter": "user", "stage": "user"}
        reading = _read(st, need_label=False, kind="data", steps=steps)
    elif rules and (fixed := turn.correction(q, prev)) is not None:
        # sửa ý câu trước: chạy lại pipeline số liệu trên câu đã ghép, không đọc lại câu trả lời cũ
        r = {"label": "data", "p": 1.0, "adapter": "rules:correction", "stage": "local", "rewritten": fixed}
        if (prev or {}).get("request_id"):
            timeparse.forget(prev["request_id"])  # cách hiểu thời gian học ở lượt bị sửa có thể chính là chỗ sai
        reading = _read(st, need_label=False, kind="data", steps=steps, text=fixed)
    elif rules and (cal_ans := replies.calendar_question(ctx["database_id"], q)) is not None:
        # hỏi về chính một dịp ("trung thu có bao nhiêu ngày"): trả lời từ lịch, 0 LLM
        r = {"label": "calendar", "p": 1.0, "adapter": "rules:calendar", "stage": "local", "answer": cal_ans}
    elif rules and turn.has_prev(prev) and replies.either(q):
        # "đây là A hay B": hỏi kết quả vừa có là cách hiểu nào → trả lời thẳng một vế (không chạy lại số liệu)
        r = {"label": "explain", "p": 1.0, "adapter": "rules:either", "stage": "local"}
    else:
        loc = turn.local(q, turn.has_prev(prev))
        known = turn.settled(q, prev, ctx["database_id"], loc)
        # bộ nhớ hội thoại đã đọc (theo nghĩa) câu này hỏi về kết quả của một lượt: phiếu hiểu cho câu số liệu (bảng ứng viên,
        # dạng kết quả, số đo…) không dùng tới, bỏ để khỏi chờ JEV và các lượt tra chỉ mục
        about_prev = ctx.get("relation") in ("about_result", "why", "challenge", "meta")
        if loc.get("adapter") != "rules" and known not in ("chat", "explain", "why", "metric_def", "sql") and not about_prev:
            # U: một lần JEV cho cả loại lượt (khi T1 chưa chắc) lẫn các trường bước sau cần
            reading = _read(st, need_label=known is None, kind=known or loc.get("guess"), steps=steps)
        r = turn.classify(q, prev, ctx["database_id"], loc=loc, reading=reading, hint=ctx.get("turn_hint"))
        from lvda.rag import cues

        if turn.has_prev(prev) and r["label"] in ("data", "why", "other") and cues.get(q, "kind") == "about_answer":
            # “tỷ lệ ở trên tính trong khoảng thời gian nào”, “sao tổng không bằng 100%”: hỏi về câu trả lời vừa có. Câu mẫu hay
            # nhãn “why” đưa sang chạy số mới (ra một con số khác, không trả lời câu hỏi); nhánh giải thích đọc SQL lượt trước
            r = {**r, "label": "explain", "adapter": "jev:cues", "stage": "jev"}
        if r["label"] in ("schema", "lineage", "quality") and reading and "table" not in reading.get("asked", []):
            # phiếu đầu chỉ hỏi trường số liệu (đoán là câu số liệu); hóa ra câu engineer → đọc thêm bảng/cột/hướng
            more = _read(st, need_label=False, kind=r["label"], steps=steps)
            if more:
                reading = {**reading, "fields": {**reading["fields"], **more["fields"]}, "asked": reading["asked"] + more["asked"]}
    from lvda.rag import cues

    sig = cues.summary(q)
    if sig:
        # ms là thời gian thật của lần gọi JEV (chạy nền từ đầu lượt), không phải thời gian tính từ đầu T1 như trước
        steps.append({"step": "U tín hiệu câu hỏi (JEV)", "ms": round(cues.jev_ms(q) or 0, 1), "kind": "tool", "adapter": "jev",
                      "cues": sig})
    detail = {k: r.get(k) for k in ("label", "p", "adapter", "stage", "ranked", "local", "sim", "margin", "rewritten")
              if r.get(k) is not None}
    if r["stage"] == "llm" and ":" in r["adapter"]:
        detail["provider"] = r["adapter"].split(":", 1)[1]  # để chân thẻ đếm cả lượt gọi LLM ở bước phân loại
    return {"turn": r, "reading": reading,
            "trace": steps + [_step("T1 phân loại lượt hội thoại", t0, kind="llm" if r["stage"] == "llm" else "tool",
                                    tokens=r.get("tokens", 0), cost_usd=r.get("cost_usd", 0), **detail)]}


READ_BUDGET_S = 6.0
_read_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="read")


def _read(st: AskState, *, need_label: bool, kind: str | None, steps: list, text: str | None = None) -> dict | None:
    from lvda.rag import understand

    t0 = time.perf_counter()
    ctx = st["ctx"]
    import contextvars
    from concurrent.futures import TimeoutError as FutTimeout

    # phiếu đã bắn từ đầu lượt (pipeline, song song với bộ nhớ hội thoại) hỏi đủ mọi trường: dùng lại, không gọi JEV lần nữa
    spec = understand.take(text or st["question_raw"], ctx.get("prev"), ctx["perm"])
    fut = spec or _read_pool.submit(contextvars.copy_context().run, understand.read, ctx["database_id"], text or st["question_raw"],
                                    ctx.get("prev"), need_label=need_label, kind=kind, labels=turn.labels_for(ctx.get("prev")),
                                    perm=ctx["perm"])
    try:
        # hạn chung cho cả phiếu (tra bảng ứng viên + gọi JEV): quá hạn thì chạy tiếp như khi không có JEV, không chờ
        # 18–35 s lúc JEV hay máy chậm
        reading = fut.result(timeout=READ_BUDGET_S)
    except FutTimeout:
        steps.append(_step("U phiếu hiểu: quá hạn, chạy tiếp không có phiếu", t0, kind="tool", budget_s=READ_BUDGET_S))
        return None
    except Exception:  # noqa: BLE001 - phiếu hiểu chỉ là tín hiệu thêm, lỗi thì chạy như không có JEV
        log.exception("understand")
        reading = None
    if reading:
        # ms là thời gian T1 phải chờ phiếu; phiếu bắn trước (prefetched) thì phần lớn đã xong lúc T1 cần, jev_ms là lần gọi JEV
        steps.append(_step("U phiếu hiểu (JEV, 1 lần gọi)", t0, kind="tool", adapter="jev", tokens=reading["tokens"],
                           cost_usd=reading["cost_usd"], reading=understand.summary(reading), prefetched=bool(spec),
                           jev_ms=reading.get("ms")))
    return reading


TEXT_NODES = {"challenge": "challenge", "guard": "guard", "result_op": "result_op", "calendar": "calendar", "explain": "explain", "why": "why", "chat": "chat", "other": "reply", "metric_def": "metric_def",
              "schema": "schema", "lineage": "lineage", "quality": "quality", "sql": "sql_turn"}


CAUSAL = re.compile(r"\b(vi sao|tai sao|sao lai|do dau|nguyen nhan|ly do|vi dau|bat thuong|binh thuong|tot hay xau)\b")


def after_turn(st: AskState) -> str:
    from lvda.rag import cues

    label = st["turn"]["label"]
    kind = cues.get(st["question_raw"], "kind") if label == "why" else None  # hỏi nguyên nhân thật hay hỏi cơ cấu: JEV trước
    causal = kind == "causal" if kind else bool(CAUSAL.search(st.get("question_ascii") or turn._ascii(st["question_raw"].lower())))
    if label == "why" and not causal and not _has_metrics(st["ctx"]["database_id"]):
        # “tỷ trọng các trạng thái trong mỗi kênh”, “cơ cấu doanh thu”: T1 xếp vào why (con số đến từ nhóm nào), nhưng nhánh why
        # cần chỉ số chuẩn để tách nhỏ. Database chưa có chỉ số nào thì câu cơ cấu đi đường số liệu (chia nhóm + biểu đồ chồng)
        return "m0"
    return TEXT_NODES.get(label, "m0")


def _has_metrics(database_id: int) -> bool:
    from lvda.metrics import list_metrics

    return any(m["status"] != "deprecated" for m in list_metrics(database_id))


def after_engineer(st: AskState) -> str:
    # quality/sql không trả lời được bằng bản soạn sẵn (cần SQL riêng) → pipeline số liệu như câu hỏi thường
    return "m14" if st.get("outcome") else "m0"


def _replied(answer: dict[str, Any]) -> dict[str, Any]:
    # trả lời bằng chữ không đổi ngữ cảnh: câu hỏi tiếp theo vẫn nối với kết quả số liệu gần nhất
    return {"status": "replied", "answer": answer, "keep_memory": True}


def _text_step(name: str, t0: float, use: dict[str, Any], **detail) -> dict[str, Any]:
    return _step(name + ("" if use else " (0 LLM)"), t0, kind="llm" if use else "tool", **use, **detail)


def _challengeable(prev: dict[str, Any] | None) -> bool:
    """Lượt có câu trả lời số liệu do SQL tự viết (không có chỉ số chuẩn để tách nhỏ như nhánh why)."""
    return bool(prev and prev.get("status") == "answered" and prev.get("final_sql") and not prev.get("metric_id"))


def n_challenge(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    ans, use = replies.challenge(ctx["database_id"], st["question_raw"], ctx["prev"], role=ctx["role"])
    return {"outcome": _replied(ans), "trace": [_text_step("Giải thích kết quả bị hỏi (kiểm dữ liệu)", t0, use,
                                                           probes=len(ans.get("queries") or []))]}


def n_reply(st: AskState) -> dict:
    t0 = time.perf_counter()
    ans, use = replies.reply(st["ctx"]["database_id"], st["question_raw"], st["ctx"].get("prev"))
    return {"outcome": _replied(ans), "trace": [_text_step("Trả lời bằng chữ", t0, use)]}


def n_guard(st: AskState) -> dict:
    t0 = time.perf_counter()
    g = st["turn"]["guard"]
    # từ chối không đổi ngữ cảnh: câu hỏi tiếp theo vẫn nối với kết quả số liệu gần nhất
    return {"outcome": {"status": g["status"], "answer": g["answer"], "keep_memory": True},
            "trace": [_step(f"Chặn đầu vào ({g['kind']})", t0, kind="tool")]}


def n_result_op(st: AskState) -> dict:
    t0 = time.perf_counter()
    prev = st["ctx"]["prev"]
    op = st["turn"]["op"]
    recon = op["op"] == "reconcile"
    out = resultops.reconcile(st["ctx"]["database_id"], op, prev) if recon else resultops.run(op, prev)
    cols = [dict(c) for c in ((prev.get("answer") or {}).get("columns") or [])]
    if op["op"] == "change" and len(cols) == 2:
        cols[1] = {**cols[1], "key": out["result"]["columns"][1], "label": f"Thay đổi so với kỳ trước ({cols[1].get('label', '')})"}
    note = "Đối chiếu với số vừa tính" if recon else "Tính từ kết quả vừa có"
    answer = {"text": out["text"], "headline": None, "points": out["points"], "columns": (cols or None) if out.get("result") else None,
              "assumptions": ([f"{note}: “{out['based_on']}”"] if out.get("based_on") else []) + list(out.get("assumptions") or [])}
    if out.get("evidence"):
        answer["evidence"] = out["evidence"]
    metric = _metrics(st).get(prev.get("metric_id") or "")
    it = prev.get("interpretation") or {}
    t = op.get("t")
    # lượt trước cũng là phép lọc (Vàng): tra tiếp trên bảng gốc thì theo phán quyết của bảng gốc
    base_verdict = it.get("base_verdict") or prev.get("final_verdict")
    verdict = base_verdict
    if op["op"] == "filter" and verdict == "green":
        # ngưỡng do người dùng đặt không nằm trong định nghĩa chỉ số: như mọi điều kiện ad-hoc, cao nhất là Vàng
        verdict = "yellow"
        answer["assumptions"].append("Ngưỡng lọc do câu hỏi đặt, không có trong định nghĩa chỉ số, nên cao nhất là Vàng")
    derived = {"verdict": verdict, "base_verdict": base_verdict, "metric": metric, "time": out.get("focus_time") or it.get("time"),
               "dimension": it.get("dimension"), "based_on": out.get("based_on"),
               "base_table": {"columns": t["cols"], "rows": t["rows"]} if t else None,
               "base_time": it.get("base_time") or it.get("time"),
               # so thứ hạng hai cách xếp: nhớ cả bảng xếp hạng kia để đối chiếu được từng thứ hạng
               "compare_table": {"columns": op["e"]["cols"], "rows": op["e"]["rows"], "question": op["e"].get("question")}
               if op["op"] == "rank_diff" else None,
               # đối chiếu: nhớ cả chỉ số gần số người dùng nhất, để câu “khác do phí ship hay do lọc trạng thái” so được hai định nghĩa
               "metric_ids": [x for x in [prev.get("metric_id"), *out.get("near_ids", [])] if x][:2]}
    name = "Đối chiếu với số người dùng đưa (chạy các chỉ số cùng đơn vị)" if recon else "Tính trên kết quả vừa có (0 LLM, 0 SQL)"
    hint = out.get("chart")
    if hint and not recon and t:
        # biểu đồ vẽ cả bảng gốc, đánh dấu các dòng câu trả lời nói tới (bảng đã lọc chỉ còn vài dòng thì mất ngữ cảnh)
        hint = {**hint, "table": {"columns": t["cols"], "rows": t["rows"]},
                "columns": [dict(c) for c in ((prev.get("answer") or {}).get("columns") or [])]}
    return {"outcome": {"status": "answered", "answer": answer, "keep_memory": True, "derived": derived, "chart_hint": hint},
            "result": out["result"], "trace": [_step(name, t0, kind="tool", op=op["op"])]}


def n_calendar(st: AskState) -> dict:
    t0 = time.perf_counter()
    return {"outcome": _replied(st["turn"]["answer"]), "trace": [_text_step("Tra lịch", t0, {})]}


def n_explain(st: AskState) -> dict:
    t0 = time.perf_counter()
    ans, use = replies.explain(st["ctx"]["database_id"], st["question_raw"], st["ctx"]["prev"])
    return {"outcome": _replied(ans), "trace": [_text_step("Giải thích kết quả trước", t0, use, aspect=ans.get("aspect"))]}


def n_why(st: AskState) -> dict:
    t0 = time.perf_counter()
    ans, use = replies.why(st["ctx"]["database_id"], st["question_raw"], st["ctx"].get("prev"))
    if ans.get("no_metric"):
        # câu không gắn chỉ số chuẩn nào: viết SQL so kỳ và chia nhóm như câu số liệu (after_why → m0)
        return {"trace": [_step("Vì sao: chưa có chỉ số chuẩn → viết SQL", t0, kind="tool")]}
    return {"outcome": _replied(ans), "trace": [_text_step("Tìm chỗ thay đổi (chạy chỉ số tách nhỏ)", t0, use,
                                                           queries=len(ans.get("queries") or []))]}


def n_chat(st: AskState) -> dict:
    t0 = time.perf_counter()
    ans, use = replies.chat(st["ctx"]["database_id"], st["question_raw"])
    return {"outcome": _replied(ans), "trace": [_text_step("Trò chuyện", t0, use)]}


def n_metric_def(st: AskState) -> dict:
    t0 = time.perf_counter()
    ans = engineer.metric_def(st["ctx"]["database_id"], st["question_raw"], st["ctx"].get("prev"), st["ctx"]["role"])
    return {"outcome": _replied(ans), "trace": [_text_step("Đọc định nghĩa chỉ số", t0, {})]}


def n_schema(st: AskState) -> dict:
    t0 = time.perf_counter()
    ans = engineer.schema(st["ctx"]["database_id"], st["question_raw"], st["ctx"]["perm"], st.get("reading"))
    return {"outcome": _replied(ans), "trace": [_text_step("Tra catalog", t0, {})]}


def n_lineage(st: AskState) -> dict:
    t0 = time.perf_counter()
    ans = engineer.lineage(st["ctx"]["database_id"], st["question_raw"], st["ctx"].get("prev"), st["ctx"]["perm"],
                           st.get("reading"))
    return {"outcome": _replied(ans), "trace": [_text_step("Truy lineage", t0, {})]}


def n_quality(st: AskState) -> dict:
    t0 = time.perf_counter()
    ans = engineer.quality(st["ctx"]["database_id"], st["question_raw"], st["ctx"]["perm"], st.get("reading"))
    if ans is None:
        return {"trace": [_step("Kiểm chất lượng: cần SQL riêng → pipeline số liệu", t0, kind="tool")]}
    return {"outcome": _replied(ans), "trace": [_text_step("Kiểm chất lượng dữ liệu", t0, {})]}


def n_sql_turn(st: AskState) -> dict:
    t0 = time.perf_counter()
    ans = engineer.sql(st["ctx"]["database_id"], st["question_raw"], st["ctx"].get("prev"))
    if ans is None:
        return {"trace": [_step("Nhờ viết SQL → pipeline số liệu", t0, kind="tool")]}
    return {"outcome": _replied(ans), "trace": [_text_step("SQL câu trước", t0, {})]}


# ================================================================== M0, M1
def n_m0(st: AskState) -> dict:
    t0 = time.perf_counter()
    # câu sửa ý ("tôi hỏi tăng bao nhiêu mà"): T1 đã ghép với câu trước, phân tích trên câu đã ghép
    fixed_q = (st.get("turn") or {}).get("rewritten")
    q = fixed_q or st["question_raw"]
    # câu bộ nhớ hội thoại đã viết lại đầy đủ ý: M0 dùng nguyên câu đó (câu sửa ý của T1 thì theo câu đã ghép của T1)
    a = m0.analyze(st["ctx"]["database_id"], q, st.get("turn_memory") or None,
                   standalone=None if fixed_q else st["ctx"].get("standalone"))
    a.pop("question_raw", None)  # giữ câu người dùng gõ cho lịch sử; câu đã ghép nằm trong rewritten_question
    from lvda.rag import understand

    new_t = understand.reshape_time(a["time_ctx"], st.get("reading"), date.fromisoformat(a["time_ctx"]["anchor"]))
    if new_t:
        # phiếu hiểu: "2 tháng gần nhất" là từng tháng để so, không phải cửa sổ 61 ngày. Khóa cache đổi theo để không
        # trúng câu trả lời cũ đã hiểu sai
        a["time_ctx"] = new_t
        a["canonical"] += f" |{new_t['reshaped']}:{new_t['main']['label']}" + (f"|{new_t['compare']['label']}" if new_t.get("compare") else "")
        a["flags"] = [*a["flags"], "time_reshaped"]
    tc = a["time_ctx"]
    # mốc thời gian luật không bắt được (Tết, gõ sai, tiếng Anh, từ chuyên ngành): dịp → cụm đã học → mô hình → hỏi lại
    t1 = time.perf_counter()
    fixed = (st.get("turn") or {}).get("rewritten")
    info = timeparse.understand_time(st["ctx"]["database_id"], q, a["question_ascii"], tc.get("main"),
                                     date.fromisoformat(tc["anchor"]), st.get("reading"), st["ctx"].get("request_id"),
                                     prefer=turn.correction_core(st["question_raw"]) if fixed else None)
    tsteps: list[dict[str, Any]] = []
    a["clarify_time"] = None
    if info:
        use = info.get("usage") or {}
        if info.get("main"):
            tc["main"], tc["grain"] = info["main"], info["main"]["grain"]
            tc["understood"] = {"source": info["source"], "phrase": info.get("phrase"), "label": info["main"]["label"]}
            a["canonical"] += f" |t:{tc['main']['start']}..{tc['main']['end']}"
            a["flags"] = [*a["flags"], f"time_{info['source']}"]
        elif info.get("ask") or info.get("unsure"):
            a["clarify_time"] = timeparse.ask_back(q, info)  # câu sửa ý: gợi ý dựng từ câu đã ghép, không từ "tôi hỏi … mà"
        tsteps.append(_step("M0 hiểu mốc thời gian", t1, kind="llm" if use.get("provider") not in (None, "jev") else "tool",
                            source=info["source"], phrase=info.get("phrase"), time=(info.get("main") or {}).get("label"),
                            ir=info.get("ir"), why=info.get("why"), ask=bool(a["clarify_time"]),
                            **{k: use[k] for k in ("provider", "model", "tokens", "cost_usd") if k in use}))
    if not a["clarify_time"]:
        a["clarify_time"] = _stale_relative(q, a)
    kept = _basis_period(st, a)
    if kept:
        tsteps.append(_step("M0 giữ kỳ của lượt trước", t1, kind="tool", **kept))
    from lvda.rag import cues

    ask = cues.get(q, "ask")  # hỏi mức thay đổi: JEV đọc; không chắc thì luật “tăng bao nhiêu”, “biến động thế nào”
    wants_change = ask == "change" if ask else bool(m0.CHANGE_RE.search(a["question_ascii"]))
    if tc.get("main") and not tc.get("compare") and \
            (wants_change or understand.val(st.get("reading"), "shape", 0.6) == "compare"):
        # ngưỡng 0,6: thêm kỳ so sánh chỉ làm câu trả lời có thêm một con số, sai thì người đọc vẫn thấy số kỳ chính
        # "doanh thu tháng vừa rồi tăng bao nhiêu": hỏi mức thay đổi → so với kỳ liền trước (luật, chạy cả khi không có JEV)
        tc["compare"] = m0._shift(tc["main"], "pop")
        a["canonical"] += f" |cmp:{tc['compare']['label']}"
        a["flags"] = [*a["flags"], "compare_added"]
    qvec = onnx_models.embed_one(a["rewritten_question"])
    return {**a, "qvec": qvec,
            "trace": tsteps + [_step("M0 chuẩn hóa & phân tích", t0, kind="tool",
                            lexicon=[f"{h['type']}:{h.get('id') or h.get('value')}" for h in a["lexicon_hits"]][:12],
                            time=(a["time_ctx"].get("main") or {}).get("label"), compare=(a["time_ctx"].get("compare") or {}).get("label"),
                            values=[f"{v['span']}→{v.get('value')}" for v in a["value_mentions"]][:8],
                            followup=a["followup"]["mode"], rewritten=a["rewritten_question"], canonical=a["canonical"], flags=a["flags"],
                            embedded=qvec is not None, **({"llm": a["followup"]["llm"]} if a["followup"].get("llm") else {}))]}


REL_ASCII = re.compile(r"\b(thang|quy|nam|tuan|ky) (truoc|nay|roi|qua|vua roi|vua qua)\b|\bhom (nay|qua)\b")
REL_VI = re.compile(r"(tháng|quý|năm|tuần|kỳ)\s+(trước|này|nay|rồi|qua|vừa rồi|vừa qua)|hôm (nay|qua)", re.I)
STALE_DAYS = 45


def _stale_relative(q: str, a: dict[str, Any]) -> dict[str, Any] | None:
    """“doanh thu tháng trước” khi dữ liệu đã dừng từ lâu (Olist dừng 08/2018): “tháng trước” theo lịch thật không có số, còn
    hiểu theo ngày dữ liệu mới nhất là một giả định lớn. Hỏi lại bằng nút, kèm kỳ hiểu theo dữ liệu. Warehouse còn cập nhật
    (dữ liệu mới trong 45 ngày) thì trả lời luôn như bình thường."""
    from lvda.rag import cues

    tc = a.get("time_ctx") or {}
    tm = tc.get("main") or {}
    if not tm.get("label") or not tc.get("anchor") or tm.get("window") == "rolling" or tc.get("reshaped"):
        return None  # “N tháng gần đây” đã tính theo ngày dữ liệu mới nhất, có ghi giả định: không hỏi lại
    rel = cues.flag(q, "relative")  # mốc tính từ hôm nay (JEV); không chắc thì luật “tháng trước”, “năm nay”
    if not (rel if rel is not None else REL_ASCII.search(a.get("question_ascii") or "")):
        return None
    anchor, today = date.fromisoformat(tc["anchor"][:10]), date.today()
    if (today - anchor).days <= STALE_DAYS:
        return None
    m = REL_VI.search(q)
    phrase = m.group(0) if m else None
    if tm.get("start") and date.fromisoformat(tm["start"][:10]) > anchor:
        # kỳ đang có nằm sau ngày dữ liệu cuối (đã tính theo hôm nay, không theo mốc dữ liệu): gợi ý kỳ đó là gài người dùng
        # bấm vào một câu chắc chắn bị từ chối. Dựng lại kỳ cùng độ hạt tính từ ngày dữ liệu mới nhất
        grain = tm.get("grain") if tm.get("grain") in ("day", "week", "month", "quarter", "year") else "month"
        off = (tm.get("rel") or {}).get("offset")
        tm = m0._span(grain, *m0._period(grain, anchor, off if isinstance(off, int) else -1))
    sugg = []
    if phrase:
        sugg.append(q.replace(phrase, tm["label"]))
        own = f"tháng {anchor.month}/{anchor.year}"
        if tm.get("grain") == "month" and own != tm["label"]:
            sugg.append(q.replace(phrase, own))
    text = (f"Dữ liệu chỉ có đến ngày {anchor.day}/{anchor.month}/{anchor.year}, nên “{phrase or 'kỳ này'}” tính theo hôm nay "
            f"({today.day}/{today.month}/{today.year}) không có số liệu. Nếu tính từ ngày dữ liệu mới nhất thì là {tm['label']}. "
            "Bạn muốn xem kỳ nào?")
    return {"text": text, "suggestions": sugg}


def _basis_period(st: AskState, a: dict[str, Any]) -> dict[str, Any] | None:
    """Câu hỏi tiếp chạy bằng câu bộ nhớ hội thoại đã viết lại: kỳ chỉ được lấy từ chữ người dùng gõ, hoặc giữ đúng kỳ của
    lượt được hỏi tiếp. Bản viết lại từng biến “33 tháng” (số dòng kết quả) thành “33 tháng qua” rồi neo theo ngày mới nhất
    của warehouse, ra một tập đơn khác hẳn câu trước. Xét bằng bộ đọc thời gian và tín hiệu JEV, không bằng chữ."""
    ctx = st["ctx"]
    typed, base = ctx.get("shown"), ctx.get("basis_run")
    if not typed or not base:
        return None
    from lvda.rag import cues

    tc = a["time_ctx"]
    change = ctx.get("time_change")
    if change == "change":
        return None  # bộ nhớ hội thoại đọc (cùng lần gọi LLM chọn lượt) là người dùng tự nêu kỳ: dùng kỳ đã đọc từ câu
    if change != "keep":
        # không có cách đọc của bộ nhớ (lời gọi cũ, mất LLM): xét câu gõ bằng bộ đọc thời gian và tín hiệu JEV
        _, ta = m0.normalize(typed)
        own = (m0.parse_time(ta, date.fromisoformat(tc["anchor"]))["main"] or timeparse.event_ir(ta, None, ctx["database_id"])
               or cues.flag(typed, "relative"))
        if own:
            return None  # người dùng tự nói kỳ: dùng kỳ đã đọc từ câu
    bt = (base.get("interpretation") or {}).get("time") or None
    cur = tc.get("main")
    if (bt or {}).get("start") == (cur or {}).get("start") and (bt or {}).get("end") == (cur or {}).get("end"):
        return None
    tc["main"], tc["grain"] = bt, (bt or {}).get("grain")
    if not bt:
        tc["compare"] = None
    tc.pop("reshaped", None)
    a["flags"] = [f for f in a["flags"] if f != "time_reshaped"] + ["time_from_basis"]
    a["canonical"] += f" |t:{(bt or {}).get('start')}..{(bt or {}).get('end')}"
    return {"from": (cur or {}).get("label"), "to": (bt or {}).get("label") or "toàn bộ dữ liệu như câu trước"}


def n_m1(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    if ctx.get("no_cache") or ctx.get("metric_id"):
        return {"cache": {"hit": None, "skipped": True}, "trace": [_step("M1 cache", t0, kind="cache", skipped=True)]}
    vers = m1_cache.versions(ctx["database_id"])
    # vector cache nhúng trên bản không dấu: BGE-M3 nhạy với dấu, còn cache phải coi "doanh thu gộp" = "doanh thu gop"
    # (tắt tầng ngữ nghĩa: không nhúng, chỉ tra tầng chính xác và negative cache)
    cvec = None if ablate.on("cache_semantic") else onnx_models.embed_one(st["canonical"])
    lk = m1_cache.lookup(ctx["database_id"], st["canonical"], cvec, vers, ctx["perm_group"])
    cache = {"key": lk["key"], "versions": vers, "hit": lk["hit"], "tier": lk["tier"], "cvec": cvec}
    detail: dict[str, Any] = {"tier": lk["tier"] or "miss", "candidates": lk.get("semantic_candidates", [])}
    if not lk["hit"] and lk.get("_semantic_rows"):
        # M1.3 chữ ký tham số tạm tính từ M0 (chỉ số theo từ điển, kỳ, chiều, giá trị)
        hits = st["lexicon_hits"]
        sig = m1_cache.signature({"metric_id": next((h["id"] for h in hits if h["type"] == "metric"), None),
                                  "time": st["time_ctx"].get("main"), "compare": st["time_ctx"].get("compare"),
                                  "dimension": next((h["id"] for h in hits if h["type"] == "dimension"), None),
                                  "filters": [{"column": c, "value": v["value"]} for v in st["value_mentions"] if not v["pii"] for c in v["columns"][:1]]})
        run, conf = m1_cache.confirm_semantic(lk["_semantic_rows"], st["canonical"], sig)
        if run:
            cache.update(hit=run, tier="semantic")
            detail.update(tier="semantic", confirmed=conf)
    return {"cache": cache, "trace": [_step("M1 cache 2 tầng", t0, kind="cache", **detail)]}


def after_m1(st: AskState) -> str:
    from lvda.rag import understand

    if st.get("clarify_time"):
        return "clarify_time"  # trước cache: khóa cache chưa có kỳ nên có thể trúng câu trả lời của kỳ khác
    if st["cache"].get("hit"):
        return "cached"
    if "followup_ambiguous" in st.get("flags", []) and st["followup"]["mode"] != "slot_delta" and \
            not any(h["type"] == "metric" for h in st["lexicon_hits"]):
        return "clarify_followup"
    # chỉ số đã chọn (JEV đọc cả sổ chỉ số) tự định nghĩa cách đo; khớp chữ từ điển thì không đủ ("khách hàng" khớp
    # chỉ số số khách hàng nhưng "khách hàng hay mua gì" không hỏi số khách)
    # câu nối tiếp (có lượt trước làm ngữ cảnh) giữ cách đo của lượt trước: "phân bố cửa hàng" rồi "theo miền thì sao" vẫn là
    # đếm cửa hàng, hỏi lại cách đo lúc này chỉ làm người dùng lạc hướng
    opts = understand.ambiguous_measure(st.get("reading")) or []
    # “số dòng dữ liệu” chỉ là cách hiểu có thật khi câu nói “hàng”, “dòng” (“bảng có bao nhiêu hàng”); câu hỏi kinh doanh
    # thường thì đưa lựa chọn này ra chỉ làm người đọc khó hiểu
    if "rows" in opts:
        from lvda.rag import cues

        task = cues.get(st.get("question_raw") or "", "task")  # câu kỹ thuật về bảng (JEV); không chắc thì luật “bao nhiêu hàng/dòng”
        if not (task not in (None, "none") if task else re.search(r"\b(so|bao nhieu|may) (hang|dong|ban ghi)\b", st["question_ascii"])):
            opts = []
    if opts and understand.val(st.get("reading"), "metric") is None \
            and not st["ctx"].get("metric_id") and not st["ctx"].get("prev") and st["followup"]["mode"] == "none" \
            and not re.search(understand.MEASURE_RE, st["question_ascii"]):
        return "clarify_measure"  # câu đã chọn cách đo (bấm nút hỏi lại) thì không hỏi nữa
    return "m2"


def n_clarify_measure(st: AskState) -> dict:
    """Câu xếp hạng hiểu được hai cách cho ra kết quả khác nhau ("hay mua": số lượng hay tiền): hỏi lại bằng nút."""
    from lvda.rag import understand

    opts = understand.ambiguous_measure(st.get("reading")) or []
    q = st["question_raw"].rstrip(" ?.")
    # nút: nhãn ngắn để chọn, câu gửi đi là câu gốc kèm cách đo trong ngoặc (không ghép chuỗi thành câu vô nghĩa)
    options = [{"label": understand.MEASURE_VI[o].removeprefix("theo ").capitalize(), "question": f"{q} (tính {understand.MEASURE_VI[o]})"}
               for o in opts]
    return {"outcome": {"status": "refused", "clarify": True, "answer": {
        "text": f"Câu này đo theo hai cách sẽ ra con số khác nhau: {understand.MEASURE_VI[opts[0]].removeprefix('theo ')} hay "
                f"{understand.MEASURE_VI[opts[1]].removeprefix('theo ')}?", "headline": None, "options": options}},
        "trace": [_step("Hỏi lại: câu xếp hạng mơ hồ", time.perf_counter(), kind="tool", options=opts)]}


def n_clarify_time(st: AskState) -> dict:
    c = st["clarify_time"] or {}
    return {"outcome": {"status": "refused", "clarify": True, "answer": {"text": c.get("text"), "headline": None,
                                                                           "suggestions": c.get("suggestions") or []}},
            "trace": [_step("Hỏi lại: chưa rõ mốc thời gian", time.perf_counter(), kind="tool")]}


def n_cached(st: AskState) -> dict:
    hit = st["cache"]["hit"]
    if "negative" in hit:
        return {"outcome": {"status": "refused", "answer": hit["negative"], "from_cache": "negative"}}
    return {"outcome": {"status": hit["status"], "cached_run": hit, "from_cache": st["cache"]["tier"]}}


def n_clarify_followup(st: AskState) -> dict:
    return {"outcome": {"status": "refused", "clarify": True, "answer": {
        "text": "Mình chưa rõ câu này nối tiếp câu hỏi nào. Bạn hỏi lại đầy đủ giúp mình: nêu số liệu cần xem, kỳ và nhóm nếu có.",
        "headline": None}}}


# ================================================================== M2, M3
def n_m2(st: AskState) -> dict:
    t0 = time.perf_counter()
    if st["ctx"].get("metric_id"):
        r = {"intent": "metric", "p": 1.0, "zone": "high", "adapter": "user"}
    else:
        r = route(st)
    return {"intent": r, "trace": [_step("M2 định tuyến ý định", t0, kind="llm" if r["adapter"].startswith("llm") else "tool",
                                         intent=r["intent"], p=r["p"], zone=r["zone"], adapter=r["adapter"],
                                         tokens=r.get("tokens", 0), cost_usd=r.get("cost_usd", 0))]}


def after_m2(st: AskState) -> str:
    i = st["intent"]["intent"]
    return {"out_of_scope": "refuse", "definition": "definition", "sql": "refuse"}.get(i, "m3")


def n_refuse(st: AskState) -> dict:
    ms = [m["name_vi"] for m in _metrics(st).values() if m["status"] == "certified"][:3]
    lead = st["intent"].get("reason") or "Mình chưa tìm thấy chỉ số hay bảng nào khớp với câu hỏi."
    tail = f" Thử hỏi về: {', '.join(ms)}." if ms else " Hãy hỏi một con số có trong dữ liệu, ví dụ đếm hoặc tính tổng trên một bảng."
    # người xem không cần biết chuyện SQL: nói bằng lời nghiệp vụ; kỹ sư thì nói rõ là agent không tự viết SQL
    why = " Mình không viết SQL để tránh đoán sai." if st["ctx"].get("role") == "engineer" else " Mình không đoán số khi không có dữ liệu."
    return {"outcome": {"status": "refused", "negative_cache": True,
                        "answer": {"text": f"{lead}{why}{tail}", "headline": None}}}


def n_definition(st: AskState) -> dict:
    """Hỏi định nghĩa/metadata: chỉ số → định nghĩa chuẩn; bảng/cột → trả lời từ chỉ mục M4/M5 (RAG trên metadata)."""
    t0 = time.perf_counter()
    ctx = st["ctx"]
    metrics = _metrics(st)
    hit = next((h["id"] for h in st["lexicon_hits"] if h["type"] == "metric" and h["id"] in metrics), None)
    if hit:
        m = metrics[hit]
        v = verify(m["canonical_sql"], catalog_for(ctx["database_id"]), m, ctx["settings"])
        return {"metric_match": {"metric_id": hit, "metric": m}, "sql": m["canonical_sql"],
                "attempts": [{"no": 0, "sql": m["canonical_sql"], "source": "metric", "verdict": v["verdict"], "verification": v,
                              "notes": ["Định nghĩa chuẩn của chỉ số"], "latency_ms": v["elapsed_ms"]}],
                "outcome": {"status": "definition", "answer": {"text": f"{m['name_vi']}: {m['description']}", "headline": None}},
                "trace": [_step("M3 định nghĩa chỉ số", t0, kind="tool", metric=hit)]}
    ans = engineer.schema(ctx["database_id"], st["question_raw"], ctx["perm"], st.get("reading"))
    return {"outcome": {"status": "definition", "answer": ans}, "trace": [_step("M5 tra catalog", t0, kind="tool")]}


def n_m3(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    metrics = list_metrics(ctx["database_id"])
    mm = resolve_metric(st, metrics, ctx.get("metric_id"), st.get("reading"))
    detail = {"route": mm["route"], "metric": mm.get("metric_id"), "p": mm["p"], "zone": mm["zone"], "adapter": mm["adapter"],
              "ranked": mm.get("ranked", [])[:3], "why": mm.get("why")}
    out: dict[str, Any] = {"metric_match": mm}
    if st["intent"]["intent"] == "adhoc" and mm["route"] == "compile":
        mm["route"], mm["why"] = "rag", "câu hỏi có điều kiện ngoài định nghĩa chỉ số"
        detail.update(route="rag", why=mm["why"])
    if mm["route"] == "compile":
        cat = catalog_for(ctx["database_id"])
        vals = plan.link_values(st, {"tables": [{"table": t, "columns": []} for t in {c.rsplit(".", 1)[0] for c in m1_filters(st)}]},
                                cat, ctx["perm"], st["rewritten_question"])
        # đường chỉ số: chỉ nhận bộ lọc trong allowlist; bộ lọc trùng định nghĩa (ví dụ "đã giao") bỏ qua
        allowed, outside = [], []
        req = {f"{rf['column']}={rf['value']}" for rf in mm["metric"].get("required_filters", [])}
        from lvda.rag.m2_m3 import FILTER_ALLOWLIST

        for v in vals["value_links"]:
            if f"{v['column']}={v['value']}" in req:
                continue
            (allowed if v["column"] in FILTER_ALLOWLIST else outside).append(v)
        inherit = (st.get("followup") or {}).get("inherit") or {}
        if not vals["value_links"] and inherit.get("filters"):
            allowed = [{"column": f["columns"][0] if f.get("columns") else f["column"], "value": f["value"]} for f in inherit["filters"]]
            allowed = [f for f in allowed if f["column"] in FILTER_ALLOWLIST]
        if outside or vals["param_links"]:
            mm["route"], mm["why"] = "rag", f"bộ lọc ngoài allowlist: {', '.join(v['column'] for v in outside) or 'tham số nhạy cảm'}"
            detail.update(route="rag", why=mm["why"])
        else:
            sql, extra = compile_sql(mm["metric"], mm["slots"], allowed)
            mm["slots"]["filters"] = allowed
            out.update(sql=sql, sql_source="metric", extra_filters=extra, values=vals, rounds=0,
                       sql_notes=["Dựng SQL tất định từ định nghĩa chỉ số (0 gọi LLM)"])
            detail.update(sql_compiled=True, filters=[f"{f['column']}={f['value']}" for f in allowed])
    if mm["route"] == "rag":  # M5.0b chọn miền nghiệp vụ trước khi mở các nhánh truy xuất
        domains, dinfo = ((None, {"filtered": False, "ablated": True}) if ablate.on("domain_pick")
                          else retrieve.choose_domains(ctx["database_id"], st["rewritten_question"]))
        out["ctx"] = {**ctx, "domains": domains}
        detail["domains"] = dinfo
    out["trace"] = [_step("M3 khớp chỉ số chuẩn", t0, kind="tool", **detail)]
    return out


def m1_filters(st: AskState) -> list[str]:
    return [c for v in st.get("value_mentions", []) if not v["pii"] for c in v.get("columns", [])]


def after_m3(st: AskState):
    r = st["metric_match"]["route"]
    if r == "compile":
        return "m11"
    if r == "clarify":
        return "clarify_metric"
    if ablate.on("m5_parallel"):
        # một lượt truy xuất lai trên mọi chỉ mục (từ khóa + vector) thay cho 10 nhánh song song
        sends = [Send("m5_branch", {"ctx": st["ctx"], "kind": "*", "mode": "hybrid", "question_ascii": st["question_ascii"],
                                    "qvec": st.get("qvec")})]
    else:
        sends = [Send("m5_branch", {"ctx": st["ctx"], "kind": k, "mode": mode, "question_ascii": st["question_ascii"],
                                    "qvec": st.get("qvec")}) for k in retrieve.KINDS for mode in ("keyword", "vector")]
    return sends + ([] if ablate.on("examples") else [Send("m9a", st)])


def n_clarify_metric(st: AskState) -> dict:
    opts = st["metric_match"].get("options", [])
    return {"outcome": {"status": "refused", "clarify": True, "answer": {
        "text": f"Bạn muốn hỏi chỉ số nào: {', '.join(opts)}? Hãy hỏi lại kèm tên chỉ số.", "headline": None, "options": opts}}}


# ================================================================== subgraph truy xuất (giai đoạn 1)
def n_m5_branch(p: dict) -> dict:
    t0 = time.perf_counter()
    ctx = p["ctx"]
    if p["kind"] == "*":  # ablation m5_parallel: một truy vấn lai cho mọi chỉ mục
        rows = retrieve.search_all(ctx["database_id"], p["question_ascii"], p.get("qvec"), ctx["perm"], ctx.get("domains"))
    else:
        rows = retrieve.search_index(ctx["database_id"], p["kind"], p["mode"], p["question_ascii"], p.get("qvec"), ctx["perm"],
                                     ctx.get("domains"))
    return {"raw_hits": rows, "trace": [_step(f"M5 {p['kind']}/{p['mode']}", t0, kind="tool", hits=len(rows),
                                              top=[r["key"] for r in rows[:3]])]}


def n_m9a(st: AskState) -> dict:
    t0 = time.perf_counter()
    metrics = _metrics(st)
    ranked = (st.get("metric_match") or {}).get("ranked", [])
    ex = retrieve.exemplars_vector(st["ctx"]["database_id"], st.get("qvec"), st["question_ascii"], ranked, metrics)
    return {"exemplar_cands": ex, "trace": [_step("M9a ví dụ theo vector", t0, kind="tool", n=len(ex))]}


def n_m5_merge(st: AskState) -> dict:
    t0 = time.perf_counter()
    cat = catalog_for(st["ctx"]["database_id"])
    fused = retrieve.fuse(st.get("raw_hits", []))
    retrieved = retrieve.expand_and_rerank(fused, st["rewritten_question"], cat)
    return {"candidates": {k: [{x: c[x] for x in ("key", "fused", "body", "meta", "trust", "modes")} for c in v[:15]] for k, v in fused.items()},
            "retrieved": retrieved,
            "trace": [_step("M5 gộp RRF + rerank", t0, kind="tool", reranked=retrieved["reranked"], gap=retrieved.get("rerank_gap"),
                            tables=[(t["table"], t["final"]) for t in retrieved["tables"][:6]],
                            columns=[c["key"] for c in fused.get("column", [])[:6]])]}


def n_m6(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    cat = catalog_for(ctx["database_id"])
    if st.get("repair") and st["repair"].get("kind") == "missing":
        sl = st["schema_slice"]
        if st["repair"].get("quantity"):
            # Q02: nạp bảng có cột số lượng (ưu tiên bảng chi tiết còn dữ liệu cho kỳ được hỏi)
            added = {"added": retrieve.add_tables(sl, cat, ctx["perm"], _quantity_tables(cat, st))}
        else:
            added = retrieve.add_backup(sl, cat, ctx["perm"], st["repair"].get("missing", []), st["repair"].get("target"))
        return {"schema_slice": sl, "trace": [_step("M11.4 truy xuất sửa → M6", t0, kind="tool", added=added["added"])]}
    value_tables = {c.rsplit(".", 1)[0] for c in m1_filters(st)}
    mm = st.get("metric_match") or {}
    metrics = _metrics(st)
    metric_tables: set[str] = set()
    if mm.get("metric_id") in metrics:
        from lvda.verifier import metric_analysis

        try:  # noqa: SIM105 - chỉ số hỏng thì bỏ qua phần ưu tiên bảng
            metric_tables = set(metric_analysis(metrics[mm["metric_id"]], cat).tables)
        except Exception:  # noqa: BLE001
            pass
    sl = retrieve.link_schema(st["retrieved"], st["candidates"], cat, ctx["perm"], value_tables, metric_tables)
    preload: list[str] = []
    from lvda.rag import understand
    from lvda.rag.generate import TARGET_BY_KEY

    ent = understand.val(st.get("reading"), "entity", 0.6)
    if ent in TARGET_BY_KEY and sl.get("tables") and \
            retrieve.target_tables(cat, {t["table"] for t in sl["tables"]}, TARGET_BY_KEY[ent][2]):
        # phiếu hiểu biết câu hỏi nhóm theo gì: nạp bảng của đối tượng (và bảng cầu) ngay, khỏi một vòng Đỏ Q01 rồi mới sửa
        preload = retrieve.add_backup(sl, cat, ctx["perm"], [], TARGET_BY_KEY[ent][2])["added"]
    src = understand.pick(st.get("reading"), "source") or understand.top(st.get("reading"), "source", 0.3)
    srcs = [src] if src else understand.ranked_names(st.get("reading"), "source", 2, 0.08)
    if srcs:
        # bảng nguồn JEV chọn (đọc cả danh sách bảng chính): M5 xếp theo chữ có thể chỉ đưa lên bảng tổng hợp. JEV nghiêng về
        # "không có" (câu hỏi chung, không có chữ nào trùng tên bảng) thì vẫn nạp hai bảng thật xếp đầu: nạp thêm bảng rủi ro
        # thấp, còn bỏ sót thì LLM chỉ còn bảng lạc đề để tự gán nghĩa cho câu hỏi
        preload += retrieve.add_tables(sl, cat, ctx["perm"], srcs)
        sl["enough"] = sl.get("enough") or bool(sl["tables"])
        src = src or srcs[0]
    basis_sql = (ctx.get("basis") or {}).get("sql")
    if basis_sql:
        # câu hỏi tiếp: bảng mà SQL lượt trước đọc phải có trong schema đưa M10, không thì M10 buộc đổi bảng (trace 17/12:
        # “hàng này gồm loại nào” thiếu bảng ảnh chụp tồn kho, chuyển sang bảng biến động, ra 171 thay cho số của lượt trước)
        from lvda.rag.memory import _tables_of

        preload += retrieve.add_tables(sl, cat, ctx["perm"], _tables_of(basis_sql))
        sl["enough"] = sl.get("enough") or bool(sl["tables"])
    from lvda.rag.generate import counts_people

    if (st.get("time_ctx") or {}).get("main") and counts_people(st):
        # "có bao nhiêu khách trong tháng Tết": khách có giao dịch trong kỳ → cần bảng giao dịch có mã khách và cột thời
        # gian; M5 xếp theo chữ "khách hàng" chỉ đưa lên bảng danh mục khách (không có kỳ để lọc)
        preload += retrieve.add_tables(sl, cat, ctx["perm"], _people_tables(cat))
    parents = retrieve.parent_dims(cat, [t["table"] for t in sl.get("tables", [])])
    if parents:
        # bảng nạp thêm ở trên (bảng của đối tượng, bảng nguồn JEV) cũng cần danh mục cấp trên: cửa hàng → vùng (tên miền), kênh
        # chi tiết → kênh; không có thì SQL chỉ chia được theo mã (region_id)
        preload += retrieve.add_tables(sl, cat, ctx["perm"], parents)
    from lvda.rag import concepts

    concept = concepts.pick_values(st.get("reading"))
    if concept:
        # “thương mại điện tử” → kênh Website, Ứng dụng, Sàn TMĐT (JEV chọn trong giá trị thật của cột phân loại): nạp bảng chứa
        # cột đó và các bảng cầu trên đường quan hệ ngắn nhất từ slice, để SQL lọc được
        target = concept["column"].rsplit(".", 1)[0]
        path = concepts.path_tables(cat, [t["table"] for t in sl.get("tables", [])], target)
        if path or target in {t["table"] for t in sl.get("tables", [])}:
            preload += retrieve.add_tables(sl, cat, ctx["perm"], path)
        else:
            concept = None  # không nối được tới bảng nào trong slice: không lọc
    tc_new, re_note = _reanchor(st, sl, cat, src)
    dropped = _drop_stale(sl, cat, {**st, "time_ctx": tc_new} if tc_new else st)
    extra = {"concept": concept}
    if tc_new:
        extra["time_ctx"] = tc_new
    return {**extra, "schema_slice": sl, "trace": [_step("M6 liên kết schema & cắt gọn", t0, kind="tool",
                                                **({"concept": concept} if concept else {}),
                                                **({"reanchored": re_note} if re_note else {}),
                                                keep=[t["table"] for t in sl["tables"]], backup=sl["backup_tables"],
                                                slice_tokens=sl.get("slice_tokens"), enough=sl["enough"],
                                                **({"preload": preload} if preload else {}),
                                                **({"entity": ent} if ent in TARGET_BY_KEY else {}),
                                                **({"source": src} if src else {}),
                                                **({"dropped_stale": dropped} if dropped else {}))]}


def _reanchor(st: AskState, sl: dict, cat, src: str | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Mốc “hôm nay” của kỳ tương đối (tháng trước, 3 tháng gần nhất…) đang là ngày mới nhất của CẢ warehouse. Bảng nguồn có
    dữ liệu tới sớm hơn thì tính lại kỳ theo ngày mới nhất của bảng đó: không thì kỳ trượt sang các tháng bảng chưa có dữ liệu
    (đơn hàng tới 26/09 mà “33 tháng gần nhất” tính tới 12/2026). Kỳ cụ thể (tháng 7/2025) không đổi."""
    tc = st.get("time_ctx") or {}
    tm = tc.get("main")
    if not tm or not tm.get("rel") or not tc.get("anchor") or "time_from_basis" in (st.get("flags") or []):
        # kỳ chép từ lượt được hỏi tiếp là khoảng ngày đã chốt (log 17/12: “62 ngày tới 26/09” bị tính lại thành “61 ngày tới
        # 08/12” theo bảng khác trong khi câu hiểu là vẫn ghi kỳ cũ)
        return None, None
    table = src if src and src in cat.columns else next((t["table"] for t in sl.get("tables", [])
                                                         if "fct" in t["table"].split(".", 1)[-1].split("_")), None)
    if not table:
        return None, None
    last = retrieve.latest(cat, table)
    anchor = date.fromisoformat(tc["anchor"])
    if not last or last >= anchor:
        return None, None
    main = m0.reanchor(tm, last)
    if not main:
        return None, None
    cmp_ = tc.get("compare")
    if cmp_:
        cmp_ = m0.reanchor(cmp_, last) if cmp_.get("rel") else m0._shift(main, cmp_.get("compare_kind", "pop"))
    return ({**tc, "main": main, "compare": cmp_, "anchor": last.isoformat(),
             "anchor_table": table.split(".", 1)[-1]},
            {"table": table, "from": anchor.isoformat(), "to": last.isoformat(), "label": main["label"]})


def _people_tables(cat) -> list[str]:
    """Bảng giao dịch chi tiết có cột mã khách và cột thời gian nghiệp vụ: đơn hàng trước."""
    from lvda.rag.generate import CUSTOMER_COL
    from lvda.rag.understand import AUX

    cands = []
    for t, cols in cat.columns.items():
        words = set(t.split(".", 1)[-1].lower().split("_"))
        if t in cat.deprecated or retrieve.is_agg(t) or words & (AUX | {"dim", "d"}) or t.startswith("raw."):
            continue
        if any(CUSTOMER_COL.search(c) for c in cols) and retrieve.business_time_column(cat, t):
            cands.append(t)
    key = {"order": 0, "orders": 0, "sales": 1, "txn": 1, "transaction": 1, "transactions": 1, "invoice": 2, "payment": 3, "payments": 3}
    cands.sort(key=lambda t: (min((key.get(w, 9) for w in t.split(".", 1)[-1].lower().split("_")), default=9), len(t), t))
    return cands[:1]


def _quantity_tables(cat, st: AskState) -> list[str]:
    """Bảng có cột số lượng: trong slice và bảng chính; bỏ bảng tổng hợp/trung gian; bảng nói về bán hàng/đơn trước."""
    from lvda.rag.generate import QTY_COL
    from lvda.rag.understand import AUX

    present = {t["table"] for t in (st.get("schema_slice") or {}).get("tables", [])}
    cands = [t for t, cols in cat.columns.items() if t not in cat.deprecated and not retrieve.is_agg(t)
             and not set(t.split(".", 1)[-1].lower().split("_")) & AUX and any(re.fullmatch(QTY_COL, c.lower()) for c in cols)]
    words = set(re.findall(r"[a-z]+", " ".join(present)))
    cands.sort(key=lambda t: (t not in present, -len(set(t.split(".", 1)[-1].split("_")) & (words | {"order", "sales", "line"})), t))
    return cands[:2]


def _drop_stale(sl: dict, cat, st: AskState) -> dict[str, str]:
    """Bỏ bảng tổng hợp chưa có dữ liệu tới kỳ được hỏi, khi slice còn bảng khác để tính. Ghi lại để M13 nói rõ."""
    tm = (st.get("time_ctx") or {}).get("main")
    if not tm or not sl.get("tables"):
        return {}
    stale = retrieve.stale_aggregates(sl, cat, tm["start"])
    rest = [t for t in sl["tables"] if t["table"] not in stale]
    if not stale or not rest:
        return {}
    sl["tables"] = rest
    sl["stale"] = {t: d.strftime("%d/%m/%Y") for t, d in stale.items()}
    return sl["stale"]


def after_m6(st: AskState) -> list[str] | str:
    if not st["schema_slice"].get("enough"):
        return "clarify_context"
    return ["m7", "m8", "m9b"]


def n_clarify_context(st: AskState) -> dict:
    return {"outcome": {"status": "refused", "clarify": True, "answer": {
        "text": "Mình không tìm thấy bảng nào trong warehouse chứa khái niệm của câu hỏi. Bạn diễn đạt lại bằng tên chỉ số hoặc "
                "tên bảng/cột giúp mình.", "headline": None}}}


# ================================================================== giai đoạn 2
def n_m7(st: AskState) -> dict:
    t0 = time.perf_counter()
    cat = catalog_for(st["ctx"]["database_id"])
    trust = {c["key"]: float(c["trust"]) for c in st["candidates"].get("table", [])}
    measures = {c["key"] for c in st["candidates"].get("column", []) if c["meta"].get("role") == "measure"}
    keep = {t["table"] for t in st["schema_slice"]["tables"]}
    if ablate.on("steiner"):  # chỉ liệt kê khóa nối khai báo giữa các bảng của slice, không cây Steiner, không gợi ý bẫy
        jp = plan.direct_joins(st["schema_slice"], cat)
    else:
        jp = plan.plan_joins(st["schema_slice"], cat, trust, {m for m in measures if m.rsplit(".", 1)[0] in keep},
                             st["rewritten_question"])
    return {"join_plan": jp, "trace": [_step("M7 join & grain", t0, kind="tool", edges=[e["on"] for e in jp["edges"]],
                                             fanout=bool(jp["fanout"]), chasm=bool(jp["chasm"]), hints=jp["hints"][:3],
                                             **({"picks": jp["picks"]} if jp.get("picks") else {}))]}


def n_m8(st: AskState) -> dict:
    t0 = time.perf_counter()
    cat = catalog_for(st["ctx"]["database_id"])
    # tắt liên kết giá trị: chỉ còn giá trị cá nhân → tham số :pN (bộ chặn an toàn), không gắn giá trị thường vào cột
    src = {**st, "value_mentions": [m for m in st.get("value_mentions", []) if m["pii"]]} if ablate.on("value_linking") else st
    v = plan.link_values(src, st["schema_slice"], cat, st["ctx"]["perm"], st["rewritten_question"])
    con = st.get("concept")
    if con:
        have = {(x["column"], x["value"]) for x in v["value_links"]}
        v["value_links"] = v["value_links"] + [{"span": None, "column": con["column"], "value": val, "how": "concept"}
                                               for val in con["values"] if (con["column"], val) not in have]
    return {"values": v, "trace": [_step("M8 liên kết giá trị & PII", t0, kind="tool",
                                         links=[f"{x['column']}={x['value']}" for x in v["value_links"]],
                                         params=[p["param"] for p in v["param_links"]], notes=v["notes"])]}


def n_m9b(st: AskState) -> dict:
    t0 = time.perf_counter()
    ex = retrieve.rank_exemplars(st.get("exemplar_cands", []), [t["table"] for t in st["schema_slice"]["tables"]])
    mm = st.get("metric_match") or {}
    metrics = _metrics(st)
    ctxt = ""
    if mm.get("metric_id") in metrics:  # tầng 2 của skill làm ngữ cảnh nghiệp vụ cho câu ad-hoc
        m = metrics[mm["metric_id"]]
        ctxt = f"Chỉ số liên quan {m['name_vi']}: {m.get('description', '')}. Định nghĩa chuẩn:\n{m['canonical_sql'].strip()}"
    return {"exemplars": ex, "metric_context": ctxt,
            "trace": [_step("M9b xếp hạng ví dụ (AST + MMR)", t0, kind="tool", chosen=[e["question"] for e in ex])]}


# ================================================================== M10, M11
def n_m10(st: AskState) -> dict:
    t0 = time.perf_counter()
    cat = catalog_for(st["ctx"]["database_id"])
    repair = st.get("repair") if (st.get("repair") or {}).get("kind") in ("logic", "missing", "widen") else None
    role = "strong" if repair and st.get("rounds", 0) >= 2 else "fast"
    try:
        g = generate(st, cat, role, repair={"sql": st["sql"], "findings": repair["findings"]} if repair else None)
    except GatewayUnavailable as e:
        return {"sql": "", "sql_source": "none", "repair": None,
                "outcome": {"status": "error", "answer": {"text": "Không gọi được LLM để viết SQL (sai khóa, hết hạn mức hoặc lỗi mạng). "
                                                                  f"Chi tiết: {str(e)[:160]}", "headline": None}},
                "trace": [_step("M10 sinh SQL", t0, kind="tool", error=str(e)[:300])]}
    u = g["usage"]
    step = {**_step("M10 sinh SQL" + (" (sửa)" if repair else ""), t0, kind="llm", tokens=u["tokens"], cost_usd=u["cost_usd"],
                    retries=u["retries"], provider=u["provider"], model=u["model"], input=u["prompt"], output=u["raw"],
                    problems=g["problems"], missing_data=g.get("missing_data")), "role": role}
    tried = st.get("missing_tried") or []
    if g.get("missing_data") and (not repair or repair.get("kind") == "widen") and int(st.get("missing_retry") or 0) < 2 \
            and g["missing_data"] not in tried and not ablate.on("widen"):
        # LLM kết luận thiếu dữ liệu chỉ dựa trên các bảng truy xuất được: tìm thêm bảng theo chính thứ nó nói là thiếu (“doanh
        # thu”, “doanh số”…) rồi thử lại. Vòng đầu nó có thể gọi tên một phép tính (“tỷ lệ tăng trưởng”) nên tìm hụt, vòng sau mới
        # gọi đúng dữ liệu cần (“doanh thu”): cho tìm thêm lần hai khi thứ được nói là thiếu đã khác. Không có gì mới thì từ chối
        sl2, added = _widen(st, g["missing_data"])
        if added:
            msg = (f"Lần trước kết luận thiếu “{g['missing_data']}”. Đã nạp thêm các bảng: {', '.join(added)}. Xem kỹ tên bảng, cột và "
                   "mô tả (doanh thu, doanh số thường là tổng tiền của đơn hàng hay hóa đơn) rồi mới kết luận; chỉ đặt "
                   "answerable=false khi thật sự không bảng hay cột nào đo được thứ câu hỏi hỏi.")
            return {"schema_slice": sl2, "missing_retry": int(st.get("missing_retry") or 0) + 1, "sql": "",
                    "missing_tried": tried + [g["missing_data"]],
                    "repair": {"kind": "widen", "rules": ["M00"], "findings": [{"rule": "M00", "message": msg, "fix": None}]},
                    "trace": [{**step, "widened": added}]}
    if repair and not g.get("missing_data") and not (g.get("sql") or "").strip() and (st.get("sql") or "").strip():
        # vòng sửa trả SQL rỗng mà không nói thiếu dữ liệu gì: không kết luận “không có dữ liệu” (trước đây ra câu vô nghĩa
        # “không có dữ liệu về số liệu câu hỏi hỏi” dù SQL cũ đã tìm được bảng). Giữ SQL cũ: M11 thấy không tiến triển, dừng
        # sửa, rồi chạy với cờ Đỏ như mọi câu hết vòng sửa
        return {"sql": st["sql"], "sql_source": "fix", "sql_notes": list(st.get("sql_notes") or []), "repair": None,
                "trace": [{**step, "empty_fix": True}]}
    empty = not (g.get("sql") or "").strip() and not g.get("missing_data")
    if empty and (not repair or repair.get("kind") == "widen") and not st.get("empty_retry") and _fix_budget_ok(st):
        # LLM trả SQL rỗng mà không nói thiếu gì (log 17/12: kỳ hỏi nằm ngoài dữ liệu của bảng): cho viết lại một lần kèm kỳ đã
        # tính; trước đây chuỗi rỗng đi thẳng tới bộ chặn và bị báo “Chỉ cho phép đúng một câu lệnh”
        tm = (st.get("time_ctx") or {}).get("main") or {}
        period = f" Kỳ đã tính: {tm['label']} [{tm.get('start')}, {tm.get('end')})." if tm.get("label") else ""
        msg = ("Lần trước trả SQL rỗng." + period + " Viết một câu SELECT trả lời câu hỏi; nếu không bảng hay cột nào đo được "
               "thứ được hỏi, hoặc kỳ này không có dữ liệu, thì đặt answerable=false và nói rõ thiếu gì.")
        return {"sql": "", "empty_retry": 1,
                "repair": {"kind": "widen", "rules": ["M00"], "findings": [{"rule": "M00", "message": msg, "fix": None}]},
                "trace": [{**step, "empty_sql": True}]}
    if empty and st.get("empty_retry"):
        tm = (st.get("time_ctx") or {}).get("main") or {}
        text = ("Mình chưa viết được câu SQL cho câu này" + (f" trong kỳ {tm['label']}" if tm.get("label") else "")
                + ". Bạn nói rõ hơn số liệu cần xem, kỳ hoặc nhóm giúp mình.")
        return {"sql": "", "sql_source": "none", "repair": None,
                "outcome": {"status": "refused", "answer": {"text": text, "headline": None}}, "trace": [{**step, "empty_sql": True}]}
    if g.get("missing_data") or (repair and not (g.get("sql") or "").strip()):
        # schema không có dữ liệu cho thứ được hỏi (CAC, lượt truy cập…): nói thẳng, không thay bằng một con số gần giống. Ở vòng
        # sửa cũng vậy: trước đây kết luận này ở vòng sửa để lại SQL rỗng, bộ kiểm báo “Chỉ cho phép đúng một câu lệnh”
        g["missing_data"] = g.get("missing_data") or "dữ liệu cho câu này"
        ms = [m["name_vi"] for m in _metrics(st).values() if m["status"] == "certified"][:3]
        text = (f"Warehouse không có dữ liệu về {g['missing_data']}, nên mình không tính được con số này."
                + (f" Bạn có thể hỏi các số liệu đang có, ví dụ: {', '.join(ms)}." if ms else ""))
        return {"sql": "", "sql_source": "none", "repair": None,
                "outcome": {"status": "refused", "answer": {"text": text, "headline": None, "missing_data": g["missing_data"],
                                                            "suggestions": [f"{n} theo tháng" for n in ms[:2]]}},
                "trace": [step]}
    return {"sql": g["sql"], "sql_source": "fix" if repair else "llm", "sql_notes": g["assumptions"] + g["problems"],
            "col_labels": g.get("column_labels") or {}, "repair": None, "trace": [step]}


def after_m10(st: AskState) -> str:
    if st.get("outcome"):
        return "m14"
    return "m10" if (st.get("repair") or {}).get("kind") == "widen" else "m11"


def _widen(st: AskState, missing: str) -> tuple[dict[str, Any], list[str]]:
    """Tìm thêm bảng (vector và từ khóa) theo câu hỏi và thứ LLM nói là thiếu, nạp vào schema slice."""
    import copy

    ctx = st["ctx"]
    cat = catalog_for(ctx["database_id"])
    sl = copy.deepcopy(st.get("schema_slice") or {"tables": []})
    sl.setdefault("tables", [])
    text = f"{st.get('rewritten_question') or st['question_raw']} {missing}"
    qa = m0.normalize(text)[1]
    vec = onnx_models.embed_one(text)
    hits: list[str] = []
    for mode in ("vector", "lexical"):
        for r in retrieve.search_index(ctx["database_id"], "table", mode, qa, vec, ctx["perm"], None, k=8):
            if r["key"] in cat.columns and r["key"] not in hits:
                hits.append(r["key"])
    added = retrieve.add_tables(sl, cat, ctx["perm"], hits[:6])
    return sl, added


def n_m11(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    cat = catalog_for(ctx["database_id"])
    mm = st.get("metric_match") or {}
    metric = mm.get("metric") if st.get("sql_source") in ("metric", "rulefix") else None
    v = verify(st["sql"], cat, metric, ctx["settings"])
    if metric is None and v["verdict"] not in ("blocked",) and v.get("findings") is not None:
        # SQL do LLM viết: đối chiếu thêm với câu hỏi (nhóm đúng đối tượng, không lộ tên người khi không được hỏi)
        from lvda.rag.generate import asks_threshold, counts_people

        f = question_checks(m0.normalize(st["rewritten_question"])[1], st["sql"], v["findings"], st.get("reading"), cat=cat,
                            time_main=(st.get("time_ctx") or {}).get("main"), people=counts_people(st),
                            threshold=asks_threshold(st["question_raw"]))
        basis = ctx.get("basis") or {}
        if basis.get("sql") and ctx.get("basis_relation") != "correct":  # câu sửa ý thì được đổi điều kiện của câu trước
            # câu hỏi tiếp: SQL mới phải giữ điều kiện lọc của câu trước, trừ cột người dùng nêu giá trị mới (Q06)
            f = f + basis_checks(st["sql"], basis["sql"], (st.get("values") or {}).get("value_links") or [], cat)
        f = f + snapshot_checks(st["sql"], cat)  # Q07: không cộng số tồn qua mọi lần chụp
        if f != v["findings"]:
            v = {**v, "findings": f, "verdict": "red" if any(x["severity"] == "high" for x in f) else v["verdict"]}
        if not v.get("executable", True) and v["verdict"] == "yellow":
            # LLM viết SQL không phân tích được (thường bị cụt): không đem chạy, cho vòng sửa viết lại
            v = {**v, "verdict": "red"}
    rounds = st.get("rounds", 0)
    att = {"no": rounds, "sql": st["sql"], "source": {"metric": "metric", "rulefix": "fix"}.get(st.get("sql_source"), st.get("sql_source", "llm")),
           "verdict": v["verdict"], "verification": v, "notes": list(st.get("sql_notes") or []),
           "latency_ms": v["elapsed_ms"]}
    out: dict[str, Any] = {"verdict": v, "attempts": [att]}
    stop = None
    if v["verdict"] == "red" and rounds < config.MAX_FIX_ROUNDS:
        findings = [{"rule": f["rule"], "message": f["message_vi"], "fix": f.get("fix")} for f in v["findings"] if f["severity"] != "info"]
        cls = classify_findings(v["findings"])
        if metric is not None:
            cls["kind"] = "rule"
        elif cls["kind"] == "rule":
            cls["kind"] = "logic"  # sửa bằng luật chỉ dựng lại được SQL của chỉ số; câu tự viết thì nhờ model sửa
        if cls["kind"] == "missing" and ablate.on("corrective_retrieval"):
            cls["kind"] = "logic"  # không nạp thêm bảng: nhờ model sửa trên schema đang có
        stop = None if cls["kind"] == "rule" else _fix_stop(st, v)  # sửa bằng luật không tốn LLM, luôn cho chạy
        if cls["kind"] == "rule" and ablate.on("rule_fix"):
            stop = "ablated"  # không sửa bằng luật: SQL Đỏ chạy kèm cờ Đỏ như khi hết vòng sửa
        if stop is None:
            out["repair"] = {**cls, "findings": findings}
            out["rounds"] = rounds + 1
            att["fix_notes"] = metric_sql.fix_notes(v["findings"])
        else:
            out["fix_stop"] = stop
    out["trace"] = [_step("M11 kiểm định 12 luật", t0, kind="tool", attempt=rounds, verdict=v["verdict"],
                          rules=[f["rule"] for f in v["findings"] if f["severity"] != "info"],
                          next=(out.get("repair") or {}).get("kind"), stop=stop)]
    return out


FIX_MIN_S = 8.0  # còn ít hơn chừng này giây trong ngân sách lượt thì không mở vòng sửa mới (một lần gọi LLM + kiểm lại)


def _high_rules(v: dict[str, Any]) -> frozenset:
    return frozenset((f["rule"], (f.get("message_vi") or f.get("message") or "")[:80]) for f in v.get("findings") or []
                     if f.get("severity") == "high")


def _fix_stop(st: AskState, v: dict[str, Any]) -> str | None:
    """Lý do dừng vòng sửa bằng model (Day04: no-progress detector + budget cap), None khi còn sửa tiếp được.
    - không tiến triển: vòng vừa sửa ra đúng SQL cũ, hoặc còn đúng những lỗi mức cao như vòng trước;
    - hết thời gian: ngân sách lượt không đủ cho thêm một lần gọi model và kiểm lại."""
    from lvda import obs

    prev = (st.get("attempts") or [])[-1:] or None
    if prev and st.get("sql_source") == "fix":
        last = prev[0]
        if " ".join((last.get("sql") or "").split()) == " ".join((st.get("sql") or "").split()):
            return "no_progress"
        if _high_rules(last.get("verification") or {}) == _high_rules(v) and _high_rules(v):
            return "no_progress"
    if obs.expired(FIX_MIN_S):
        return "budget"
    return None


def _fix_budget_ok(st: AskState) -> bool:
    """Còn vòng sửa và còn thời gian trong ngân sách lượt (dùng chung cho các đường viết lại từ M12)."""
    from lvda import obs

    return st.get("rounds", 0) < config.MAX_FIX_ROUNDS and not obs.expired(FIX_MIN_S)


def after_m11(st: AskState) -> str:
    v = st["verdict"]["verdict"]
    if v in ("green", "yellow", "unchecked"):
        return "m12"
    if v == "red" and st.get("repair"):  # n_m11 chỉ đặt repair khi còn vòng sửa
        return {"rule": "rulefix", "missing": "m6", "logic": "m10"}[st["repair"]["kind"]]
    if v == "red" and st["verdict"].get("executable") and not _privacy_red(st["verdict"]):
        return "m12"  # hết vòng sửa vẫn Đỏ: vẫn chạy, câu trả lời mang cờ Đỏ và giao diện ẩn số sau lý do
    return "held"


def _privacy_red(v: dict[str, Any]) -> list[dict[str, Any]]:
    """Lỗi mức cao về dữ liệu cá nhân (lộ cột cá nhân, suy thuộc tính từ cột cá nhân) còn lại sau mọi vòng sửa: không chạy.
    Con số dựa trên quy ước bịa từ dữ liệu cá nhân thì ẩn sau nút “Vẫn xem” cũng không đủ."""
    return [f for f in v.get("findings") or [] if f["rule"] in ("V10", "Q05") and f["severity"] == "high"]


def n_rulefix(st: AskState) -> dict:
    """Sửa bằng luật AST cho đường chỉ số: thêm bộ lọc bắt buộc / lọc 1 dòng mỗi đơn rồi biên dịch lại (0 LLM)."""
    t0 = time.perf_counter()
    mm = st["metric_match"]
    v = st["verdict"]
    add, notes = metric_sql.fix_filters(v["findings"])
    extra = list(dict.fromkeys((st.get("extra_filters") or []) + add))
    interp = {"time": mm["slots"].get("time"), "dimension": mm["slots"].get("dimension"), "top": mm["slots"].get("top")}
    sql, _ = metric_sql.build(mm["metric"], interp, wrong=False, extra_filters=extra)
    return {"sql": sql, "sql_source": "rulefix", "extra_filters": extra, "sql_notes": notes, "repair": None,
            "trace": [_step("M11 sửa bằng luật AST", t0, kind="tool", added=add)]}


def n_held(st: AskState) -> dict:
    v = st["verdict"]
    if v["verdict"] == "blocked":
        return {"outcome": {"status": "blocked", "answer": {"text": v.get("blocked_reason", "Câu SQL bị chặn."), "headline": None}}}
    priv = _privacy_red(v)
    if priv:
        cols = sorted({c for f in priv for c in ((f.get("fix") or {}).get("pii_derived") or (f.get("fix") or {}).get("columns") or [])})
        what = f" ({', '.join(c.rsplit('.', 1)[-1] for c in cols)})" if cols else ""
        derived = any(f["rule"] == "Q05" for f in priv)
        return {"outcome": {"status": "held", "answer": {
            "text": ("Không chạy: cách tính phải tự suy thuộc tính từ cột dữ liệu cá nhân" + what + ", nên con số không có căn cứ. "
                     "Có thể dữ liệu không có cột cho thuộc tính bạn hỏi." if derived else
                     "Không chạy: câu SQL vẫn trả cột dữ liệu cá nhân" + what + " sau các lần sửa."),
            "headline": None}}}
    stop = st.get("fix_stop")
    why = {"no_progress": "các lần sửa không tiến triển (vẫn đúng lỗi cũ)",
           "budget": "đã hết thời gian dành cho câu này"}.get(stop or "", f"sau {config.MAX_FIX_ROUNDS} lần sửa")
    return {"outcome": {"status": "held", "answer": {
        "text": f"Không chạy câu SQL: {why}, vẫn không kiểm được. Bạn hỏi lại rõ hơn giúp mình.",
        "headline": None}}}


# ================================================================== M12, M13
def n_m12(st: AskState) -> dict:
    t0 = time.perf_counter()
    params = (st.get("values") or {}).get("params") or {}
    metric_path = st.get("sql_source") in ("metric", "rulefix")
    try:
        gate = execute.explain_gate(st["sql"], params, strict=not metric_path)
    except Exception as e:  # noqa: BLE001
        gate = {"ok": True, "issues": [], "warnings": [f"Không chạy được EXPLAIN: {str(e).splitlines()[0][:120]}"]}
    if not gate["ok"] and _can_rewrite(st):
        # SQL do LLM viết quá nặng (truy vấn con tương quan cho từng dòng lưới, tích Đề-các lớn): cho viết lại một vòng thay vì
        # chặn luôn; cách tính thường giữ được, chỉ đổi cách viết
        msg = ("SQL bị chặn trước khi chạy vì quá nặng: " + "; ".join(gate["issues"]) + ". Giữ nguyên cách tính và kết quả, viết "
               "lại cho nhẹ: thay truy vấn con tương quan bằng gộp một lần rồi hàm cửa sổ (SUM(...) OVER (PARTITION BY ... ORDER "
               "BY ...)) cho số cộng dồn; chỉ CROSS JOIN các tập nhỏ đã gộp (danh sách kỳ, danh sách nhóm), không CROSS JOIN bảng chi "
               "tiết.")
        return _rewrite(st, "E04", msg, exec_info={"gate": gate},
                        trace=[_step("M12 cổng EXPLAIN → viết lại", t0, kind="tool", **gate)])
    if not gate["ok"]:
        return {"exec_info": {"gate": gate}, "outcome": {"status": "blocked", "answer": {
            "text": "Truy vấn bị chặn trước khi chạy vì quá nặng: " + "; ".join(gate["issues"]), "headline": None}},
            "trace": [_step("M12 cổng EXPLAIN", t0, kind="tool", **gate)]}
    ref_sql = None
    mm = st.get("metric_match") or {}
    no_ref = ablate.on("reconcile")
    if metric_path and mm.get("metric") and not no_ref:
        interp = {"time": mm["slots"].get("time"), "dimension": mm["slots"].get("dimension"), "top": mm["slots"].get("top")}
        ref_sql = metric_sql.reference_sql(mm["metric"], interp)
        if st.get("extra_filters"):
            ref_sql, _ = metric_sql.build(mm["metric"], interp, wrong=False, extra_filters=[f for f in st["extra_filters"]
                                                                                          if "payment_sequential" not in f and "is_latest" not in f])
        if re.sub(r"\s+", " ", ref_sql).strip().lower() == re.sub(r"\s+", " ", st["sql"]).strip().lower():
            ref_sql = None
    (result, err), ref = execute.run_with_reference(st["sql"], params, ref_sql)
    recon = None
    if ref_sql and result:
        from lvda.agent.pipeline import reconcile

        rres, rerr = ref
        recon = reconcile(result, rres) if rres else {"status": "error", "error": rerr}
        recon["reference_sql"] = ref_sql
    elif metric_path:
        recon = {"status": "skipped"} if no_ref else {"status": "same_sql"}
    compare = None
    tc = st["time_ctx"].get("compare")
    if result and metric_path and tc and mm.get("metric"):
        csql, _ = compile_sql(mm["metric"], mm["slots"], mm["slots"].get("filters", []), time_override=tc)
        compare, _ = execute.run(csql)
        if compare:
            compare = {**compare, "label": tc["label"], "sql": csql}
    from lvda.rag.index import sync_mark

    fresh = sync_mark(st["ctx"]["database_id"])
    info = {"gate": gate, "reconciliation": recon, "compare": compare,
            "freshness": {"sync_mark": fresh, "data_until": st["time_ctx"].get("anchor")}}
    out: dict[str, Any] = {"result": result, "exec_info": info,
                           "trace": [_step("M12 thực thi an toàn", t0, kind="tool", rows=len(result["rows"]) if result else 0,
                                           error=err, warnings=gate.get("warnings"), params=list(params),
                                           reconcile=(recon or {}).get("status"), compare=bool(compare))]}
    if err:
        out["outcome"] = {"status": "error", "answer": {"text": err, "headline": None}}
    elif result and _can_rewrite(st) and GROUPED.search(st["sql"]) and (dup := _dup_groups(result)):
        # cùng một nhóm ra nhiều dòng (“Miền Trung, 2024” hai lần): SQL quên gộp ở tầng ngoài (gộp theo tỉnh rồi chỉ đổi nhãn
        # thành miền). Số như vậy sai, biểu đồ đè giá trị; bắt viết lại, không tốn LLM khi kết quả không trùng
        names, example, n = dup
        msg = (f"Kết quả có nhiều dòng cùng một nhóm ({', '.join(names)} = {example} xuất hiện {n} lần): SQL chưa gộp theo đúng các "
               f"cột nhóm ở tầng ngoài cùng. GROUP BY {', '.join(names)} ở câu SELECT cuối và tính lại số đo (SUM/COUNT) cho mỗi nhóm.")
        out.update(_rewrite(st, "E02", msg, trace=out["trace"] + [
            _step("M12 nhóm trùng → viết lại", t0, kind="tool", columns=names, example=str(example), times=n)]))
    elif result and _can_rewrite(st) and GROUPED.search(st["sql"]) \
            and (op := _opaque_ids(st["ctx"]["database_id"], result, st["question_raw"])):
        # nhóm theo mã băm mà warehouse không có tên (product_id 513f5b5e…): người đọc không hiểu danh sách mã. Bắt viết lại theo
        # cấp có tên (luật 15); hết vòng sửa thì M13 nói thẳng là không có tên và gợi ý câu hỏi theo cấp đó
        msg = (f"{op['text']} Câu hỏi không xin đích danh từng mã: nhóm theo cấp có tên của đối tượng (ví dụ danh mục) thay cho mã, "
               "và ghi vào assumptions là warehouse không có tên nên thống kê theo cấp đó.")
        out.update(_rewrite(st, "E03", msg, trace=out["trace"] + [
            _step("M12 kết quả chỉ có mã → viết lại theo cấp có tên", t0, kind="tool")]))
    elif result and st.get("sql_source") in ("llm", "fix"):
        r = _coverage(st, result)
        out["trace"] = out["trace"] + r.pop("trace", [])
        out.update(r)
    return out


GROUPED = re.compile(r"\bgroup\s+by\b", re.I)  # chỉ kiểm câu có gộp: câu liệt kê dòng thô được phép trùng nhóm


def _dup_groups(result: dict) -> tuple[list[str], str, int] | None:
    """Tổ hợp giá trị các cột nhóm xuất hiện nhiều lần (khi kết quả có cả cột nhóm và cột số đo): (cột, ví dụ, số lần)."""
    rows = result.get("rows") or []
    if len(rows) < 2:
        return None
    cols = execute.adhoc_columns(result)
    yearish = lambda j: all(isinstance(r[j], int) and 1900 <= r[j] <= 2100 for r in rows)  # noqa: E731
    dims = [i for i, c in enumerate(cols) if c["kind"] == "dimension" or (i < len(cols) - 1 and yearish(i))]
    if not dims or len(dims) == len(cols):
        return None
    seen: dict[tuple, int] = {}
    for r in rows:
        k = tuple(r[i] for i in dims)
        seen[k] = seen.get(k, 0) + 1
    worst = max(seen.items(), key=lambda kv: kv[1])
    if worst[1] < 2:
        return None
    return [cols[i]["key"] for i in dims], ", ".join(str(v) for v in worst[0]), worst[1]


def _coverage(st: AskState, result: dict) -> dict:
    """Bảng SQL đọc chưa có dữ liệu tới kỳ được hỏi, hoặc kết quả rỗng/NULL.

    - Có bảng khác phủ được kỳ (bảng nguồn JEV chọn) và còn vòng sửa → bỏ bảng thiếu, nạp bảng kia, M10 viết lại.
    - Không có bảng nào phủ → không gọi thêm LLM: đánh dấu no_data để M13 nói rõ dữ liệu mới tới đâu (COUNT ra 0 trên
      kỳ chưa có dữ liệu cũng là "không có dữ liệu", không phải 0).
    - Rỗng mà các bảng đều phủ kỳ → còn vòng sửa thì nhờ M10 xem lại điều kiện."""
    from lvda.rag import understand
    from lvda.rag.replies import sql_facts

    t0 = time.perf_counter()
    cat = catalog_for(st["ctx"]["database_id"])
    tm = (st.get("time_ctx") or {}).get("main")
    used = [t for t in sql_facts(st["sql"])["tables"] if t in cat.columns]
    g = retrieve.gaps(cat, used, tm["start"]) if tm else {}
    empty = execute.is_empty(result)
    if not g and not empty:
        return {}
    early = retrieve.before_data(cat, used, tm["end"]) if tm and tm.get("end") and empty else {}
    if early:
        # kỳ được hỏi nằm trước ngày đầu tiên có dữ liệu của chính các bảng SQL đọc (hỏi 2023, đơn hàng có từ 01/2024): rỗng là
        # câu trả lời đúng. Không viết lại SQL (LLM chỉ sinh lại y hệt hoặc đổi sang câu hỏi khác), không gọi thêm LLM
        sl = st.get("schema_slice") or {}
        return {"schema_slice": {**sl, "too_early": {t: [a.strftime("%m/%Y"), b.strftime("%m/%Y") if b else None]
                                                       for t, (a, b) in early.items()}},
                "trace": [_step("M12 kiểm phủ kỳ: kỳ hỏi trước ngày đầu của dữ liệu", t0, kind="tool",
                                tables={t: str(v[0]) for t, v in early.items()})]}
    tc = st.get("time_ctx") or {}
    if g and tm and not tc.get("reanchored") and "time_from_basis" not in (st.get("flags") or []) and _rewrite_ok(st) \
            and _relative(st, tm):
        # “2 tháng gần đây”, “mới nhất”: mốc là ngày mới nhất của warehouse, nhưng bảng câu hỏi dùng dừng sớm hơn. Tính lại kỳ
        # theo ngày mới nhất của chính bảng đó rồi viết lại SQL, thay vì trả “không có dữ liệu”
        end = max(g.values())
        new = m0.parse_time(st.get("question_ascii") or "", end).get("main")
        if new and new.get("start") and new.get("start") != tm.get("start"):
            names = ", ".join(t.split(".", 1)[-1] for t in g)
            d = end.strftime("%d/%m/%Y")
            tc2 = {**tc, "main": new, "anchor": end.isoformat(),
                   "reanchored": {"tables": names, "until": d, "from": tm.get("label"), "to": new.get("label")}}
            msg = (f"Bảng {names} chỉ có dữ liệu tới {d}. Câu hỏi dùng mốc tương đối nên tính lại kỳ là {new['label']} "
                   f"[{new['start']}, {new['end']}). Viết lại SQL lọc đúng khoảng này.")
            return _rewrite(st, "E01", msg, time_ctx=tc2, trace=[
                _step("M12 tính lại kỳ theo bảng được dùng", t0, kind="tool", tables=names, until=d, time=new["label"])])
    sl = st.get("schema_slice") or {}
    stale = {**(sl.get("stale") or {}), **{t: d.strftime("%d/%m/%Y") for t, d in g.items()}}
    rounds_left = _rewrite_ok(st)
    label = tm["label"] if tm else "điều kiện này"
    src = understand.pick(st.get("reading"), "source")
    alt = [src] if src and src not in g and not retrieve.gaps(cat, [src], tm["start"] if tm else "") else []
    if g and not (alt and rounds_left):
        # no_data ghi riêng các bảng SQL thật sự đọc: câu trả lời nói về chúng, không về bảng M6 đã loại
        return {"schema_slice": {**sl, "stale": stale, "no_data": {t: d.strftime("%d/%m/%Y") for t, d in g.items()}},
                "trace": [_step("M12 kiểm phủ kỳ: không có dữ liệu", t0, kind="tool", gaps=stale)]}
    if not rounds_left:
        return {"schema_slice": {**sl, "stale": stale}}
    from lvda.rag.generate import THRESH_ASK, asks_threshold

    th = asks_threshold(st["question_raw"])
    if not g and (th if th is not None else THRESH_ASK.search(st.get("question_ascii") or "")):
        # câu hỏi có ngưỡng (“bang nào có hơn 100 đơn hủy”) và bảng phủ đủ kỳ: rỗng nghĩa là không nhóm nào đạt ngưỡng, là
        # câu trả lời đúng. Cho viết lại thì LLM hay hạ ngưỡng (> 0) để có dòng, ra số trả lời câu hỏi khác.
        return {"trace": [_step("M12 kết quả trống: không nhóm nào đạt ngưỡng", t0, kind="tool")]}
    sl2 = {**sl, "tables": [t for t in sl.get("tables", []) if t["table"] not in g], "stale": stale}
    added = retrieve.add_tables(sl2, cat, st["ctx"]["perm"], alt)
    why = "; ".join(f"{t.split('.', 1)[-1]} mới có dữ liệu tới {d}" for t, d in stale.items() if t in g)
    msg = (f"Bảng đã dùng chưa có dữ liệu cho {label} ({why}). Dùng {', '.join(alt)} có dữ liệu kỳ này." if g else
           f"Kết quả trống cho {label}. Kiểm lại điều kiện lọc, cột thời gian và bảng đã chọn; viết lại cho đúng số liệu câu hỏi hỏi.")
    return _rewrite(st, "E01", msg, schema_slice=sl2,
                    trace=[_step("M12 kiểm phủ kỳ → viết lại", t0, kind="tool", gaps=stale, added=added, empty=empty)])


RELATIVE_WORDS = re.compile(r"\b(gan day|gan nhat|moi nhat|vua qua|vua roi|hien tai|hom nay|tuan nay|thang nay|nam nay)\b")


def _relative(st: AskState, tm: dict[str, Any]) -> bool:
    from lvda.rag import cues

    if tm.get("window") in ("rolling", "todate"):
        return True
    rel = cues.flag(st.get("question_raw") or "", "relative")  # JEV; không chắc thì luật “gần đây”, “tháng trước”
    if rel is not None:
        return rel
    qa = st.get("question_ascii") or ""
    return bool(REL_ASCII.search(qa) or RELATIVE_WORDS.search(qa))


def after_m12(st: AskState) -> str:
    if st.get("outcome"):
        return "m14"
    return "m10" if set((st.get("repair") or {}).get("rules") or ["-"]) <= M12_RULES else "m13"


# Các lỗi phát hiện ở M12 (cổng EXPLAIN, sau khi chạy) quay lại M10 qua cùng một cửa và dùng chung bộ đếm vòng sửa:
# E01 kỳ hay bảng không phủ dữ liệu, E02 nhóm trùng, E03 nhóm theo mã không tên, E04 SQL quá nặng
M12_RULES = {"E01", "E02", "E03", "E04"}


def _can_rewrite(st: AskState) -> bool:
    """SQL do LLM viết và còn vòng sửa (SQL của chỉ số chuẩn không viết lại)."""
    return st.get("sql_source") in ("llm", "fix") and _rewrite_ok(st)


def _rewrite_ok(st: AskState) -> bool:
    """Còn được viết lại SQL sau EXPLAIN / sau khi chạy (E01–E04): còn vòng sửa và lớp này không bị tắt (ablation)."""
    return _fix_budget_ok(st) and not ablate.on("exec_rewrite")


def _rewrite(st: AskState, rule: str, msg: str, **out: Any) -> dict:
    """Một vòng sửa từ M12: đưa lỗi về M10, tăng bộ đếm vòng chung."""
    return {**out, "rounds": st.get("rounds", 0) + 1,
            "repair": {"kind": "logic", "rules": [rule], "findings": [{"rule": rule, "message": msg, "fix": None}]}}


def _same_as_before(st: AskState, result: dict | None) -> dict[str, Any] | None:
    """Lượt mà câu này dựa vào (lượt được nối, hoặc lượt có câu đã viết lại) khi câu hỏi khác mà SQL hay kết quả trùng y hệt.
    Trả lượt đó (để giải thích), không thì None."""
    ctx = st["ctx"]
    base = ctx.get("prev") or ctx.get("basis_run")
    if not base or not result or base.get("status") != "answered" or not base.get("final_sql"):
        return None
    if " ".join(base["question"].lower().split()) == " ".join(st["question_raw"].lower().split()):
        return None  # hỏi lại đúng câu cũ: trả lại kết quả là đúng
    sq = lambda s: re.sub(r"\s+", " ", s or "").strip().lower().rstrip(";")  # noqa: E731
    if sq(base["final_sql"]) == sq(st.get("sql")) or execute.same_result(result, base.get("result")):
        return base
    return None


def n_m13(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    mm = st.get("metric_match") or {}
    result = st["result"]
    metric_path = st.get("sql_source") in ("metric", "rulefix")
    if metric_path:
        ans = execute.answer_metric(mm["metric"], mm["slots"], result, st["question_raw"])
        focus = _focus_rows(st, result)
        if focus:
            from lvda.agent.answer import _label, format_value

            # “vậy bang đó tỉ lệ hủy bao nhiêu”: trả đúng các nhóm của lượt trước trước, bảng đủ vẫn ở dưới
            m = mm["metric"]
            fv = lambda v: format_value(v, m.get("format", "number"), m.get("unit") or "")  # noqa: E731
            ans["points"] = [f"{_label(r[0])}: {fv(r[-1])}" for r in focus[:10]] + (ans.get("points") or [])[:1]
            ans["focus"] = [r[0] for r in focus]
            ans["text"] = ans["text"].rstrip(".") + f". Các {(DIMENSIONS[mm['slots']['dimension']]['label']).lower()} ở câu trước:"
        elif (st.get("turn_memory") or {}).get("focus") == [] and _refers_groups(st) \
                and (mm.get("slots") or {}).get("dimension") == (st.get("turn_memory") or {}).get("dimension"):
            dl = DIMENSIONS[mm["slots"]["dimension"]]["label"].lower()
            ans["text"] = (f"Câu trước không có {dl} nào đạt điều kiện, nên mình đưa số của tất cả các {dl}. " + ans["text"])
    else:
        same = _same_as_before(st, result)
        if same:
            # câu hỏi khác mà chạy ra y hệt kết quả của lượt nó dựa vào (“tại sao không có nam” chạy lại đúng cách tính cũ):
            # chưa trả lời được gì mới. Giải thích kết quả đó bằng SQL, giả định và truy vấn kiểm, không đưa lại số cũ.
            # Xét trên SQL và kết quả, không theo chữ của câu hỏi
            ans, use = replies.challenge(ctx["database_id"], st["question_raw"], same, role=ctx["role"])
            ans["text"] = "Chạy lại cho ra đúng kết quả của câu trước. " + ans["text"]
            return {"outcome": _replied(ans), "result": None,
                    "trace": [_text_step("M13 cùng kết quả với câu trước → giải thích", t0, use)]}
        sl = st.get("schema_slice") or {}
        # mọi quyền: danh sách mã băm thì kỹ sư cũng không đọc được
        opaque = _opaque_ids(ctx["database_id"], result, st["question_raw"])
        if opaque:
            return {"outcome": {"status": "refused", "answer": {"text": opaque["text"], "headline": None,
                                                                 "suggestions": opaque["suggestions"]}},
                    "result": None, "trace": [_step("M13 kết quả chỉ có mã, không có tên", t0, kind="tool")]}
        labels = st.get("col_labels") or {}
        result, labels = execute.percent_scale(result, labels, st.get("sql") or "")  # “13,33” (SQL nhân 100) → “13,3%”
        dist = execute.distribution(result, labels)
        if dist:
            # câu hỏi phân bố: bảng “khoảng → số dòng”, câu trả lời nói về đại lượng được chia, biểu đồ cột theo thứ tự khoảng
            result, ans = dist["result"], dist["answer"]
        else:
            ans = execute.answer_adhoc(result, st["question_raw"], sl.get("no_data") or sl.get("stale"), no_data=bool(sl.get("no_data")),
                                       period=(st["time_ctx"].get("main") or {}).get("label"), labels=labels)
            ans.setdefault("columns", execute.adhoc_columns(result, labels))
    early = (st.get("schema_slice") or {}).get("too_early") if ans.get("empty") else None
    if early:
        # nói theo đúng bảng câu hỏi dùng, không theo khoảng dữ liệu của cả warehouse (bảng lịch, bảng danh mục có thể sớm hơn)
        tm_ = (st["time_ctx"].get("main") or {})
        span_ = "; ".join(f"{t.split('.', 1)[-1]} có dữ liệu từ {a}" + (f" đến {b}" if b else "") for t, (a, b) in early.items())
        ans["text"] = f"Không có dữ liệu cho {tm_.get('label') or 'kỳ này'}: {span_}."
        ans["numbers"] = [*ans.get("numbers", []), *re.findall(r"\d+", span_)]
    note = _period_outside(st) if ans.get("empty") and not early else None
    if note:
        # kỳ được hỏi nằm ngoài khoảng dữ liệu: nói rõ dữ liệu có đến đâu, không để người đọc nghĩ kỳ đó bằng 0
        ans["text"] = ans["text"].removesuffix(": truy vấn trả về trống.").rstrip(".") + f": {note}."
        ans["numbers"] = [*ans.get("numbers", []), *re.findall(r"\d+", note)]
    allowed = re.findall(r"\d+", ((st["time_ctx"].get("main") or {}).get("label", ""))) + ["5"] + ans.pop("numbers", [])
    bad = execute.numeric_guard(ans["text"], result, st["question_raw"], allowed)
    # câu ad-hoc: mức Vàng (chưa có chỉ số chuẩn) đã hiện ở phiếu kiểm; phần giả định chỉ giữ điều người đọc số cần biết
    assumptions = list(mm["metric"].get("assumptions", [])) if metric_path else \
        [a for a in (st.get("sql_notes") or []) if isinstance(a, str) and a.strip()
         and not a.startswith(("Bảng không có trong catalog", "Thiếu tham số", "SQL chứa", "Dựng SQL tất định"))][:3]
    cap = None
    out_years = _years_outside(st)
    if out_years:
        assumptions.append(out_years)
        cap = "yellow"
    for n in (st.get("values") or {}).get("notes", []):
        assumptions.append(_readable_note(ctx["database_id"], n))
    stale = (st.get("schema_slice") or {}).get("stale") or {}
    if stale and not ans.get("empty"):
        assumptions.append("Không dùng " + ", ".join(f"{t.split('.', 1)[-1]} (mới có dữ liệu tới {d})" for t, d in stale.items())
                           + " vì chưa phủ kỳ được hỏi")
    if metric_path and mm.get("dim_note"):
        assumptions.append(mm["dim_note"])
    if metric_path and mm.get("alternatives"):
        assumptions.append(f"Cụm từ cũng có thể là {', '.join(a['name_vi'] for a in mm['alternatives'])}; đang dùng {mm['metric']['name_vi']}")
    tm = st["time_ctx"].get("main")
    if tm and tm.get("inferred_year"):
        assumptions.append(f"Không ghi năm nên hiểu là {tm['label']}" + (" (năm duy nhất có dữ liệu)" if tm.get("event") else
                                                                         " (năm gần nhất có dữ liệu)"))
    ra = st["time_ctx"].get("reanchored")
    if ra:
        assumptions.append(f"Bảng {ra['tables']} mới có dữ liệu tới {ra['until']}, nên kỳ tương đối được tính tới ngày đó: {ra['to']}")
    und = st["time_ctx"].get("understood")
    if und and und.get("phrase"):
        assumptions.append(f"Hiểu “{und['phrase']}” là {und['label']}")
    if st["time_ctx"].get("reshaped"):
        tc_ = st["time_ctx"]
        assumptions.append(f"Hiểu là xét từng kỳ: {tm['label']}" + (f" so với {tc_['compare']['label']}" if tc_.get("compare") else "")
                           + ", không gộp thành một khoảng")
    relative = bool(tm) and _relative(st, tm)
    if relative or \
            ((st["time_ctx"].get("compare") or {}).get("compare_kind") not in (None, "pair")):
        # “tháng trước” với dữ liệu lịch sử: nói rõ tính từ ngày dữ liệu mới nhất, không phải từ hôm nay thật
        at = st["time_ctx"].get("anchor_table")
        assumptions.append(f"Mốc “hôm nay” là ngày dữ liệu mới nhất{f' của bảng {at}' if at else ''}: {st['time_ctx']['anchor']}"
                           + (f", nên hiểu là {tm['label']}" if relative and tm.get("label") else ""))
    if "time_from_basis" in (st.get("flags") or []):
        assumptions.append(f"Giữ kỳ của câu trước: {tm['label']}" if tm else "Giữ như câu trước: không lọc theo thời gian")
    if st["followup"]["mode"] != "none":
        assumptions.append(f"Hiểu câu hỏi nối tiếp là: “{st['rewritten_question']}”")
    elif (st.get("turn") or {}).get("rewritten"):
        assumptions.append(f"Hiểu câu sửa ý là: “{st['turn']['rewritten']}”")
    if bad:
        assumptions.append("Có số không có trong kết quả truy vấn nên đã dùng bản soạn sẵn")
    info = st.get("exec_info") or {}
    cmp_ = info.get("compare")
    text = ans["text"]
    flt = (mm.get("slots") or {}).get("filters") if metric_path else (st.get("values") or {}).get("value_links")
    if flt:
        text = text.rstrip(".") + " (lọc: " + ", ".join(_filter_label(ctx["database_id"], f) for f in flt) + ")."
    compared = False
    if cmp_ and cmp_.get("rows") and result["rows"] and len(result["columns"]) == 1:
        from decimal import Decimal

        from lvda.agent.answer import format_value

        a, b = result["rows"][0][0], cmp_["rows"][0][0]
        if isinstance(a, (int, float, Decimal)) and isinstance(b, (int, float, Decimal)) and b:
            a, b = float(a), float(b)
            pct = (a - b) / abs(b) * 100
            delta = f"{'+' if pct >= 0 else '−'}{abs(pct):.1f}".replace(".", ",")
            fmt, unit = mm["metric"].get("format", "number"), mm["metric"].get("unit") or ""
            # câu hỏi "tăng bao nhiêu" cần cả mức chênh, không chỉ số kỳ trước
            text += (f" So với {cmp_['label']} ({format_value(b, fmt, unit)}): {'tăng' if a >= b else 'giảm'} "
                     f"{format_value(abs(a - b), fmt, unit)} ({delta}%).")
            compared = True
    if st["time_ctx"].get("compare") and not compared and not metric_path and result:
        # câu ad-hoc: SQL tự viết thường trả cả hai kỳ (cột “revenue_2024”, “revenue_2025”, hay dòng theo năm) → đã so
        c = st["time_ctx"]["compare"]
        key = str(c.get("start", ""))[:4 if c.get("grain") == "year" else 7]
        seen = " ".join(map(str, result.get("columns") or [])) + " " + " ".join(str(v) for r in result.get("rows") or [] for v in r[:-1])
        compared = bool(key) and key in seen
    if st["time_ctx"].get("compare") and not compared:
        # câu hỏi cần so với kỳ trước mà không so được: không được Xanh như một câu trả lời đầy đủ
        assumptions.append(f"Chưa so được với {st['time_ctx']['compare']['label']}: chỉ có số của {(tm or {}).get('label', 'kỳ được hỏi')}")
        cap = "yellow"
    one = execute.single_valued(result, st.get("sql") or "", st.get("col_labels") or {})
    if one:
        # chia theo một cột mà mọi dòng cùng một giá trị (toàn “Nữ”): không tách được nhóm nào, thường là cách tính sai
        # (thuộc tính tự suy) hoặc dữ liệu chỉ có một nhóm. Xét trên kết quả và SQL, không theo chữ của câu hỏi
        assumptions.append(f"Cột “{one['label']}” chỉ có một giá trị ({one['value']}) ở mọi dòng, nên cách chia theo cột này không "
                           "tách được nhóm nào: có thể cách tính sai, hoặc dữ liệu chỉ có một nhóm")
        cap = cap or "yellow"
    cat = catalog_for(ctx["database_id"])
    fp = (st["verdict"].get("fingerprint") or {})
    lineage = cat.to_raw(set(fp.get("measures_flat", []) or [])) if fp else []
    answer = {**ans, "text": text, "assumptions": assumptions, "reconciliation": info.get("reconciliation") or ({"status": "no_definition"} if not metric_path else None),
              "freshness": info.get("freshness"), "sources": lineage[:8], "compare": cmp_ and {k: cmp_[k] for k in ("label", "rows", "columns")}}
    out: dict[str, Any] = {"outcome": {"status": "answered", "answer": answer, "cap": cap},
                           "trace": [_step("M13 soạn đáp án & Numeric Guard", t0, kind="tool", unsupported_numbers=bad)]}
    if ans.get("empty") and (st.get("schema_slice") or {}).get("no_data"):
        out["result"] = None  # "0" trên kỳ chưa có dữ liệu không phải số liệu thật: không hiện bảng kết quả
    elif result is not st.get("result"):
        out["result"] = result  # bảng đã đổi dạng (phân bố: “khoảng → số dòng”)
    return out


FOCUS_ASK = re.compile(r"\b(bang|danh muc|nhom|loai|nguoi ban|khach|thang) (do|nay|tren|vua roi|vua co)\b|\b(cac|nhung) (bang|danh muc|nhom) (do|nay|tren)\b")


def _refers_groups(st: AskState) -> bool:
    """Câu người dùng gõ (không phải câu đã viết lại) nhắc tới chính các nhóm của câu trả lời trước (“bang đó”). JEV trước,
    luật chỉ trỏ là dự phòng."""
    from lvda.rag import cues

    f = cues.flag(st["question_raw"], "refers")
    return f if f is not None else bool(FOCUS_ASK.search(turn._ascii(st["question_raw"].lower())))


def _focus_rows(st: AskState, result: dict[str, Any]) -> list[list[Any]]:
    """Các dòng ứng với nhóm của lượt trước (bộ nhớ lượt giữ focus) khi câu hỏi tiếp nói “bang đó”, cùng chiều chia."""
    mem = st.get("turn_memory") or {}
    slots = (st.get("metric_match") or {}).get("slots") or {}
    if mem.get("focus") is None or not slots.get("dimension") or slots.get("dimension") != mem.get("dimension"):
        return []
    if not _refers_groups(st):
        return []
    want = {str(x) for x in mem["focus"]}
    return [r for r in result.get("rows") or [] if str(r[0]) in want]


def _opaque_ids(database_id: int, result: dict[str, Any], question: str) -> dict[str, Any] | None:
    """Kết quả chỉ nhóm theo mã băm (product_id 513f5b5e…) và warehouse không có cột tên cho thực thể đó: người dùng nghiệp
    vụ không đọc được danh sách mã. Nói thẳng là không có tên, gợi ý nhóm theo cột mô tả của cùng bảng (danh mục)."""
    from lvda.rag.engineer import _d, _desc
    from lvda.rag.execute import HEXLIKE

    cols, rows = result.get("columns") or [], result.get("rows") or []
    if len(rows) < 2:
        return None
    text_cols = [j for j, _ in enumerate(cols) if any(isinstance(r[j], str) for r in rows)]
    # cột nhóm đầu tiên là mã băm (kể cả khi có thêm cột danh mục bên cạnh: mỗi dòng vẫn là một mã không đọc được)
    if not text_cols or not all(HEXLIKE.match(str(r[text_cols[0]])) for r in rows if r[text_cols[0]] is not None):
        return None
    idc = str(cols[text_cols[0]])
    cat = catalog_for(database_id)
    desc = _desc(database_id)
    owners = [t for t, cs in cat.columns.items() if idc in cs and t.split(".")[0] in cat.allowed_schemas
              and (cat.meta.get("grains") or {}).get(t) == [idc]]
    if not owners:
        return None
    t = owners[0]
    others = [c for c, typ in cat.columns[t].items() if c != idc and typ in ("text", "varchar", "character varying")]
    if any(re.search(r"(^|_)(name|title|ten)$", c) for c in others):
        return None  # có cột tên: lỗi ở SQL (không lấy tên), không phải warehouse thiếu
    entity = (_d(desc, f"{t}.{idc}") or idc).lower()
    group = next((c for c in others if re.search(r"categor|type|group|loai|nhom|danh_muc", c) and not c.endswith("_pt")), None) or \
        (others[0] if others else None)
    glabel = (_d(desc, f"{t}.{group}") or group or "").lower() if group else ""
    glabel = re.sub(r"^tên\s+", "", glabel)
    glabel = re.sub(r"\s+tiếng \w+(?: \w+)*$", "", glabel)
    word = entity.removeprefix("mã ").strip()
    text = (f"Warehouse không có tên {word}, chỉ có {entity} dạng chuỗi ký tự ngẫu nhiên, nên danh sách theo mã không đọc được."
            + (f" Có thể xem theo {glabel} thay thế." if glabel else ""))
    sug = []
    if glabel:
        alt = re.sub(rf"\b{re.escape(word)}\b", glabel, question, flags=re.I)
        sug.append(alt if alt != question else f"{question.rstrip(' ?.')} theo {glabel}")
    return {"text": text, "suggestions": sug}


def _filter_label(database_id: int, f: dict[str, Any]) -> str:
    """“bang của khách là SP” thay cho “state = SP”: tên cột lấy từ mô tả trong catalog (warehouse nào có mô tả cũng dùng
    được), không có mô tả thì giữ tên cột."""
    try:
        name = engineer._d(engineer._desc(database_id), f["column"])
    except Exception:  # noqa: BLE001 - nhãn đẹp chỉ là phụ, lỗi thì dùng tên cột
        name = ""
    name = re.split(r"\s*[(,;:]", name, maxsplit=1)[0].strip()
    if name and len(name) <= 40:
        return f"{name[:1].lower() + name[1:]} là {f['value']}"
    return f"{f['column'].rsplit('.', 1)[-1]} = {f['value']}"


COL_REF = re.compile(r"\b[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*\b")


def _readable_note(database_id: int, note: str) -> str:
    """““sp” có thể thuộc mart.dim_customers.state, mart.dim_sellers.state; đang dùng mart.dim_customers.state” →
    “… có thể thuộc bang của khách, bang của người bán; đang dùng bang của khách”: tên cột đổi sang mô tả trong catalog."""
    def label(m: re.Match) -> str:
        lab = _filter_label(database_id, {"column": m.group(0), "value": ""})
        return lab.removesuffix(" là ").strip() if not lab.endswith(" = ") else m.group(0)

    if not COL_REF.search(note):
        return note
    run = re.compile(rf"{COL_REF.pattern}(?:, {COL_REF.pattern})*")
    # hai cột cùng mô tả (dim_customers.state và fct_orders.customer_state đều là “bang của khách”): chỉ ghi một lần
    return run.sub(lambda m: ", ".join(dict.fromkeys(label(x) for x in COL_REF.finditer(m.group(0)))), note)


def _period_outside(st: AskState) -> str | None:
    """Kỳ chính nằm hẳn ngoài khoảng dữ liệu (ví dụ hỏi tháng 12/2018 khi dữ liệu dừng ở 08/2018)."""
    from lvda.profile import data_range, range_label

    tm = (st.get("time_ctx") or {}).get("main") or {}
    r = data_range(st["ctx"]["database_id"])
    if not r or not tm.get("start") or not tm.get("end"):
        return None
    s, e = date.fromisoformat(str(tm["start"])[:10]), date.fromisoformat(str(tm["end"])[:10])
    if s > r["end"] or e <= r["start"]:
        near = r["end"] if s > r["end"] else r["start"]
        tail = f", tháng gần nhất có dữ liệu là tháng {near.month}/{near.year}" if tm.get("grain") == "month" else ""
        return f"dữ liệu chỉ có từ {range_label(r)}{tail}"
    return None


def _years_outside(st: AskState) -> str | None:
    """Năm được hỏi nằm ngoài khoảng dữ liệu thật: vẫn trả lời nhưng ghi chú (Olist mẫu đã từ chối ở M2)."""
    from lvda.profile import range_label, year_outside

    for y in sorted({int(y) for y in re.findall(r"\b((?:19|20)\d\d)\b", st["question_ascii"])}):
        r = year_outside(st["ctx"]["database_id"], y)
        if r:
            return f"Dữ liệu chỉ có từ {range_label(r)}, không có năm {y}: kết quả có thể trống hoặc thiếu"
    return None


# ================================================================== M14 + đóng gói run
def _adhoc_dimension(st: AskState) -> tuple[str, list[Any]] | None:
    """Chiều chia của SQL ad-hoc (cột được GROUP BY khớp một chiều đã biết) và các nhóm trong kết quả."""
    from lvda.rag.generate import _grouped

    res = st.get("result") or {}
    if (st.get("outcome") or {}).get("status") != "answered" or not res.get("columns") or not st.get("sql"):
        return None  # kết quả rỗng (không nhóm nào đạt ngưỡng) vẫn nhớ chiều chia: câu tiếp “bang đó” vẫn hiểu là theo bang
    grouped = _grouped(st["sql"])
    if len(grouped) != 1:
        return None
    table, bare = grouped[0].rsplit(".", 1)
    key = bare if bare in DIMENSIONS else ("seller_state" if bare == "state" and "seller" in table else
                                           "customer_state" if bare == "state" else None)
    if not key or key not in DIMENSIONS:
        return None
    return key, [r[0] for r in res["rows"][:20]]


def n_m14(st: AskState) -> dict:
    t0 = time.perf_counter()
    if (st.get("outcome") or {}).get("keep_memory"):
        return {"turn_memory": st.get("turn_memory") or {}, "trace": [_step("M14 giữ ngữ cảnh lượt trước", t0, kind="tool")]}
    mm = st.get("metric_match") or {}
    slots = (mm.get("slots") or {}) | {"filters": [{"column": v["column"], "value": v["value"]} for v in (st.get("values") or {}).get("value_links", [])]}
    # câu ad-hoc (warehouse chưa có chỉ số chuẩn) cũng nhớ kỳ đã hiểu: câu tiếp “còn tháng trước?” kế thừa được
    tm = slots.get("time") or (st.get("time_ctx") or {}).get("main")
    memory = {"question": st["rewritten_question"], "metric_id": mm.get("metric_id") if mm.get("route") == "compile" or st["outcome"].get("status") == "definition" else None,
              "metric_name": (mm.get("metric") or {}).get("name_vi"), "time": tm,
              "time_label": (tm or {}).get("label"), "dimension": slots.get("dimension"),
              "dimension_label": DIMENSIONS[slots["dimension"]]["label"] if slots.get("dimension") else None,
              "filters": slots.get("filters", []), "top": slots.get("top"), "intent": (st.get("intent") or {}).get("intent")}
    adhoc_dim = _adhoc_dimension(st) if st.get("sql_source") in ("llm", "fix") and not memory["dimension"] else None
    if adhoc_dim:
        # câu ad-hoc (“bang nào có hơn 100 đơn hủy”) cũng chia theo một chiều: nhớ chiều và các nhóm trong kết quả, để câu tiếp
        # “vậy bang đó tỉ lệ hủy bao nhiêu” chia theo đúng chiều đó và chỉ ra đúng các nhóm vừa có
        memory.update(dimension=adhoc_dim[0], dimension_label=DIMENSIONS[adhoc_dim[0]]["label"], focus=adhoc_dim[1])
    cached = (st.get("outcome") or {}).get("cached_run")
    if cached:  # trúng cache: bộ nhớ lượt lấy từ cách hiểu của câu đã lưu
        it = cached.get("interpretation") or {}
        memory.update(metric_id=it.get("metric_id"), metric_name=it.get("metric_name"), time=it.get("time"),
                      time_label=(it.get("time") or {}).get("label"), dimension=it.get("dimension"),
                      dimension_label=it.get("dimension_label"), filters=it.get("filters", []))
    return {"turn_memory": memory, "trace": [_step("M14 ghi phản hồi (outbox)", t0, kind="tool")]}


def _traced(name: str, fn):
    """Node báo giai đoạn cho giao diện (lvda.obs.node) rồi chạy như cũ."""
    import functools

    from lvda import obs

    @functools.wraps(fn)
    def run(st):
        obs.node(name)
        try:
            if name in ("m5_branch", "m11"):  # đã hiểu câu: tên kết quả thay cho khung chờ trên thẻ
                obs.notify({"type": "about", **_about(st)}, once="about")
            elif name == "m12" and (st.get("verdict") or {}).get("verdict"):  # kiểm xong: dấu phán quyết trước khi có số
                obs.notify({"type": "verdict", "verdict": st["verdict"]["verdict"]}, once="verdict")
        except Exception:  # noqa: BLE001 - sự kiện giao diện không được làm hỏng lượt hỏi
            pass
        return fn(st)

    return run


def _about(st: AskState) -> dict[str, str | None]:
    """Tên ngắn của kết quả sắp trả (chỉ số chuẩn nếu khớp, không thì câu đã viết lại) và kỳ."""
    metric = ((st.get("metric_match") or {}).get("metric") or {}) if st.get("sql_source") == "metric" else {}
    title = metric.get("name_vi") or st.get("rewritten_question") or st.get("question_raw") or ""
    main = (st.get("time_ctx") or {}).get("main") or {}
    return {"title": title[:120], "sub": main.get("label") if isinstance(main, dict) else None}


def build_graph(checkpointer=None):
    g = StateGraph(AskState)
    for name, fn in [("turn", n_turn), ("guard", n_guard), ("result_op", n_result_op), ("calendar", n_calendar), ("challenge", n_challenge), ("explain", n_explain), ("why", n_why), ("chat", n_chat), ("reply", n_reply),
                     ("metric_def", n_metric_def), ("schema", n_schema), ("lineage", n_lineage), ("quality", n_quality),
                     ("sql_turn", n_sql_turn),
                     ("m0", n_m0), ("m1", n_m1), ("cached", n_cached), ("clarify_followup", n_clarify_followup),
                     ("clarify_measure", n_clarify_measure), ("clarify_time", n_clarify_time), ("m2", n_m2),
                     ("refuse", n_refuse), ("definition", n_definition), ("m3", n_m3), ("clarify_metric", n_clarify_metric),
                     ("m5_branch", n_m5_branch), ("m9a", n_m9a), ("m5_merge", n_m5_merge), ("m6", n_m6),
                     ("clarify_context", n_clarify_context), ("m7", n_m7), ("m8", n_m8), ("m9b", n_m9b), ("m10", n_m10),
                     ("m11", n_m11), ("rulefix", n_rulefix), ("held", n_held), ("m12", n_m12), ("m13", n_m13), ("m14", n_m14)]:
        g.add_node(name, _traced(name, fn))
    g.add_edge(START, "turn")
    g.add_conditional_edges("turn", after_turn, ["m0", *TEXT_NODES.values()])
    for n in ("quality", "sql_turn", "why"):  # why: kho chưa có chỉ số chuẩn cho câu này thì viết SQL như câu số liệu
        g.add_conditional_edges(n, after_engineer, ["m14", "m0"])
    g.add_edge("m0", "m1")
    g.add_conditional_edges("m1", after_m1, ["cached", "clarify_followup", "clarify_measure", "clarify_time", "m2"])
    g.add_conditional_edges("m2", after_m2, ["refuse", "definition", "m3"])
    g.add_conditional_edges("m3", after_m3, ["m11", "clarify_metric", "m5_branch", "m9a"])
    g.add_edge("m5_branch", "m5_merge")
    g.add_edge("m9a", "m5_merge")
    g.add_edge("m5_merge", "m6")
    g.add_conditional_edges("m6", after_m6, ["m7", "m8", "m9b", "clarify_context"])
    g.add_edge(["m7", "m8", "m9b"], "m10")
    g.add_conditional_edges("m10", after_m10, ["m11", "m14", "m10"])
    g.add_conditional_edges("m11", after_m11, ["m12", "rulefix", "m6", "m10", "held"])
    g.add_edge("rulefix", "m11")
    g.add_conditional_edges("m12", after_m12, ["m13", "m14", "m10"])
    for n in ("guard", "result_op", "calendar", "challenge", "explain", "chat", "reply", "metric_def", "schema", "lineage", "m13", "held", "refuse", "definition", "clarify_metric", "clarify_context", "clarify_followup", "clarify_measure", "clarify_time", "cached"):
        g.add_edge(n, "m14")
    g.add_edge("m14", END)
    return g.compile(checkpointer=checkpointer)


# ================================================================== điểm vào
_graph = None
_glock = threading.Lock()


def get_graph():
    """Graph biên dịch không checkpointer: state mỗi lượt sống trong bộ nhớ, không ghi Postgres sau từng bước."""
    global _graph
    if _graph is None:
        with _glock:
            if _graph is None:
                _graph = build_graph(None)
    return _graph


def _role(database_id: int, user_id: int | None) -> str:
    if user_id is None:
        return "engineer"
    r = db.fetch_one("SELECT role FROM app.database_members WHERE database_id = %s AND user_id = %s", (database_id, user_id))
    return (r or {}).get("role") or "viewer"


def _load_run(run_id: str | None, database_id: int) -> dict[str, Any] | None:
    if not run_id:
        return None
    return db.fetch_one("""SELECT question, status, answer, final_sql, metric_id, interpretation, final_verdict, result
                           FROM app.qa_runs WHERE id = %s AND database_id = %s""", (run_id, database_id))


def ask(database_id: int, user_id: int | None, question: str, *, context_run_id: str | None = None,
        prev_run_id: str | None = None, metric_id: str | None = None, request_id: str | None = None, persist: bool = True,
        no_cache: bool = False, conversation_id: str | None = None, reference: dict[str, Any] | None = None,
        thread_id: str | None = None, shown: str | None = None, preface: str | None = None,
        basis_run_id: str | None = None, standalone: str | None = None, relation: str | None = None,
        turn_hint: dict[str, Any] | None = None, time_change: str | None = None,
        basis_relation: str | None = None) -> dict[str, Any]:
    """context_run_id ("Hỏi tiếp"): nối thread, kế thừa chỉ số/kỳ/bộ lọc. prev_run_id (câu gần nhất trong phiên): chỉ để
    T1 hiểu câu hỏi về kết quả vừa có; không kế thừa gì, nên câu hỏi mới không bị ghép nhầm với câu trước.
    standalone: câu nối tiếp bộ nhớ hội thoại đã viết lại đầy đủ ý; M0 dùng câu này thay cho luật ghép slot.
    turn_hint: nhãn loại lượt bộ nhớ hội thoại đã đọc trong cùng lần gọi LLM ({label, p}); T1 dùng khi JEV chưa chắc.
    time_change: keep | change — câu người dùng gõ giữ kỳ của lượt đích hay tự nêu kỳ (bộ nhớ hội thoại đọc); M0 dùng thay
    cho việc đoán lại từ chữ."""
    from lvda.agent.pipeline import _persist

    from lvda import llm_keys

    t_all = time.perf_counter()
    llm_keys.current_db.set(database_id)  # khóa LLM cắm cho database này (luồng con của LangGraph chép context)
    ensure_index(database_id)
    role = _role(database_id, user_id)
    perm_group = "engineer" if role == "engineer" else "viewer"
    ctx_run = _load_run(context_run_id, database_id)
    prev = ctx_run or _load_run(prev_run_id, database_id)
    # lượt mà câu này hỏi tiếp (kể cả khi chạy câu đã viết lại như câu mới): SQL của nó cho M10 giữ cùng cách tính
    basis_run = _load_run(basis_run_id, database_id) or ctx_run
    basis = ({"question": basis_run["question"], "sql": basis_run["final_sql"]}
             if basis_run and basis_run.get("final_sql") and basis_run.get("status") == "answered" else None)
    from lvda.rag import cues

    # tín hiệu JEV của các bước sau đọc câu này với đúng lượt được nối; câu người dùng gõ (shown) vẫn đọc được
    cues.begin(database_id, prev, question, keep=True)
    cues.prefetch(question)
    # mã chuỗi hội thoại (ghi vào interpretation): theo cuộc hội thoại; lượt lẻ theo chuỗi “Hỏi tiếp” như trước
    thread_id = thread_id or ((ctx_run or {}).get("interpretation") or {}).get("thread_id") or f"t_{uuid.uuid4().hex[:16]}"
    graph = get_graph()
    cfg = {"recursion_limit": 60}
    memory = None
    if ctx_run:
        from lvda.rag.memory import memory_of

        # bộ nhớ của ĐÚNG lượt được nhắc (lưu kèm lượt đó): câu nối với lượt 2 thì kế thừa chỉ số, kỳ, bộ lọc của lượt 2
        memory = memory_of(ctx_run)
    rid = request_id or uuid.uuid4().hex[:12]
    init: AskState = {
        "ctx": {"database_id": database_id, "user_id": user_id, "role": role, "perm_group": perm_group,
                "perm": {"hide_pii": perm_group != "engineer"}, "metric_id": metric_id, "no_cache": no_cache,
                "settings": get_settings(database_id), "request_id": rid, "prev": prev, "basis": basis,
                "standalone": standalone if ctx_run else None,
                # quan hệ với lượt được nối do bộ nhớ hội thoại đọc theo nghĩa (LLM/JEV): why, challenge, refine…
                "relation": relation if ctx_run else None,
                "shown": shown,  # câu người dùng gõ, khi câu đang chạy là bản bộ nhớ hội thoại đã viết lại
                "turn_hint": turn_hint, "time_change": time_change, "basis_relation": basis_relation,
                "basis_run": basis_run if basis_run and basis_run is not ctx_run else None},
        "question_raw": question, "turn_memory": memory or {}, "turn": {}, "reading": None, "time_ctx": {}, "clarify_time": None, "concept": None, "followup": {"mode": "none"},
        "flags": [], "lexicon_hits": [], "raw_hits": {"__reset__": True},
        "exemplar_cands": {"__reset__": True}, "attempts": {"__reset__": True}, "trace": {"__reset__": True},
        "outcome": {}, "repair": None, "fix_stop": None, "rounds": 0, "sql": "", "sql_source": "", "sql_notes": [], "col_labels": {}, "missing_retry": 0, "missing_tried": [], "extra_filters": [],
        "metric_match": {}, "values": {}, "result": None, "exec_info": {}, "verdict": {}, "schema_slice": {}, "join_plan": {},
        "exemplars": [], "metric_context": "", "candidates": {}, "retrieved": {}, "intent": {}, "cache": {},
    }
    final = graph.invoke(init, cfg)
    run = _to_run(final, thread_id, rid, t_all)
    run["conversation_id"] = conversation_id
    if isinstance(run.get("interpretation"), dict):
        run["interpretation"]["memory"] = json.loads(json.dumps(final.get("turn_memory") or {}, default=str))
        if reference:
            run["interpretation"]["reference"] = reference
        if shown:
            run["interpretation"]["understood_as"] = question
    if shown:
        run["question"] = shown  # lịch sử giữ câu người dùng gõ; câu đã chạy hiện thành “Hiểu là: …”
    if preface and isinstance(run.get("answer"), dict):
        if run.get("status") in ("answered", "definition"):
            run["answer"]["preface"] = preface  # người dùng chất vấn lượt trước: lời giải thích đứng trước câu trả lời lại
        else:
            # chạy lại không ra số (từ chối, hỏi lại, trả lời bằng chữ): ghép lời giải thích với một câu từ chối thì hai phần
            # nói ngược nhau (“xin lỗi, phân tích ngay” rồi “mình chỉ phân tích được khi…”). Lời giải thích đã trả lời thắc mắc:
            # chỉ giữ nó, không kèm kết quả chạy lại
            run.update(status="replied", final_verdict=None, result=None, final_sql=None,
                       answer={"text": preface, "headline": None})
    if persist:
        run = _persist(database_id, user_id, run)
        _enqueue_feedback(final, run)
    return run


def _to_run(st: dict[str, Any], thread_id: str, rid: str, t_all: float) -> dict[str, Any]:
    out = st.get("outcome") or {}
    mm = st.get("metric_match") or {}
    trace = st.get("trace") or []
    if out.get("cached_run"):
        c = out["cached_run"]
        run = {k: c.get(k) for k in ("question", "intent", "attempts", "result", "answer", "final_verdict", "final_sql", "status", "input_kind")}
        run["metric"] = c.get("metric")
        # “trả lời cho lượt N” của lần chạy được lưu cache thuộc cuộc hội thoại cũ: bỏ đi, lượt này tự ghi tham chiếu của nó
        run["interpretation"] = {**{k: v for k, v in (c.get("interpretation") or {}).items() if k != "reference"},
                                 "thread_id": thread_id, "cache": out["from_cache"]}
        run["question"] = st["question_raw"]
        run["answer"] = {**(run.get("answer") or {}), "cache": out["from_cache"]}
    else:
        metric = mm.get("metric") if mm.get("route") == "compile" or out.get("status") == "definition" else None
        slots = mm.get("slots") or {}
        attempts = st.get("attempts") or []
        verdict = attempts[-1]["verdict"] if attempts else None
        if out.get("cap") == "yellow" and verdict == "green":
            verdict = "yellow"
        chips = [x for x in [(metric or {}).get("name_vi") or ("Ad-hoc (RAG)" if st.get("sql_source") in ("llm", "fix") else None),
                             (slots.get("time") or st["time_ctx"].get("main") or {}).get("label"),
                             f"so với {st['time_ctx']['compare']['label']}" if st["time_ctx"].get("compare") else None,
                             f"theo {DIMENSIONS[slots['dimension']]['label'].lower()}" if slots.get("dimension") else None,
                             *[f"{v['column'].rsplit('.', 1)[-1]} = {v['value']}" for v in (st.get("values") or {}).get("value_links", [])]] if x]
        intent = (st.get("intent") or {}).get("intent")
        if out.get("status") == "replied":
            intent = (st.get("turn") or {}).get("label")  # explain | why | chat | other
        kind = {"metric": "metric", "adhoc": "adhoc", "definition": "definition", "out_of_scope": "out_of_scope"}.get(intent, intent)
        if kind == "metric" and mm.get("route") == "rag":
            kind = "adhoc"
        run = {"question": st["question_raw"], "input_kind": "question", "intent": kind, "metric": metric,
               "attempts": attempts, "result": st.get("result") if out.get("status") == "answered" else None,
               "answer": out.get("answer"), "status": out.get("status", "error"),
               "final_verdict": verdict if out.get("status") not in ("refused",) else None,
               "final_sql": st.get("sql") or None,
               "interpretation": {"kind": kind, "metric_id": (metric or {}).get("id"), "metric_name": (metric or {}).get("name_vi"),
                                  "metric_status": (metric or {}).get("status"), "time": slots.get("time") or st["time_ctx"].get("main"),
                                  "dimension": slots.get("dimension"),
                                  "dimension_label": DIMENSIONS[slots["dimension"]]["label"] if slots.get("dimension") else None,
                                  "top": slots.get("top"), "chips": chips, "alternatives": mm.get("alternatives", []),
                                  "thread_id": thread_id, "rewritten_question": st.get("rewritten_question"),
                                  "followup": st["followup"]["mode"], "flags": st.get("flags", []), "engine": "graph",
                                  "turn": {k: (st.get("turn") or {}).get(k) for k in ("label", "p", "adapter", "stage")},
                                  "route": mm.get("route"), "cache": None,
                                  "reading": {k: v for k, v in ((st.get("reading") or {}).get("fields") or {}).items()} or None,
                                  "filters": slots.get("filters") or [{"column": v["column"], "value": v["value"]}
                                                                      for v in (st.get("values") or {}).get("value_links", [])]}}
    if out.get("derived"):
        d = out["derived"]
        m = d.get("metric")
        run.update(intent="metric", metric=m, final_verdict=d.get("verdict"), final_sql=None)
        run["interpretation"].update(kind="metric", metric_id=(m or {}).get("id"), metric_name=(m or {}).get("name_vi"),
                                     metric_status=(m or {}).get("status"), time=d.get("time"), dimension=d.get("dimension"),
                                     derived_from=d.get("based_on"), chips=["Tính từ kết quả vừa có"],
                                     base_table=d.get("base_table"), base_time=d.get("base_time"),
                                     base_verdict=d.get("base_verdict"),
                                     compare_table=d.get("compare_table"),
                                     metric_ids=d.get("metric_ids") or None)
    if isinstance(run.get("interpretation"), dict):
        # trường có cấu trúc cho đánh giá (eval v2 đọc hành vi và ngữ cảnh truy xuất từ đây, không đọc chữ câu trả lời):
        # lượt kết thúc bằng hỏi lại người dùng, và schema slice M6 đưa cho bước viết SQL
        if out.get("clarify"):
            run["interpretation"]["clarify"] = True
        sl = st.get("schema_slice") or {}
        if sl.get("tables"):
            run["interpretation"]["retrieval"] = {
                "tables": [t["table"] for t in sl["tables"]],
                "columns": [f"{t['table']}.{c['name']}" for t in sl["tables"] for c in t.get("columns") or []],
                "backup": list(sl.get("backup_tables") or [])}
    if isinstance(run.get("answer"), dict) and run["answer"].get("verdict") and run.get("status") == "replied":
        # câu trả lời bằng chữ có phán quyết thật (kiểm “A = B / C” bằng SQL chuẩn, chạy thử SQL bỏ bộ lọc qua bộ kiểm)
        run["final_verdict"] = run["answer"].pop("verdict")
    def_ids = (run.get("answer") or {}).get("metric_ids")
    if def_ids and not run.get("metric") and run.get("interpretation") is not None:
        # lượt hỏi định nghĩa: nhớ chỉ số đang bàn để câu tiếp (“dùng cái nào cho báo cáo”) biết nói về chỉ số nào
        ms = {m["id"]: m for m in list_metrics(st["ctx"]["database_id"])}
        run["metric"] = ms.get(def_ids[0])
        run["interpretation"]["metric_ids"] = def_ids
    if isinstance(run.get("answer"), dict) and "charts" not in run["answer"]:
        # biểu đồ mặc định ngay (không LLM) để câu trả lời không phải chờ; còn mẫu khác hợp hơn thì giao diện gọi
        # /runs/{id}/charts để LLM chọn theo câu hỏi rồi thay vào
        hint = out.get("chart_hint")
        run["answer"] = {**run["answer"], "charts": chart.charts_for(run, hint, use_llm=False)}
        if chart.can_refine(run, hint):
            run["answer"]["charts_pending"] = True
            if chart.slim_hint(hint):
                run["answer"]["chart_hint"] = chart.slim_hint(hint)
        run["answer"].pop("chart_data", None)  # dữ liệu riêng cho biểu đồ (thác nước của câu “vì sao”) đã nằm trong spec
    llm_steps = [s for s in trace if s.get("kind") == "llm" or s.get("llm")]
    providers = [s.get("provider") for s in llm_steps if s.get("provider")]
    run.update(id="qa_" + uuid.uuid4().hex[:12], request_id=rid, error=None,
               usage={"llm": providers[-1] if providers else "none", "model": next((s.get("model") for s in reversed(llm_steps) if s.get("model")), "-"),
                      "tokens": sum(int(s.get("tokens") or 0) for s in trace), "cost_usd": round(sum(float(s.get("cost_usd") or 0) for s in trace), 6),
                      "retries": sum(int(s.get("retries") or 0) for s in trace),
                      "cache_hits": int(bool((run.get("interpretation") or {}).get("cache"))),
                      "llm_calls": len(llm_steps), "latency_ms": round((time.perf_counter() - t_all) * 1000), "steps": trace,
                      "engine": "langgraph"})
    if ablate.label():
        run["usage"]["ablate"] = ablate.label()  # lớp nào đang tắt (LVDA_ABLATE): bộ đánh giá ghi kèm kết quả
    run["_state"] = {"canonical": st.get("canonical"), "cache": st.get("cache"), "qvec": st.get("qvec"), "rewritten": st.get("rewritten_question"),
                     "slots": mm.get("slots"), "values": st.get("values"), "sql_source": st.get("sql_source"),
                     "negative": out.get("negative_cache")}
    return run


def _enqueue_feedback(st: dict[str, Any], run: dict[str, Any]) -> None:
    """M14: ghi outbox; luồng nền ghi cache và đề xuất tri thức."""
    s = run.pop("_state", {})
    cache = s.get("cache") or {}
    dbid = st["ctx"]["database_id"]
    try:
        if cache.get("key") and not cache.get("hit"):
            if s.get("negative"):
                feedback.enqueue(dbid, run["id"], "negative_cache", {"key": cache["key"], "answer": run["answer"]})
            elif run["status"] in ("answered", "definition") and run.get("final_verdict") in ("green", "yellow", None):
                snap = {k: v for k, v in run.items() if k not in ("usage",)}
                slots = (s.get("slots") or {}) | {"filters": (s.get("values") or {}).get("value_links", [])}
                feedback.enqueue(dbid, run["id"], "cache_store", {
                    "key": cache["key"], "question": s.get("canonical") or run["question"], "signature": m1_cache.signature(slots),
                    "perm_group": st["ctx"]["perm_group"], "versions": cache["versions"], "qvec": cache.get("cvec"), "run": snap})
        if s.get("sql_source") in ("llm", "fix") and run.get("final_verdict") in ("yellow", "red"):
            feedback.enqueue(dbid, run["id"], "suggestion", {
                "kind": "metric_skill_draft", "title": f"Nháp chỉ số cho: {s.get('rewritten') or run['question']}"[:200],
                "question": run["question"], "sql": run.get("final_sql"), "verdict": run.get("final_verdict")})
    except Exception:  # noqa: BLE001 - phản hồi không được làm hỏng câu trả lời
        log.exception("enqueue feedback")
    run.pop("_state", None)
    json.dumps(run, default=str)  # đảm bảo run tuần tự hóa được
