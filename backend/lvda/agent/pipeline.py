"""Điểm vào của một lượt hỏi: kiểm câu SQL người dùng dán vào, hoặc chuyển câu hỏi sang pipeline RAG (LangGraph).

Câu hỏi luôn đi qua LLM thật cấu hình ở ModelGateway; không còn luồng LLM mô phỏng.
Mỗi bước được ghi vào trace (OBS-01) và log JSON có request_id (OBS-02).
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid

import psycopg

from lvda import db
from lvda.agent.nlu import looks_like_sql
from lvda.catalog import catalog_for
from lvda.metrics import list_metrics
from lvda.settings import get_settings
from lvda.verifier import detect_metric, guard, verify
from lvda.verifier.fingerprint import analyze

log = logging.getLogger("lvda.pipeline")


class Trace:
    def __init__(self, request_id: str | None):
        self.request_id = request_id or uuid.uuid4().hex[:12]
        self.steps: list[dict] = []
        self.t0 = time.perf_counter()

    def add(self, step: str, started: float, **detail) -> dict:
        entry = {"step": step, "ms": round((time.perf_counter() - started) * 1000, 1), **detail}
        self.steps.append(entry)
        log.info(json.dumps({"request_id": self.request_id, **entry}, ensure_ascii=False, default=str)[:2000])
        return entry

    @property
    def total_ms(self) -> int:
        return round((time.perf_counter() - self.t0) * 1000)


def _execute(sql: str) -> tuple[dict | None, str | None]:
    try:
        return db.run_readonly(sql), None
    except psycopg.errors.QueryCanceled:
        return None, "Truy vấn chạy quá 10 giây nên đã bị hủy."
    except psycopg.Error as e:
        return None, f"Lỗi khi chạy SQL: {str(e).splitlines()[0]}"


def context_from_run(run_id: str | None, database_id: int) -> dict | None:
    if not run_id:
        return None
    row = db.fetch_one("SELECT interpretation FROM app.qa_runs WHERE id = %s AND database_id = %s", (run_id, database_id))
    return row["interpretation"] if row and row["interpretation"] else None


def reconcile(result: dict, reference: dict) -> dict:
    """VER-06: so kết quả với SQL chuẩn cùng bộ lọc. Khóa = các cột trừ cột cuối; giá trị = cột cuối."""
    def as_map(res):
        return {tuple(r[:-1]): r[-1] for r in res["rows"]}

    a, b = as_map(result), as_map(reference)
    worst, missing = 0.0, sorted(set(b) ^ set(a), key=str)[:5]
    for k, ref in b.items():
        got = a.get(k)
        if isinstance(ref, (int, float)) and isinstance(got, (int, float)):
            diff = abs(got - ref) / max(abs(ref), 1e-9)
            worst = max(worst, diff)
    status = "match" if worst <= 0.005 and not missing else "mismatch"
    return {"status": status, "max_diff_pct": round(worst * 100, 2), "missing_keys": [list(k) for k in missing],
            "rows_compared": len(b)}


def _reference(database_id: int, cid: str | None, question: str, context_run_id: str | None,
               target_run_id: str | None) -> dict:
    """Câu mới nói về lượt nào: nút “Hỏi tiếp” hoặc lượt người dùng chọn (target_run_id) thì theo đúng lượt đó; “none” là câu
    mới; còn lại bộ nhớ hội thoại tự xác định (lvda.rag.memory)."""
    from lvda.rag import memory

    picked = context_run_id or (target_run_id if target_run_id and target_run_id != "none" else None)
    if picked:
        row = db.fetch_one("SELECT turn_no, question FROM app.qa_runs WHERE id = %s AND database_id = %s", (picked, database_id))
        if row:
            return {"relation": "refine", "run_id": picked, "turn": row.get("turn_no"), "confidence": 1.0, "source": "user",
                    "question": row["question"]}
    if target_run_id == "none":
        return {"relation": "new", "run_id": None, "source": "user", "confidence": 1.0}
    return memory.resolve(database_id, cid, question)


def _clarify_run(cid: str | None, question: str, ref: dict, request_id: str | None) -> dict:
    from lvda.rag import memory

    return {"id": "qa_" + uuid.uuid4().hex[:12], "question": question, "input_kind": "question", "intent": "clarify",
            "metric": None, "attempts": [], "result": None, "answer": memory.ask_back(question, ref), "status": "refused",
            "final_verdict": None, "final_sql": None, "conversation_id": cid,
            "interpretation": {"kind": "clarify_reference", "chips": [], "reference_candidates": ref.get("choices")},
            "request_id": request_id or uuid.uuid4().hex[:12], "error": None,
            "usage": {"llm": "none", "model": "-", "tokens": 0, "cost_usd": 0, "retries": 0, "cache_hits": 0, "latency_ms": 0,
                      "steps": []}}


def _text_run(cid: str | None, question: str, text: str, reference: dict | None, request_id: str | None) -> dict:
    """Câu trả lời bằng chữ dựng ngoài pipeline (giải thích khi người dùng chất vấn các lượt trước)."""
    return {"id": "qa_" + uuid.uuid4().hex[:12], "question": question, "input_kind": "question", "intent": "meta",
            "metric": None, "attempts": [], "result": None, "answer": {"text": text, "headline": None}, "status": "replied",
            "final_verdict": None, "final_sql": None, "conversation_id": cid,
            "interpretation": {"kind": "other", "chips": [], **({"reference": reference} if reference else {})},
            "request_id": request_id or uuid.uuid4().hex[:12], "error": None,
            "usage": {"llm": "-", "model": "-", "tokens": 0, "cost_usd": 0, "retries": 0, "cache_hits": 0, "latency_ms": 0,
                      "steps": []}}


def answer_question(database_id: int, user_id: int | None, question: str, *, context_run_id: str | None = None,
                    prev_run_id: str | None = None, metric_id: str | None = None, persist: bool = True,
                    request_id: str | None = None, conversation_id: str | None = None,
                    target_run_id: str | None = None) -> dict:
    """conversation_id: cuộc hội thoại của lượt này (không có thì mở cuộc mới). Câu mới nối với lượt nào do bộ nhớ hội thoại
    quyết định; target_run_id (người dùng chọn lượt, “none” = câu mới) và context_run_id (nút “Hỏi tiếp”) ghi đè."""
    from lvda import conversations, llm_keys

    # khóa LLM của database phải cắm trước mọi lời gọi LLM của lượt này, kể cả bộ nhớ hội thoại (resolve, meta_answer) chạy
    # trước graph.ask; thiếu dòng này thì bộ nhớ luôn rơi vào nhánh chấm điểm không viết lại câu
    llm_keys.current_db.set(database_id)
    cid = conversation_id if conversations.exists(database_id, conversation_id) else None
    if cid is None and persist:
        cid = conversations.create(database_id, user_id)
    if not looks_like_sql(question):
        # “kiểm giúp câu này: SELECT …”: tách phần SQL ra kiểm như khi dán SQL trần
        m = re.search(r"(?is)\b(?:select|with)\b.*\bfrom\b.*", question)
        if m and looks_like_sql(m.group(0)):
            question = m.group(0).strip()
    if not looks_like_sql(question):
        from lvda.rag import cues, memory, multi, resultops
        from lvda.rag.graph import ask

        cues.begin(database_id, cues.last_turn(database_id, cid), question)  # bộ nhớ hội thoại đọc tín hiệu JEV với lượt gần nhất
        cues.prefetch(question)  # gọi JEV ở luồng nền, song song với bộ nhớ hội thoại và phần chuẩn bị của graph
        ref = _reference(database_id, cid, question, context_run_id, target_run_id)
        if ref.get("choices"):
            # không chắc câu này nói về lượt nào: hỏi lại bằng nút chọn lượt, không đoán
            run = _clarify_run(cid, question, ref, request_id)
            return _persist(database_id, user_id, run) if persist else run
        ctx = ref.get("run_id") if ref.get("relation") not in ("new", "chat") else None
        note = memory.reference_note(ref)
        # có cuộc hội thoại thì lượt trước do bộ nhớ chọn (ctx); prev_run_id chỉ còn cho lời gọi cũ không có hội thoại
        prev = None if cid else prev_run_id
        ask_q, shown, preface, basis = question, None, None, None
        # câu nối tiếp chạy với ngữ cảnh lượt đích (ctx): M0 dùng câu bộ nhớ đã viết lại, không ghép slot lần nữa
        standalone = ref.get("standalone") or None
        if ref.get("relation") == "meta" and cid:
            # chất vấn câu trả lời trước (“sao lúc trước bạn bảo không có dữ liệu”): đối chiếu các lượt, nói lượt nào sai,
            # rồi chạy lại câu hỏi của lượt sai cho đúng
            m = memory.meta_answer(database_id, cid, question, ref)
            if m and not m["rerun_question"]:
                run = _text_run(cid, question, m["explanation"], note, request_id)
                return _persist(database_id, user_id, run) if persist else run
            if m:
                ask_q, shown, preface, ctx = m["rerun_question"], question, m["explanation"], None
            standalone = None
        elif ref.get("standalone") and (not ref.get("target_metric") or ref.get("relation") in ("new", "compare", "correct")) \
                and not resultops.compares_rankings(question):
            # “danh mục nào chênh thứ hạng giữa hai cách xếp” cũng là câu “so sánh”, nhưng phải tính trên hai bảng xếp hạng đã trả:
            # chạy câu đã viết lại như câu mới thì mất bảng trước, ra lại một bảng xếp hạng
            # lượt đích không có chỉ số chuẩn để kế thừa theo luật (câu ad-hoc, câu bị từ chối, câu trả lời bằng chữ), câu
            # so sánh/sửa ý, hoặc câu mới hẳn đã viết ràng buộc đang áp vào: chạy câu đã viết lại như một câu tự đủ nghĩa
            ask_q, shown, ctx, basis = ref["standalone"], question, None, ref.get("run_id")
            standalone = None
        parts = None if metric_id else multi.split(database_id, ask_q)
        if parts:
            # “gmv và số đơn SP năm 2018”: mỗi chỉ số một câu, mỗi câu vẫn qua đường chỉ số chuẩn và bộ kiểm
            run = multi.answer(database_id, user_id, ask_q, parts, request_id=request_id, persist=persist,
                               context_run_id=ctx, conversation_id=cid, reference=note, shown=shown, preface=preface)
        else:
            # lịch sử giữ câu người dùng gõ (shown); câu đã chạy hiện thành “Hiểu là: …”
            run = ask(database_id, user_id, ask_q, context_run_id=ctx, prev_run_id=prev, metric_id=metric_id,
                      request_id=request_id, persist=persist, conversation_id=cid, reference=note, thread_id=cid,
                      shown=shown, preface=preface, basis_run_id=basis, standalone=standalone if ctx else None)
        if persist and cid:
            memory.maybe_compact(database_id, cid)
        return run

    # ---- Chế độ kiểm SQL: không gọi LLM, chỉ bộ kiểm định chạy trên câu SQL người dùng dán vào ----
    trace = Trace(request_id)
    cat = catalog_for(database_id)
    metrics = list_metrics(database_id)
    settings = get_settings(database_id)
    run: dict = {"id": "qa_" + uuid.uuid4().hex[:12], "question": question, "attempts": [], "result": None,
                 "answer": None, "error": None, "request_id": trace.request_id, "input_kind": "sql"}
    t = time.perf_counter()
    an_metric = next((m for m in metrics if m["id"] == metric_id), None) if metric_id else None
    detected = False
    if an_metric is None:
        g = guard.check(question, cat.allowed_schemas)
        if g.tree is not None:
            an_metric = detect_metric(analyze(g.tree, cat), [m for m in metrics if m["status"] == "certified"], cat)
            detected = an_metric is not None
    trace.add("detect_metric", t, metric=an_metric["id"] if an_metric else None, detected=detected)
    t = time.perf_counter()
    v = verify(question, cat, an_metric, settings)
    trace.add("verify", t, kind="tool", verdict=v["verdict"], rules=[f["rule"] for f in v["findings"]])
    run.update(intent="sql", metric=an_metric,
               interpretation={"kind": "sql", "metric_id": an_metric["id"] if an_metric else None, "detected": detected})
    run["attempts"].append({"no": 0, "sql": question, "source": "user", "verdict": v["verdict"], "verification": v,
                            "notes": [], "latency_ms": v["elapsed_ms"]})
    run["final_verdict"], run["final_sql"] = v["verdict"], question
    if v["verdict"] == "blocked":
        run["status"] = "blocked"
    elif v["executable"]:
        t = time.perf_counter()
        run["result"], run["error"] = _execute(question)
        trace.add("execute", t, kind="tool", rows=len(run["result"]["rows"]) if run["result"] else 0, error=run["error"])
        run["status"] = "checked" if not run["error"] else "error"
    else:
        run["status"] = "checked"
    run["usage"] = {"llm": "none", "model": "-", "tokens": 0, "cost_usd": 0, "retries": 0, "cache_hits": 0,
                    "latency_ms": trace.total_ms, "steps": trace.steps}
    run["conversation_id"] = cid
    return _persist(database_id, user_id, run) if persist else run


def _persist(database_id: int, user_id: int | None, run: dict) -> dict:
    metric = run.get("metric")
    review = "none"  # không còn hàng đợi duyệt: độ tin cậy thể hiện bằng cờ Xanh/Vàng/Đỏ trên câu trả lời
    from lvda.hints import shape_of

    run["shape"] = shape_of(run)
    run["review_status"] = review
    cid = run.get("conversation_id")
    if cid:
        from lvda import conversations

        conversations.ensure_schema()
        run["turn_no"] = conversations.next_turn(cid)
    with db.app_conn() as conn:
        conn.execute(
            """INSERT INTO app.qa_runs (id, database_id, user_id, input_kind, question, intent, metric_id, metric_version,
               interpretation, final_verdict, final_sql, answer, result, usage, status, review_status, request_id, shape,
               conversation_id, turn_no)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (run["id"], database_id, user_id, run["input_kind"], run["question"], run.get("intent"),
             metric["id"] if metric else None, metric.get("version") if metric else None,
             db.jsonb(run.get("interpretation")), run.get("final_verdict"), run.get("final_sql"),
             db.jsonb(run.get("answer")), db.jsonb(run.get("result")), db.jsonb(run.get("usage")),
             run["status"], review, run["request_id"], run["shape"], cid, run.get("turn_no")))
        if cid:
            conn.execute("UPDATE app.conversations SET updated_at = now() WHERE id = %s", (cid,))
        for a in run["attempts"]:
            conn.execute(
                "INSERT INTO app.qa_attempts (run_id, attempt_no, sql, source, verdict, verification, notes, latency_ms) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (run["id"], a["no"], a["sql"], a["source"], a["verdict"], db.jsonb(a["verification"]),
                 db.jsonb({"notes": a.get("notes", []), "fix_notes": a.get("fix_notes", [])}), a["latency_ms"]))
        conn.commit()
    return run
