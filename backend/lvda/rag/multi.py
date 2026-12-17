"""Câu hỏi nhiều chỉ số trong một câu (“gmv và số đơn SP năm 2018 là bao nhiêu”): tách thành từng câu một chỉ số, chạy
từng câu qua pipeline như bình thường (mỗi câu vẫn qua bộ kiểm và đường chỉ số chuẩn), rồi gộp câu trả lời.

Không tách khi câu so sánh hai chỉ số (“gmv khác payment_total ở đâu”, “tỉ lệ giữa A và B”): những câu đó là câu định nghĩa
hoặc cần một phép tính riêng.
"""

from __future__ import annotations

import re
import time
import unicodedata
import uuid
from typing import Any

from lvda.rag.turn import _ascii

JOIN = re.compile(r"\s*(?:,|\bvà\b|\bva\b|\bvới\b|\bvoi\b|\bcùng\b|&)\s*", re.I)
NOT_SPLIT = re.compile(r"\b(khac|so voi|so sanh|chenh|ti le giua|ty le giua|chia|hay|hoac|nao lon hon|nao cao hon|tuong quan)\b")
RANK = {"red": 3, "blocked": 3, "yellow": 2, "green": 1}


def split(database_id: int, question: str) -> list[str] | None:
    from lvda.metrics import list_metrics
    from lvda.rag import m0

    a = m0.analyze(database_id, question, None)
    certified = {m["id"] for m in list_metrics(database_id) if m["status"] == "certified"}
    hits = [h for h in a["lexicon_hits"] if h["type"] == "metric" and h["id"] in certified]
    ids = list(dict.fromkeys(h["id"] for h in hits))
    if len(ids) < 2:
        return None
    from lvda.rag import cues

    parts = cues.flag(question, "parts")  # nhiều câu hỏi riêng hay một câu so sánh hai chỉ số: JEV; không chắc thì luật từ khóa
    if not (parts if parts is not None else not NOT_SPLIT.search(_ascii(question))):
        return None
    # cắt trên câu người dùng gõ (giữ chữ hoa: “SP” là mã bang, viết thường thì bị hiểu là “sản phẩm”)
    q0 = unicodedata.normalize("NFC", question)
    low = q0.lower()
    spans, cur = [], 0
    for h in sorted(hits, key=lambda h: h["start"]):
        k = low.find(h["span"].lower(), cur)
        if k < 0:
            return None
        spans.append((k, k + len(h["span"])))
        cur = k + len(h["span"])
    spans = sorted(set(spans))
    # các chỉ số phải đứng liền nhau, chỉ cách bằng “và”, dấu phẩy…: “gmv và số đơn SP năm 2018”
    for (_, e1), (s2, _) in zip(spans, spans[1:], strict=False):
        if q0[e1:s2].strip() and not JOIN.fullmatch(q0[e1:s2]):
            return None
    start, end = spans[0][0], spans[-1][1]
    rest = (q0[:start] + " " + q0[end:]).strip()
    out = [re.sub(r"\s+", " ", f"{q0[s:e]} {rest}").strip() for s, e in spans]
    return list(dict.fromkeys(out))[:4]


def answer(database_id: int, user_id: int | None, question: str, parts: list[str], request_id: str | None = None,
           persist: bool = True, context_run_id: str | None = None, conversation_id: str | None = None,
           reference: dict[str, Any] | None = None, shown: str | None = None, preface: str | None = None) -> dict[str, Any]:
    from lvda.agent.pipeline import _persist
    from lvda.rag import graph

    t0 = time.perf_counter()
    # câu đã nêu kỳ thì độc lập; câu thiếu kỳ (“còn gmv và số đơn thì sao”) mới nối ngữ cảnh lượt trước
    from lvda.rag import m0

    has_time = bool((m0.analyze(database_id, question, None).get("time_ctx") or {}).get("main"))
    ctx = None if has_time else context_run_id
    import contextvars
    from concurrent.futures import ThreadPoolExecutor

    # các phần độc lập nhau: chạy song song (mỗi luồng chép context để giữ khóa LLM của database và trace của lượt). Graph
    # không còn checkpointer nên các phần nối cùng một lượt trước không ghi đè trạng thái của nhau
    with ThreadPoolExecutor(max_workers=len(parts)) as ex:
        futs = [ex.submit(contextvars.copy_context().run, graph.ask, database_id, user_id, p, persist=False,
                          request_id=request_id, context_run_id=ctx) for p in parts]
        runs = [f.result() for f in futs]
    lines, verdicts, attempts, assumptions = [], [], [], []
    for r in runs:
        a = r.get("answer") or {}
        if a.get("text"):
            lines.append(a["text"])
        if r.get("status") == "answered" and r.get("final_verdict"):
            verdicts.append(r["final_verdict"])
        for x in a.get("assumptions") or []:
            if x not in assumptions and not x.startswith("Hiểu câu hỏi nối tiếp"):
                assumptions.append(x)
        attempts += r.get("attempts") or []
    for i, at in enumerate(attempts):
        at["no"] = i
    answered = [r for r in runs if r.get("status") == "answered"]
    worst = max(verdicts, key=lambda v: RANK.get(v, 0)) if verdicts and len(verdicts) == len(runs) else \
        ("yellow" if verdicts else None)  # thiếu một phần thì không Xanh như một câu trả lời đầy đủ
    metrics = [r.get("metric") for r in runs if r.get("metric")]
    first = runs[0]
    run = {
        "id": "qa_" + uuid.uuid4().hex[:12], "question": question, "input_kind": "question", "intent": "metric",
        "metric": metrics[0] if metrics else None, "attempts": attempts, "result": None,
        "answer": {"text": f"Câu hỏi có {len(parts)} chỉ số, mình trả lời từng chỉ số:", "headline": None, "points": lines,
                   # mỗi chỉ số một biểu đồ riêng (khác đơn vị thì không chung trục)
                   "charts": [c for r in runs for c in ((r.get("answer") or {}).get("charts") or [])][:4],
                   "assumptions": [f"Tách thành {len(parts)} câu: " + "; ".join(f"“{p}”" for p in parts), *assumptions]},
        "status": "answered" if answered else first.get("status", "error"), "final_verdict": worst,
        "final_sql": ";\n\n".join(r["final_sql"] for r in runs if r.get("final_sql")) or None,
        "interpretation": {**(first.get("interpretation") or {}), "kind": "metric",
                           "metric_ids": [m["id"] for m in metrics][:2], "split": parts,
                           # kết quả từng phần: để đối chiếu từng con số với dòng kết quả đã chạy
                           "part_results": [{"question": p, "result": r.get("result")} for p, r in zip(parts, runs, strict=False)],
                           "chips": [m.get("name_vi") for m in metrics],
                           **({"reference": reference} if reference else {}),
                           "thread_id": conversation_id or (first.get("interpretation") or {}).get("thread_id")},
        "conversation_id": conversation_id,
        "request_id": request_id or uuid.uuid4().hex[:12], "error": None,
        "usage": {"llm": "none", "model": "-", "tokens": sum(int((r.get("usage") or {}).get("tokens") or 0) for r in runs),
                  "cost_usd": round(sum(float((r.get("usage") or {}).get("cost_usd") or 0) for r in runs), 6), "retries": 0,
                  "cache_hits": 0, "llm_calls": sum(int((r.get("usage") or {}).get("llm_calls") or 0) for r in runs),
                  "latency_ms": round((time.perf_counter() - t0) * 1000),
                  "steps": [s for r in runs for s in ((r.get("usage") or {}).get("steps") or [])], "engine": "langgraph"},
    }
    for r in runs:
        r.pop("_state", None)
    if shown:
        run["question"] = shown
        run["interpretation"]["understood_as"] = question
    if preface:
        run["answer"]["preface"] = preface
    return _persist(database_id, user_id, run) if persist else run
