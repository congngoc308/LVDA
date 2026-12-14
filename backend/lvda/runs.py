"""Đọc lịch sử hỏi đáp từ DB, kèm lineage (mart → raw) để giao diện vẽ đồ thị bằng chứng."""

from __future__ import annotations

import re

from lvda import db
from lvda.catalog import Catalog, catalog_for, get_catalog
from lvda.hints import hint_for
from lvda.metrics import get_metric

METRIC_FIELDS = ("id", "name_vi", "description", "status", "version", "format", "unit", "time_column", "canonical_sql",
                 "required_filters")
MASK = "•••"


def _lineage(verification: dict | None, cat: Catalog) -> dict | None:
    fp = (verification or {}).get("fingerprint")
    if not fp:
        return None
    column_raw = fp.get("column_raw") or {}

    def raw(c: str) -> list[str]:
        return column_raw.get(c) or cat.to_raw([c])

    return {
        "measures": [{"column": c, "raw": raw(c)} for c in fp["measure_columns"]],
        "measure_sql": [m["sql"] for m in fp["measures"]],
        "filters": [{**f, "raw": raw(f["column"])} for f in fp["filters"]],
        "joins": fp["joins"],
        "group_by": [{**g, "raw": sorted({r for c in g["columns"] for r in raw(c)})} for g in fp["group_by"]],
        "tables": fp["tables"],
        "time_columns": fp["time_columns"],
    }


def _pii_outputs(verification: dict | None, cat: Catalog) -> set[str]:
    """Tên cột đầu ra trả giá trị PII ở mức dòng (không tổng hợp)."""
    fp = (verification or {}).get("fingerprint") or {}
    pii = cat.pii
    return {o["name"] for o in fp.get("outputs", []) if not o["aggregated"] and set(o["columns"]) & pii}


NOUNS = [(re.compile(r"seller|vendor|supplier|nguoi_ban|nha_cung"), "Người bán"),
         (re.compile(r"employee|staff|nhan_vien"), "Nhân viên"),
         (re.compile(r"customer|buyer|client|member|khach"), "Khách hàng")]


def _noun(names: list[str]) -> str:
    text = " ".join(names).lower()
    return next((n for rx, n in NOUNS if rx.search(text)), "Đối tượng")


def mask_result(result: dict | None, verification: dict | None, cat: Catalog | None = None,
                answer: dict | None = None) -> tuple[dict | None, list[str], dict | None]:
    """SEC-05: thay giá trị cột nhạy cảm cho viewer bằng bí danh “Khách hàng 1, 2…” theo thứ tự xuất hiện.

    Cùng một người (cùng bộ giá trị nhạy cảm) luôn mang cùng số; cột nhạy cảm thứ hai trở đi của dòng hiện •••.
    Câu trả lời chữ cũng được thay, vì nó có thể nhắc lại tên ở dòng cao nhất."""
    if not result:
        return result, [], answer
    cat = cat or get_catalog()
    hidden = _pii_outputs(verification, cat)
    idx = [i for i, c in enumerate(result["columns"]) if c in hidden]
    if not idx:
        return result, [], answer
    fp = (verification or {}).get("fingerprint") or {}
    src = [c for o in fp.get("outputs", []) if o["name"] in hidden for c in o["columns"]]
    noun = _noun([result["columns"][i] for i in idx] + src)
    alias: dict[tuple, str] = {}
    swap: dict[str, str] = {}
    rows = []
    for r in result["rows"]:
        key = tuple(r[i] for i in idx)
        name = alias.setdefault(key, f"{noun} {len(alias) + 1}")
        for i in idx:
            if r[i] is not None and len(str(r[i]).strip()) >= 3:  # chuỗi quá ngắn dễ trùng chữ thường trong câu
                swap.setdefault(str(r[i]), name)
        rows.append([(name if i == idx[0] else MASK) if i in idx else v for i, v in enumerate(r)])
    cols = [result["columns"][i] for i in idx]
    if answer:
        answer = _swap(answer, sorted(swap.items(), key=lambda kv: -len(kv[0])))
    return {**result, "rows": rows, "masked": cols, "alias": noun}, cols, answer


def _swap(v, pairs: list[tuple[str, str]]):
    if isinstance(v, str):
        for raw, name in pairs:
            v = v.replace(raw, name)
        return v
    if isinstance(v, list):
        return [_swap(x, pairs) for x in v]
    if isinstance(v, dict):
        return {k: _swap(x, pairs) for k, x in v.items()}
    return v


def get_run(database_id: int, run_id: str, role: str = "engineer") -> dict | None:
    row = db.fetch_one(
        """SELECT r.*, u.name AS user_name FROM app.qa_runs r LEFT JOIN app.users u ON u.id = r.user_id
           WHERE r.id = %s AND r.database_id = %s""", (run_id, database_id))
    if not row:
        return None
    attempts = db.fetch_all("SELECT * FROM app.qa_attempts WHERE run_id = %s ORDER BY attempt_no", (run_id,))
    reviews = db.fetch_all(
        """SELECT q.decision, q.reason, q.edited_sql, q.decided_at, u.name AS reviewer FROM app.qa_reviews q
           LEFT JOIN app.users u ON u.id = q.reviewer_id WHERE q.run_id = %s ORDER BY q.id""", (run_id,))
    metric = get_metric(database_id, row["metric_id"]) if row["metric_id"] else None
    cat = catalog_for(database_id)
    final_ver = attempts[-1]["verification"] if attempts else None
    result, answer = row["result"], row["answer"]
    masked: list[str] = []
    if role != "engineer":
        result, masked, answer = mask_result(result, final_ver, cat, answer)
    return {
        "id": row["id"], "question": row["question"], "title": row.get("title"),
        "conversation_id": row.get("conversation_id"), "turn_no": row.get("turn_no"), "input_kind": row["input_kind"], "intent": row["intent"],
        "interpretation": row["interpretation"], "status": row["status"], "final_verdict": row["final_verdict"],
        "final_sql": row["final_sql"], "answer": answer, "result": result, "masked_columns": masked,
        "usage": row["usage"], "review_status": row["review_status"], "feedback": row["feedback"],
        "created_at": row["created_at"], "user_name": row["user_name"], "request_id": row.get("request_id"),
        "metric": {k: metric.get(k) for k in METRIC_FIELDS} if metric else None,
        "attempts": [{
            "no": a["attempt_no"], "sql": a["sql"], "source": a["source"], "verdict": a["verdict"],
            "verification": a["verification"], "notes": (a["notes"] or {}).get("notes", []),
            "fix_notes": (a["notes"] or {}).get("fix_notes", []), "latency_ms": float(a["latency_ms"] or 0),
            "lineage": _lineage(a["verification"], cat),
        } for a in attempts],
        "lineage": _lineage(final_ver, cat),
        "reviews": reviews,
        "metric_hint": hint_for(database_id, row["id"], row.get("shape")),
    }


def list_runs(database_id: int, user_id: int | None = None, limit: int = 30) -> list[dict]:
    where, params = "database_id = %s", [database_id]
    if user_id:
        where += " AND user_id = %s"
        params.append(user_id)
    params.append(limit)
    return db.fetch_all(
        f"""SELECT id, question, title, pinned_at IS NOT NULL AS pinned, input_kind, status, final_verdict, metric_id,
                   review_status, created_at, answer->>'headline' AS headline
            FROM app.qa_runs WHERE {where} ORDER BY pinned_at DESC NULLS LAST, created_at DESC LIMIT %s""", params)
