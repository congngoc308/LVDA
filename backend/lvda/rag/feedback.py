"""M14 Vòng phản hồi có kiểm soát: outbox bất đồng bộ.

Sau khi trả đáp án, pipeline chỉ ghi một dòng vào app.rag_outbox (rẻ, trong cùng request). Luồng nền xử lý:
  cache_store   → ghi Cache đáp án M1 (chỉ câu Xanh/Vàng đã trả lời, không bao giờ Đỏ/giữ lại)
  suggestion    → câu ad-hoc Vàng/Đỏ: soạn nháp glossary / Metric Skill vào app.rag_suggestions, engineer duyệt
                  (AI không tự cấp tin cậy, không tự thêm vào chỉ mục ví dụ)
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

from lvda import db
from lvda.rag import m1_cache

log = logging.getLogger("lvda.rag.outbox")
_worker: threading.Thread | None = None
_stop = threading.Event()


def enqueue(database_id: int, run_id: str | None, kind: str, payload: dict[str, Any]) -> None:
    payload = json.loads(json.dumps(payload, default=str, ensure_ascii=False))
    db.execute("INSERT INTO app.rag_outbox (database_id, run_id, kind, payload) VALUES (%s,%s,%s,%s)",
               (database_id, run_id, kind, db.jsonb(payload)))


def _handle(row: dict[str, Any]) -> None:
    p = row["payload"]
    if row["kind"] == "cache_store":
        m1_cache.store(row["database_id"], p["key"], p["question"], p["signature"], p["perm_group"], p["versions"], p.get("qvec"), p["run"])
    elif row["kind"] == "negative_cache":
        m1_cache.store_negative(row["database_id"], p["key"], p["answer"])
    elif row["kind"] == "suggestion":
        exists = db.fetch_one("SELECT 1 FROM app.rag_suggestions WHERE database_id = %s AND title = %s AND status = 'pending'",
                              (row["database_id"], p["title"]))
        if not exists:
            db.execute("INSERT INTO app.rag_suggestions (database_id, kind, title, payload, source_run) VALUES (%s,%s,%s,%s,%s)",
                       (row["database_id"], p["kind"], p["title"], db.jsonb(p), row["run_id"]))


def process(limit: int = 50) -> int:
    rows = db.fetch_all("""UPDATE app.rag_outbox SET status = 'working' WHERE id IN (
                             SELECT id FROM app.rag_outbox WHERE status = 'pending' ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED)
                           RETURNING id, database_id, run_id, kind, payload""", (limit,)) if _has_table() else []
    for r in rows:
        try:
            _handle(r)
            db.execute("UPDATE app.rag_outbox SET status = 'done', done_at = now() WHERE id = %s", (r["id"],))
        except Exception as e:  # noqa: BLE001 - một dòng lỗi không chặn hàng đợi
            log.exception("outbox %s", r["id"])
            db.execute("UPDATE app.rag_outbox SET status = 'error', error = %s WHERE id = %s", (str(e)[:500], r["id"]))
    return len(rows)


def _has_table() -> bool:
    return bool(db.fetch_one("SELECT to_regclass('app.rag_outbox') AS t")["t"])


def start_worker(interval: float = 1.0) -> None:
    global _worker
    if _worker and _worker.is_alive():
        return

    def loop() -> None:
        while not _stop.is_set():
            try:
                if process() == 0:
                    _stop.wait(interval)
            except Exception:  # noqa: BLE001
                log.exception("outbox loop")
                _stop.wait(5)

    _worker = threading.Thread(target=loop, name="rag-outbox", daemon=True)
    _worker.start()


def stop_worker() -> None:
    _stop.set()
    time.sleep(0)
