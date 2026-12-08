"""M1 Cache đáp án 2 tầng (mục 7, Phụ lục M1) + negative cache cho câu ngoài phạm vi.

M1.1 Tầng chính xác: khóa = sha256(rewritten_question chuẩn hóa, database, metric_ver, catalog_ver, sync_mark, nhóm quyền).
M1.2 Tầng ngữ nghĩa: pgvector HNSW, cùng database + cùng chỉ số, cosine ≥ 0,94.
M1.3 Xác nhận kép: so chữ ký tham số bằng code (kỳ chính, kỳ so sánh, chiều, bộ lọc) rồi mới hỏi DecisionPort.
M1.4 Theo quyền: đáp án chỉ dùng lại cho đúng nhóm quyền (viewer bị che PII).
Kỷ luật: vector phiên bản nằm trong khóa; jitter TTL; không cache Đỏ/giữ lại/lỗi; single-flight theo khóa.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import threading
from typing import Any

from lvda import config, db
from lvda.agent.nlu import strip_accents
from lvda.rag import decision, onnx_models
from lvda.rag.index import catalog_ver, metric_ver, sync_mark
from lvda.catalog import catalog_for

_flights: dict[str, threading.Lock] = {}
_flights_lock = threading.Lock()


def versions(database_id: int) -> dict[str, Any]:
    return {"metric_ver": metric_ver(database_id), "catalog_ver": catalog_ver(catalog_for(database_id)),
            "sync_mark": sync_mark(database_id)}


def signature(slots: dict[str, Any]) -> dict[str, Any]:
    t, c = slots.get("time") or {}, slots.get("compare") or {}
    return {"metric_id": slots.get("metric_id"), "time": [t.get("start"), t.get("end")], "compare": [c.get("start"), c.get("end")],
            "dimension": slots.get("dimension"), "top": (slots.get("top") or {}).get("n"),
            "filters": sorted(f"{f['column']}={f['value']}" for f in slots.get("filters", []))}


def exact_key(database_id: int, question: str, vers: dict[str, Any], perm_group: str) -> str:
    q = re.sub(r"[^a-z0-9/ ]", "", strip_accents(question)).strip()
    return hashlib.sha256(json.dumps([q, database_id, vers, perm_group], sort_keys=True).encode()).hexdigest()


def flight(key: str) -> threading.Lock:
    """Single-flight: cùng một câu hỏi tới cùng lúc thì chỉ một luồng chạy pipeline, luồng sau chờ rồi đọc cache."""
    with _flights_lock:
        return _flights.setdefault(key, threading.Lock())


def lookup(database_id: int, question: str, qvec: list[float] | None, vers: dict[str, Any], perm_group: str) -> dict[str, Any]:
    key = exact_key(database_id, question, vers, perm_group)
    out: dict[str, Any] = {"key": key, "hit": None, "tier": None}
    neg = db.fetch_one("SELECT answer FROM app.rag_negative_cache WHERE key = %s AND expires_at > now()", (key,))
    if neg:
        out.update(hit={"negative": neg["answer"]}, tier="negative")
        return out
    row = db.fetch_one("SELECT run FROM app.rag_answer_cache WHERE key = %s AND expires_at > now()", (key,))
    if row:
        db.execute("UPDATE app.rag_answer_cache SET hits = hits + 1 WHERE key = %s", (key,))
        out.update(hit=row["run"], tier="exact")
        return out
    if qvec is None:
        return out
    rows = db.fetch_all(
        """SELECT key, question, signature, run, 1 - (embedding <=> %s::vector) AS sim FROM app.rag_answer_cache
           WHERE database_id = %s AND perm_group = %s AND versions = %s AND expires_at > now() AND embedding IS NOT NULL
           ORDER BY embedding <=> %s::vector LIMIT 3""",
        (onnx_models.vec_literal(qvec), database_id, perm_group, db.jsonb(vers), onnx_models.vec_literal(qvec)))
    out["semantic_candidates"] = [{"question": r["question"], "sim": round(float(r["sim"]), 4)} for r in rows]
    return out | {"_semantic_rows": [r for r in rows if float(r["sim"]) >= config.SEMANTIC_CACHE_SIM]}


def confirm_semantic(rows: list[dict[str, Any]], question: str, sig: dict[str, Any]) -> tuple[dict[str, Any] | None, dict]:
    """M1.3: chữ ký tham số phải trùng 100% rồi mới hỏi DecisionPort."""
    for r in rows:
        if r["signature"] != sig:
            continue
        d = decision.confirm_same(question, r["question"])
        if d.choice == "same" and d.zone == "high":
            db.execute("UPDATE app.rag_answer_cache SET hits = hits + 1 WHERE key = %s", (r["key"],))
            return r["run"], {"question": r["question"], "p": d.p, "adapter": d.adapter}
    return None, {}


def store(database_id: int, key: str, question: str, sig: dict[str, Any], perm_group: str, vers: dict[str, Any],
          qvec: list[float] | None, run: dict[str, Any]) -> None:
    hours = config.CACHE_TTL_HOURS * (1 + random.uniform(-0.1, 0.1))  # jitter chống hết hạn đồng loạt
    db.execute(
        """INSERT INTO app.rag_answer_cache (key, database_id, metric_id, question, signature, perm_group, versions, embedding, run, expires_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s::vector,%s, now() + make_interval(secs => %s))
           ON CONFLICT (key) DO UPDATE SET run = EXCLUDED.run, expires_at = EXCLUDED.expires_at, signature = EXCLUDED.signature""",
        (key, database_id, sig.get("metric_id"), question, db.jsonb(sig), perm_group, db.jsonb(vers),
         onnx_models.vec_literal(qvec) if qvec else None, db.jsonb(run), hours * 3600))


def store_negative(database_id: int, key: str, answer: dict[str, Any]) -> None:
    db.execute("""INSERT INTO app.rag_negative_cache (key, database_id, answer, expires_at) VALUES (%s,%s,%s, now() + interval '5 minutes')
                  ON CONFLICT (key) DO UPDATE SET answer = EXCLUDED.answer, expires_at = EXCLUDED.expires_at""",
               (key, database_id, db.jsonb(answer)))
