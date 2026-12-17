"""Hỏi dữ liệu, kiểm SQL, lịch sử, thống kê vận hành."""

import threading
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from lvda import conversations, db, hints, llm_keys
from lvda.agent.nlu import interpret, looks_like_sql
from lvda.agent.pipeline import answer_question, context_from_run
from lvda.catalog import is_catalog_only
from lvda.metrics import list_metrics
from lvda.runs import get_run, list_runs
from lvda.security import Member, audit, engineer, member, request_id
from lvda.starters import starters

router = APIRouter(prefix="/api/db/{db_id}", tags=["workspace"])


class AskBody(BaseModel):
    question: str = Field(..., min_length=1, max_length=20000)
    context_run_id: str | None = None  # "Hỏi tiếp": kế thừa chỉ số, kỳ, bộ lọc của câu này
    prev_run_id: str | None = None  # lời gọi cũ không có cuộc hội thoại: câu gần nhất, chỉ để hiểu câu hỏi về kết quả vừa có
    metric_id: str | None = None
    conversation_id: str | None = None  # cuộc hội thoại đang mở; không có thì mở cuộc mới
    target_run_id: str | None = None  # người dùng chọn lượt được nhắc tới; "none" = hỏi như câu mới


class InterpretBody(BaseModel):
    question: str = Field("", max_length=20000)
    context_run_id: str | None = None
    metric_id: str | None = None


class FeedbackBody(BaseModel):
    correct: bool
    note: str | None = Field(None, max_length=1000)


@router.post("/ask")
def ask(db_id: int, body: AskBody, request: Request, m: Member = Depends(member)):
    if not looks_like_sql(body.question) and not llm_keys.status(db_id)["ready"]:
        # không có LLM thật thì không trả lời câu hỏi (không còn đường mô phỏng); dán SQL để kiểm vẫn được
        raise HTTPException(409, "Chưa cắm API key LLM cho database này. Vào Chỉ số & cấu hình → Luật, mô hình & giới hạn để cắm khóa.")
    if body.conversation_id and conversations.owner(db_id, body.conversation_id) not in (m.user.id, -1):
        raise HTTPException(403, "Cuộc hội thoại này của người khác.")
    run = answer_question(db_id, m.user.id, body.question.strip(),
                          context_run_id=body.context_run_id, prev_run_id=body.prev_run_id, metric_id=body.metric_id,
                          request_id=request_id(request), conversation_id=body.conversation_id,
                          target_run_id=body.target_run_id)
    return get_run(db_id, run["id"], m.role)


@router.post("/ask/stream")
def ask_stream(db_id: int, body: AskBody, request: Request, m: Member = Depends(member)):
    """Như /ask nhưng trả NDJSON: {"type": "stage", stage, label} mỗi khi sang giai đoạn mới (hiểu câu hỏi, viết SQL, kiểm định,
    chạy truy vấn), rồi {"type": "run", run} hoặc {"type": "error", status, message}. Giao diện hiện đúng bước đang chạy thay
    vì một thanh tiến trình chạy theo đồng hồ (Day08: trạng thái “đang làm”)."""
    import contextvars
    import json
    import queue
    from collections.abc import Iterator

    from fastapi.responses import StreamingResponse

    if not looks_like_sql(body.question) and not llm_keys.status(db_id)["ready"]:
        raise HTTPException(409, "Chưa cắm API key LLM cho database này. Vào Chỉ số & cấu hình → Luật, mô hình & giới hạn để cắm khóa.")
    if body.conversation_id and conversations.owner(db_id, body.conversation_id) not in (m.user.id, -1):
        raise HTTPException(403, "Cuộc hội thoại này của người khác.")
    events: queue.Queue[dict[str, object] | None] = queue.Queue()
    rid = request_id(request)

    def work() -> None:
        try:
            run = answer_question(db_id, m.user.id, body.question.strip(), context_run_id=body.context_run_id,
                                  prev_run_id=body.prev_run_id, metric_id=body.metric_id, request_id=rid,
                                  conversation_id=body.conversation_id, target_run_id=body.target_run_id, on_progress=events.put)
            events.put({"type": "run", "run": get_run(db_id, run["id"], m.role)})
        except HTTPException as e:
            events.put({"type": "error", "status": e.status_code, "message": str(e.detail)})
        except Exception as e:  # noqa: BLE001 - lỗi bất ngờ vẫn báo về giao diện thay vì cắt ngang luồng
            events.put({"type": "error", "status": 500, "message": f"Có lỗi khi trả lời ({type(e).__name__})."})
        finally:
            events.put(None)

    threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True).start()

    def gen() -> Iterator[str]:
        while (ev := events.get()) is not None:
            yield json.dumps(ev, ensure_ascii=False, default=str) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class ConversationPatch(BaseModel):
    title: str | None = Field(None, max_length=200)
    pinned: bool | None = None
    drop_constraint: str | None = Field(None, max_length=200)  # bỏ một ràng buộc đang áp cho các câu sau


@router.get("/conversations")
def list_conversations(db_id: int, limit: int = 40, m: Member = Depends(member)):
    """Lịch sử theo cuộc hội thoại: tên (câu đầu hoặc tên đã đặt), số lượt, con số của lượt cuối."""
    return conversations.list_for(db_id, m.user.id, min(limit, 100))


@router.get("/conversations/{cid}")
def conversation_detail(db_id: int, cid: str, m: Member = Depends(member)):
    """Mọi lượt của một cuộc hội thoại, theo thứ tự hỏi."""
    if conversations.owner(db_id, cid) == -1:
        raise HTTPException(404, "Không tìm thấy cuộc hội thoại này.")
    runs = [r for r in (get_run(db_id, rid, m.role) for rid in conversations.run_ids(db_id, cid)) if r]
    return {"id": cid, "runs": runs}


def _own_conversation(db_id: int, cid: str, m: Member) -> None:
    uid = conversations.owner(db_id, cid)
    if uid == -1:
        raise HTTPException(404, "Không tìm thấy cuộc hội thoại này.")
    if uid != m.user.id:
        raise HTTPException(403, "Chỉ người hỏi mới đổi được cuộc hội thoại này.")


@router.patch("/conversations/{cid}")
def patch_conversation(db_id: int, cid: str, body: ConversationPatch, m: Member = Depends(member)):
    _own_conversation(db_id, cid, m)
    if "title" in body.model_fields_set:
        conversations.rename(cid, (body.title or "").strip() or None)
    if body.pinned is not None:
        conversations.pin(cid, body.pinned)
    if body.drop_constraint:
        left = conversations.update_constraints(cid, [], [body.drop_constraint], None)
        return {"ok": True, "constraints": [c["text"] for c in left]}
    return {"ok": True}


@router.delete("/conversations/{cid}")
def delete_conversation(db_id: int, cid: str, m: Member = Depends(member)):
    _own_conversation(db_id, cid, m)
    conversations.delete(cid)
    return {"ok": True}


@router.post("/interpret")
def interpret_question(db_id: int, body: InterpretBody, m: Member = Depends(member)):
    if not body.question.strip():
        return {"kind": "empty", "chips": []}
    if not body.metric_id and not looks_like_sql(body.question):
        from lvda.rag import turn

        # câu không phải hỏi số (hỏi về kết quả vừa có, nguyên nhân, trò chuyện): không xem trước chỉ số; chỉ dùng câu mẫu
        # trên máy, không gọi mạng ở mỗi lần gõ
        lab = turn.local(body.question, has_prev=True)["label"]
        if lab in ("explain", "why", "chat", "metric_def", "schema", "lineage"):
            return {"kind": lab, "chips": []}
    it = interpret(body.question, list_metrics(db_id), context_from_run(body.context_run_id, db_id), body.metric_id)
    if is_catalog_only(db_id) and it["kind"] == "out_of_scope":
        # luật phạm vi và từ điển của bản xem trước là của Olist: warehouse khác chưa khớp chỉ số thì agent tự viết SQL
        return {"kind": "adhoc", "chips": ["chưa có chỉ số chuẩn"]}
    return it


@router.get("/llm-status")
def llm_status(db_id: int, m: Member = Depends(member)):
    """LLM đang dùng cho database (không có khóa trong kết quả)."""
    return llm_keys.status(db_id)


@router.get("/starters")
def get_starters(db_id: int, m: Member = Depends(member)):
    """Câu hỏi và câu SQL gợi ý dựng từ schema, chỉ số của database này."""
    return starters(db_id)


@router.get("/runs")
def runs(db_id: int, mine: bool = True, limit: int = 30, m: Member = Depends(member)):
    return list_runs(db_id, m.user.id if mine else None, min(limit, 100))


@router.get("/runs/{run_id}")
def run_detail(db_id: int, run_id: str, m: Member = Depends(member)):
    run = get_run(db_id, run_id, m.role)
    if not run:
        raise HTTPException(404, "Không tìm thấy câu hỏi này.")
    return run


@router.post("/runs/{run_id}/charts")
def refine_charts(db_id: int, run_id: str, m: Member = Depends(member)):
    """Chọn biểu đồ theo câu hỏi (LLM đề xuất, code kiểm) cho một lượt vừa trả lời; lưu lại để lần mở sau không phải chọn lại."""
    from lvda.agent import chart

    # hai lời gọi cùng lúc cho một lượt (hai tab, giao diện gọi lặp): lời sau chờ lời trước rồi đọc kết quả đã lưu, không gọi
    # LLM lần nữa
    with _REFINE_GUARD:
        if len(_REFINE_LOCKS) > 512:
            _REFINE_LOCKS.clear()
        lock = _REFINE_LOCKS.setdefault(run_id, threading.Lock())
    with lock:
        row = db.fetch_one("""SELECT id, question, status, final_verdict, answer, result, interpretation FROM app.qa_runs
                              WHERE id = %s AND database_id = %s""", (run_id, db_id))
        if not row:
            raise HTTPException(404, "Không tìm thấy câu hỏi này.")
        answer = row["answer"] or {}
        if not answer.get("charts_pending"):
            return {"charts": answer.get("charts") or []}
        llm_keys.current_db.set(db_id)
        charts = chart.refine(row) or answer.get("charts") or []
        answer = {**answer, "charts": charts}
        answer.pop("charts_pending", None)
        answer.pop("chart_hint", None)
        db.execute("UPDATE app.qa_runs SET answer = %s WHERE id = %s RETURNING id", (db.jsonb(answer), run_id))
        return {"charts": charts}


_REFINE_LOCKS: dict[str, threading.Lock] = {}
_REFINE_GUARD = threading.Lock()


@router.post("/runs/{run_id}/feedback")
def feedback(db_id: int, run_id: str, body: FeedbackBody, m: Member = Depends(member)):
    row = db.execute(
        "UPDATE app.qa_runs SET feedback = %s WHERE id = %s AND database_id = %s RETURNING id",
        (db.jsonb({"correct": body.correct, "note": body.note, "by": m.user.name}), run_id, db_id))
    if not row:
        raise HTTPException(404, "Không tìm thấy câu hỏi này.")
    if body.correct is False:
        # câu trả lời sai: cụm thời gian mô hình dịch ở lượt này có thể là nguyên nhân → bỏ khỏi bộ đã học
        from lvda.rag.timeparse import forget

        rid = db.fetch_one("SELECT request_id FROM app.qa_runs WHERE id = %s", (run_id,))
        if rid and rid.get("request_id"):
            forget(rid["request_id"])
    return get_run(db_id, run_id, m.role)


class RunPatch(BaseModel):
    title: str | None = Field(None, max_length=200)
    pinned: bool | None = None


def _own_run(db_id: int, run_id: str, m: Member) -> None:
    row = db.fetch_one("SELECT user_id FROM app.qa_runs WHERE id = %s AND database_id = %s", (run_id, db_id))
    if not row:
        raise HTTPException(404, "Không tìm thấy câu hỏi này.")
    if row["user_id"] != m.user.id:
        raise HTTPException(403, "Chỉ người hỏi mới đổi được câu hỏi này trong lịch sử.")


@router.patch("/runs/{run_id}")
def patch_run(db_id: int, run_id: str, body: RunPatch, m: Member = Depends(member)):
    """Đổi tên hiển thị (để trống thì về câu hỏi gốc) hoặc ghim một câu trong lịch sử."""
    _own_run(db_id, run_id, m)
    if "title" in body.model_fields_set:
        title = (body.title or "").strip() or None
        db.execute("UPDATE app.qa_runs SET title = %s WHERE id = %s", (title, run_id))
    if body.pinned is not None:
        db.execute("UPDATE app.qa_runs SET pinned_at = CASE WHEN %s THEN now() ELSE NULL END WHERE id = %s", (body.pinned, run_id))
    return {"ok": True}


@router.delete("/runs/{run_id}")
def delete_run(db_id: int, run_id: str, m: Member = Depends(member)):
    _own_run(db_id, run_id, m)
    db.execute("DELETE FROM app.qa_runs WHERE id = %s", (run_id,))
    return {"ok": True}


class HintBody(BaseModel):
    status: Literal["proposed", "dismissed", "saved"]
    run_id: str | None = None


@router.get("/runs/{run_id}/metric-draft")
def metric_draft(db_id: int, run_id: str, m: Member = Depends(engineer)):
    """YAML nháp của chỉ số dựng từ SQL của câu trả lời, để engineer sửa rồi lưu."""
    run = get_run(db_id, run_id, m.role)
    if not run or not run.get("final_sql"):
        raise HTTPException(404, "Không tìm thấy câu SQL của câu hỏi này.")
    return {"yaml": hints.draft_yaml(db_id, run)}


@router.get("/metric-hints")
def metric_hints(db_id: int, m: Member = Depends(engineer)):
    return hints.pending(db_id)


@router.post("/metric-hints/{shape}")
def decide_hint(db_id: int, shape: str, body: HintBody, request: Request, m: Member = Depends(member)):
    if body.status == "saved" and not m.is_engineer:
        raise HTTPException(403, "Chỉ data engineer lưu được chỉ số.")
    hints.decide(db_id, shape, m.user.id, body.status, body.run_id)
    audit(db_id, m.user.id, f"metric_hint.{body.status}", shape, {"run_id": body.run_id}, request_id(request))
    return {"ok": True}


@router.get("/overview")
def overview(db_id: int, m: Member = Depends(member)):
    stale = db.fetch_one("SELECT count(*) AS n FROM app.metrics WHERE database_id = %s AND status = 'stale'", (db_id,))
    return {"stale_metrics": stale["n"]}


@router.get("/stats")
def stats(db_id: int, days: int = 30, m: Member = Depends(engineer)):
    """OBS-03: số câu theo nhãn, tỉ lệ tự sửa thành công, độ trễ, phản hồi, theo ngày."""
    where = "database_id = %s AND created_at > now() - make_interval(days => %s)"
    p = (db_id, days)
    totals = db.fetch_one(f"""
        SELECT count(*) AS runs,
               count(*) FILTER (WHERE input_kind = 'question') AS questions,
               count(*) FILTER (WHERE input_kind = 'sql') AS sql_checks,
               count(*) FILTER (WHERE status = 'refused') AS refused,
               count(*) FILTER (WHERE status = 'held') AS held,
               count(*) FILTER (WHERE (feedback->>'correct')::boolean) AS feedback_up,
               count(*) FILTER (WHERE (feedback->>'correct')::boolean = false) AS feedback_down,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY (usage->>'latency_ms')::numeric) AS p50_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY (usage->>'latency_ms')::numeric) AS p95_ms,
               coalesce(sum((usage->>'tokens')::int), 0) AS tokens,
               coalesce(sum((usage->>'cost_usd')::numeric), 0) AS cost_usd,
               count(*) FILTER (WHERE input_kind = 'question' AND status = 'answered') AS q_answered,
               count(*) FILTER (WHERE input_kind = 'question' AND status = 'answered' AND final_verdict = 'green') AS q_green,
               count(*) FILTER (WHERE input_kind = 'question' AND status = 'answered' AND final_verdict = 'yellow') AS q_yellow
        FROM app.qa_runs WHERE {where}""", p)
    verdicts = db.fetch_all(f"SELECT coalesce(final_verdict, 'none') AS verdict, count(*) AS n FROM app.qa_runs WHERE {where} GROUP BY 1", p)
    fix = db.fetch_one("""
        SELECT count(DISTINCT r.id) FILTER (WHERE a.attempt_no = 0 AND a.verdict = 'red') AS red_first,
               count(DISTINCT r.id) FILTER (WHERE a.attempt_no = 0 AND a.verdict = 'red' AND r.final_verdict IN ('green','yellow')) AS fixed
        FROM app.qa_runs r JOIN app.qa_attempts a ON a.run_id = r.id
        WHERE r.database_id = %s AND r.created_at > now() - make_interval(days => %s) AND r.input_kind = 'question'""", p)
    per_day = db.fetch_all(f"""
        SELECT to_char(date_trunc('day', created_at), 'YYYY-MM-DD') AS day, count(*) AS runs,
               count(*) FILTER (WHERE final_verdict = 'green') AS green,
               count(*) FILTER (WHERE final_verdict = 'yellow') AS yellow,
               count(*) FILTER (WHERE final_verdict = 'red') AS red,
               count(*) FILTER (WHERE status = 'held') AS held,
               count(*) FILTER (WHERE (feedback->>'correct')::boolean = false) AS down,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY (usage->>'latency_ms')::numeric) AS p50_ms
        FROM app.qa_runs WHERE {where} GROUP BY 1 ORDER BY 1""", p)
    # tự sửa theo ngày: câu Đỏ ở lần viết đầu và bao nhiêu câu trong đó về được Xanh/Vàng
    fix_by_day = {r["day"]: r for r in db.fetch_all("""
        SELECT to_char(date_trunc('day', r.created_at), 'YYYY-MM-DD') AS day,
               count(*) FILTER (WHERE a.verdict = 'red') AS red_first,
               count(*) FILTER (WHERE a.verdict = 'red' AND r.final_verdict IN ('green','yellow')) AS fixed
        FROM app.qa_runs r JOIN app.qa_attempts a ON a.run_id = r.id AND a.attempt_no = 0
        WHERE r.database_id = %s AND r.created_at > now() - make_interval(days => %s) AND r.input_kind = 'question'
        GROUP BY 1""", p)}
    for d in per_day:
        f = fix_by_day.get(d["day"])
        d["red_first"], d["fixed"] = (f["red_first"], f["fixed"]) if f else (0, 0)
    # Chỉ số nào được hỏi nhiều, và bao nhiêu câu trong đó thật sự Xanh hay bị báo sai
    by_metric = db.fetch_all("""
        SELECT r.metric_id AS id, max(m.name_vi) AS name_vi, count(*) AS questions,
               count(*) FILTER (WHERE r.status = 'answered' AND r.final_verdict = 'green') AS green,
               count(*) FILTER (WHERE r.status = 'answered' AND r.final_verdict = 'yellow') AS yellow,
               count(*) FILTER (WHERE r.status <> 'held' AND r.final_verdict IN ('red', 'blocked')) AS red,
               count(*) FILTER (WHERE r.status = 'held') AS held,
               count(*) FILTER (WHERE (r.feedback->>'correct')::boolean = false) AS flagged
        FROM app.qa_runs r LEFT JOIN app.metrics m ON m.database_id = r.database_id AND m.id = r.metric_id
        WHERE r.database_id = %s AND r.created_at > now() - make_interval(days => %s)
          AND r.input_kind = 'question' AND r.metric_id IS NOT NULL
        GROUP BY r.metric_id ORDER BY questions DESC LIMIT 8""", p)
    # Lỗi agent mắc ở lần viết SQL đầu tiên (trước khi tự sửa)
    top_rules = db.fetch_all("""
        SELECT f->>'rule' AS rule, max(f->>'title') AS title, count(DISTINCT r.id) AS runs
        FROM app.qa_runs r
        JOIN app.qa_attempts a ON a.run_id = r.id AND a.attempt_no = 0
        CROSS JOIN LATERAL jsonb_array_elements(coalesce(a.verification->'findings', '[]'::jsonb)) AS f
        WHERE r.database_id = %s AND r.created_at > now() - make_interval(days => %s)
          AND r.input_kind = 'question' AND f->>'severity' <> 'info'
        GROUP BY 1 ORDER BY runs DESC LIMIT 8""", p)
    return {"days": days, "totals": totals, "verdicts": verdicts, "fix": fix, "per_day": per_day,
            "by_metric": by_metric, "top_rules": top_rules}
