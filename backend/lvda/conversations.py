"""Cuộc hội thoại: một chuỗi lượt hỏi trong cùng một phiên. Lịch sử liệt kê theo cuộc hội thoại, mở lại thì hiện đủ mọi lượt;
bộ nhớ hội thoại (lvda.rag.memory) đọc các lượt của cuộc hội thoại để biết câu mới đang nói về lượt nào.

Câu hỏi cũ (trước khi có bảng này) được gom theo thread_id của chuỗi “Hỏi tiếp”, mỗi chuỗi thành một cuộc hội thoại."""

from __future__ import annotations

import threading
import uuid
from typing import Any

from lvda import db

DDL = """
CREATE TABLE IF NOT EXISTS app.conversations (
  id text PRIMARY KEY, database_id int NOT NULL REFERENCES app.databases(id) ON DELETE CASCADE,
  user_id int REFERENCES app.users(id) ON DELETE SET NULL, title text, pinned_at timestamptz,
  summary jsonb, created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS conversations_owner ON app.conversations (database_id, user_id, updated_at DESC);
ALTER TABLE app.qa_runs ADD COLUMN IF NOT EXISTS conversation_id text;
ALTER TABLE app.qa_runs ADD COLUMN IF NOT EXISTS turn_no int;
CREATE INDEX IF NOT EXISTS qa_runs_conversation ON app.qa_runs (conversation_id, created_at);
ALTER TABLE app.conversations ADD COLUMN IF NOT EXISTS state jsonb;
"""

# câu cũ: mỗi chuỗi “Hỏi tiếp” (cùng thread_id) thành một cuộc hội thoại, câu lẻ thành cuộc hội thoại một lượt
BACKFILL = """
WITH g AS (
  SELECT id, database_id, user_id, created_at,
         'c_' || coalesce(interpretation->>'thread_id', id) AS cid,
         row_number() OVER (PARTITION BY coalesce(interpretation->>'thread_id', id) ORDER BY created_at) AS no
  FROM app.qa_runs WHERE conversation_id IS NULL)
UPDATE app.qa_runs r SET conversation_id = g.cid, turn_no = g.no FROM g WHERE r.id = g.id;
INSERT INTO app.conversations (id, database_id, user_id, created_at, updated_at)
SELECT conversation_id, min(database_id), min(user_id), min(created_at), max(created_at)
FROM app.qa_runs WHERE conversation_id IS NOT NULL GROUP BY conversation_id
ON CONFLICT (id) DO NOTHING;
"""

_ready = False
_lock = threading.Lock()


def ensure_schema() -> None:
    global _ready
    if _ready:
        return
    with _lock:
        if _ready:
            return
        with db.app_conn() as conn:
            conn.execute(DDL)
            conn.execute(BACKFILL)
            conn.commit()
        _ready = True


def create(database_id: int, user_id: int | None) -> str:
    ensure_schema()
    cid = "c_" + uuid.uuid4().hex[:16]
    db.execute("INSERT INTO app.conversations (id, database_id, user_id) VALUES (%s, %s, %s) RETURNING id",
               (cid, database_id, user_id))
    return cid


def exists(database_id: int, cid: str | None) -> bool:
    if not cid:
        return False
    ensure_schema()
    return bool(db.fetch_one("SELECT 1 AS ok FROM app.conversations WHERE id = %s AND database_id = %s", (cid, database_id)))


def next_turn(cid: str) -> int:
    r = db.fetch_one("SELECT coalesce(max(turn_no), 0) + 1 AS n FROM app.qa_runs WHERE conversation_id = %s", (cid,))
    return int(r["n"]) if r else 1


def touch(cid: str) -> None:
    db.execute("UPDATE app.conversations SET updated_at = now() WHERE id = %s RETURNING id", (cid,))


def list_for(database_id: int, user_id: int | None, limit: int = 40) -> list[dict[str, Any]]:
    """Cuộc hội thoại gần nhất: tên (đặt tay, không thì câu đầu), số lượt, con số và phán quyết của lượt cuối."""
    ensure_schema()
    where, params = "c.database_id = %s", [database_id]
    if user_id:
        where += " AND c.user_id = %s"
        params.append(user_id)
    params.append(limit)
    return db.fetch_all(f"""
        SELECT c.id, c.title, c.pinned_at IS NOT NULL AS pinned, c.created_at, c.updated_at,
               f.question, f.input_kind, l.final_verdict, l.status, l.answer->>'headline' AS headline, n.turns
        FROM app.conversations c
        JOIN LATERAL (SELECT count(*) AS turns FROM app.qa_runs WHERE conversation_id = c.id) n ON n.turns > 0
        JOIN LATERAL (SELECT question, input_kind FROM app.qa_runs WHERE conversation_id = c.id ORDER BY created_at LIMIT 1) f ON true
        JOIN LATERAL (SELECT final_verdict, status, answer FROM app.qa_runs WHERE conversation_id = c.id
                      ORDER BY created_at DESC LIMIT 1) l ON true
        WHERE {where} ORDER BY c.pinned_at DESC NULLS LAST, c.updated_at DESC LIMIT %s""", params)


def run_ids(database_id: int, cid: str) -> list[str]:
    ensure_schema()
    rows = db.fetch_all("SELECT id FROM app.qa_runs WHERE conversation_id = %s AND database_id = %s ORDER BY created_at",
                        (cid, database_id))
    return [r["id"] for r in rows]


def owner(database_id: int, cid: str) -> int | None:
    r = db.fetch_one("SELECT user_id FROM app.conversations WHERE id = %s AND database_id = %s", (cid, database_id))
    return r["user_id"] if r else -1


def rename(cid: str, title: str | None) -> None:
    db.execute("UPDATE app.conversations SET title = %s WHERE id = %s RETURNING id", (title, cid))


def pin(cid: str, pinned: bool) -> None:
    db.execute("UPDATE app.conversations SET pinned_at = CASE WHEN %s THEN now() ELSE NULL END WHERE id = %s RETURNING id",
               (pinned, cid))


def delete(cid: str) -> None:
    db.execute("DELETE FROM app.qa_runs WHERE conversation_id = %s RETURNING id", (cid,))
    db.execute("DELETE FROM app.conversations WHERE id = %s RETURNING id", (cid,))


def get_summary(cid: str) -> dict[str, Any] | None:
    r = db.fetch_one("SELECT summary FROM app.conversations WHERE id = %s", (cid,))
    return (r or {}).get("summary")


def set_summary(cid: str, summary: dict[str, Any]) -> None:
    db.execute("UPDATE app.conversations SET summary = %s WHERE id = %s RETURNING id", (db.jsonb(summary), cid))


# ------------------------------------------------------------------ trạng thái hội thoại
# Ràng buộc người dùng muốn áp cho các câu sau (“từ giờ chỉ xét bang SP”): giữ tới khi người dùng bỏ (nói “bỏ lọc SP” hoặc bấm ✕
# trên câu trả lời). Bước hiểu ngữ cảnh (lvda.rag.memory) đọc danh sách này và viết nó vào câu tự đủ nghĩa của mỗi lượt.
MAX_CONSTRAINTS = 6


def get_state(cid: str | None) -> dict[str, Any]:
    """{constraints, analysis}: ràng buộc áp cho các câu sau và phiếu phân tích đang mở (lvda.rag.memory.analysis_of)."""
    if not cid:
        return {"constraints": [], "analysis": None}
    ensure_schema()
    r = db.fetch_one("SELECT state FROM app.conversations WHERE id = %s", (cid,))
    st = (r or {}).get("state") or {}
    analysis = st.get("analysis")
    return {"constraints": [c for c in st.get("constraints") or [] if isinstance(c, dict) and c.get("text")],
            "analysis": analysis if isinstance(analysis, dict) else None}


def set_state(cid: str, state: dict[str, Any]) -> None:
    """Ghi đè từng khóa được truyền (constraints, analysis), giữ nguyên các khóa khác của trạng thái."""
    db.execute("UPDATE app.conversations SET state = COALESCE(state, '{}'::jsonb) || %s WHERE id = %s RETURNING id",
               (db.jsonb(state), cid))


def set_analysis(cid: str, analysis: dict[str, Any]) -> None:
    ensure_schema()
    set_state(cid, {"analysis": analysis})


def _same(a: str, b: str) -> bool:
    return " ".join(a.lower().split()) == " ".join(b.lower().split())


def update_constraints(cid: str, add: list[str], drop: list[str], turn: int | None) -> list[dict[str, Any]]:
    """Thêm, bỏ ràng buộc; trả danh sách đang áp. Bỏ theo đúng chữ của ràng buộc (LLM chép lại từ danh sách đang áp)."""
    cur = get_state(cid)["constraints"]
    keep = [c for c in cur if not any(_same(c["text"], d) for d in drop if d)]
    for a in add:
        a = (a or "").strip()[:120]
        if a and not any(_same(c["text"], a) for c in keep):
            keep.append({"text": a, "since": turn})
    keep = keep[-MAX_CONSTRAINTS:]
    if keep != cur:
        set_state(cid, {"constraints": keep})
    return keep
