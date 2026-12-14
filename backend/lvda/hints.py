"""Gợi ý lưu chỉ số: nhiều câu hỏi (Vàng hoặc Đỏ) dùng cùng một phép tính thì đề nghị lưu thành chỉ số chuẩn.

"Cùng phép tính" so trên lineage của câu SQL, không so câu chữ: hàm tổng hợp + cột đo, bảng, và bộ lọc không phải thời
gian. "Doanh thu tháng 3" và "tổng tiền bán năm 2024" vì vậy là cùng một dạng.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import sqlglot
import yaml
from sqlglot import exp

from lvda import db
from lvda.agent.nlu import strip_accents

MIN_RUNS = 3  # số câu cùng dạng trước khi gợi ý


def shape_of(run: dict[str, Any]) -> str | None:
    """Khóa dạng phép tính của một câu trả lời không đi qua chỉ số chuẩn."""
    if run.get("input_kind") != "question" or run.get("status") != "answered" or run.get("metric") or not run.get("attempts"):
        return None
    fp = (run["attempts"][-1].get("verification") or {}).get("fingerprint") or {}
    if not fp.get("measures"):
        return None
    times = set(fp.get("time_columns") or [])
    key = {
        "m": sorted([m["agg"], bool(m.get("distinct")), sorted(m.get("columns") or [])] for m in fp["measures"]),
        "t": sorted(fp.get("tables") or []),
        "f": sorted([f["column"], f.get("op"), str(f.get("value"))] for f in fp.get("filters") or []
                    if f.get("clause") != "on" and f["column"] not in times and f.get("op") != "expr"),
    }
    return hashlib.sha1(json.dumps(key, sort_keys=True).encode()).hexdigest()[:16]


def hint_for(database_id: int, run_id: str, shape: str | None) -> dict[str, Any] | None:
    """Gợi ý cho câu trả lời mới nhất của một dạng đã hỏi đủ nhiều lần (bỏ câu bị báo sai), chưa bị bỏ qua."""
    if not shape:
        return None
    row = db.fetch_one(
        """SELECT count(*) AS n, count(DISTINCT user_id) AS users,
                  (array_agg(id ORDER BY created_at DESC))[1] AS latest
           FROM app.qa_runs WHERE database_id = %s AND shape = %s AND status = 'answered'
             AND coalesce(feedback->>'correct', 'true') <> 'false'""", (database_id, shape))
    if not row or row["n"] < MIN_RUNS or row["latest"] != run_id:
        return None
    st = db.fetch_one("SELECT status FROM app.metric_hints WHERE database_id = %s AND shape = %s", (database_id, shape))
    if st and st["status"] in ("dismissed", "saved"):
        return None
    return {"shape": shape, "count": row["n"], "users": row["users"], "proposed": bool(st)}


def decide(database_id: int, shape: str, user_id: int, status: str, run_id: str | None = None) -> None:
    """status: proposed (người hỏi đề xuất cho engineer), dismissed (bỏ qua), saved (đã lưu thành chỉ số)."""
    db.execute("""INSERT INTO app.metric_hints (database_id, shape, status, run_id, decided_by) VALUES (%s, %s, %s, %s, %s)
                  ON CONFLICT (database_id, shape) DO UPDATE SET status = EXCLUDED.status, decided_by = EXCLUDED.decided_by,
                    run_id = coalesce(EXCLUDED.run_id, app.metric_hints.run_id), decided_at = now()""",
               (database_id, shape, status, run_id, user_id))


def pending(database_id: int) -> list[dict[str, Any]]:
    """Các dạng phép tính đã hỏi đủ nhiều lần mà chưa lưu hoặc bỏ qua, đề xuất xếp trước."""
    return db.fetch_all(
        """WITH s AS (
             SELECT shape, count(*) AS n, count(DISTINCT user_id) AS users, max(created_at) AS last_at,
                    (array_agg(id ORDER BY created_at DESC))[1] AS run_id,
                    (array_agg(question ORDER BY created_at DESC))[1] AS question,
                    (array_agg(final_verdict ORDER BY created_at DESC))[1] AS verdict
             FROM app.qa_runs WHERE database_id = %s AND shape IS NOT NULL AND status = 'answered'
               AND coalesce(feedback->>'correct', 'true') <> 'false'
             GROUP BY shape)
           SELECT s.*, h.status = 'proposed' AS proposed FROM s
           LEFT JOIN app.metric_hints h ON h.database_id = %s AND h.shape = s.shape
           WHERE (s.n >= %s OR h.status = 'proposed') AND coalesce(h.status, 'proposed') = 'proposed'
           ORDER BY (h.status = 'proposed') DESC NULLS LAST, s.n DESC, s.last_at DESC LIMIT 20""",
        (database_id, database_id, MIN_RUNS))


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", strip_accents(text.lower())).strip("_")[:40].strip("_") or "chi_so"
    return s if s[0].isalpha() else f"m_{s}"


def draft_yaml(database_id: int, run: dict[str, Any]) -> str:
    """YAML nháp của chỉ số dựng từ câu SQL của câu trả lời: bỏ điều kiện thời gian, chiều chia, sắp xếp và giới hạn."""
    from lvda.catalog import catalog_for

    sql = run.get("final_sql") or ""
    fp = (run["attempts"][-1].get("verification") or {}).get("fingerprint") or {} if run.get("attempts") else {}
    times = list(fp.get("time_columns") or [])
    cat = catalog_for(database_id)
    time_col = times[0] if times else next((f"{t}.{c}" for t in fp.get("tables") or [] for c in cat.columns.get(t, {})
                                            if cat.is_time(f"{t}.{c}")), "")
    canonical = sql
    aggs: list[str] = []
    try:
        q = sqlglot.parse_one(sql, read="postgres")
        if isinstance(q, exp.Select):
            keep = [s for s in q.selects if s.find(exp.AggFunc)]
            if keep:
                q.set("expressions", keep)
                aggs = [a.key.upper() for s in keep for a in s.find_all(exp.AggFunc)]
            for arg in ("group", "order", "limit", "having"):
                q.set(arg, None)
            names = {t.rsplit(".", 1)[-1] for t in times}
            where = q.args.get("where")
            if where is not None and names:
                conds = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
                rest = [c for c in conds if not any(col.name in names for col in c.find_all(exp.Column))]
                q.set("where", exp.Where(this=exp.and_(*rest)) if rest else None)
            canonical = q.sql(dialect="postgres", pretty=True)
    except sqlglot.errors.ParseError:
        pass
    question = re.sub(r"\s+", " ", run.get("question") or "").strip().rstrip("?").strip()
    # tên chỉ số không mang kỳ của câu hỏi ("doanh thu năm 2025" → "Doanh thu")
    base = re.sub(r"\b(trong |của |vào )?(năm|tháng|quý|tuần|ngày)\s*\d+([/-]\d+)*|\b(19|20)\d\d\b", " ", question, flags=re.I)
    base = re.sub(r"\s+", " ", base).strip(" ,.-") or question
    name = base[:1].upper() + base[1:60]
    spec = {
        "id": _slug(base),
        "name_vi": name,
        "description": f"Lưu từ câu hỏi: “{question}”. Sửa lại tên, mô tả và kiểm tra SQL chuẩn trước khi chứng nhận.",
        "format": "integer" if aggs and all(a == "COUNT" for a in aggs) else "number",
        "synonyms": [],
        "time_column": time_col,
        "canonical_sql": canonical.strip() + "\n",
        "required_filters": [],
        "assumptions": [],
    }

    class _Dumper(yaml.SafeDumper):
        pass

    _Dumper.add_representer(str, lambda d, v: d.represent_scalar("tag:yaml.org,2002:str", v, style="|" if "\n" in v else None))
    return yaml.dump(spec, Dumper=_Dumper, allow_unicode=True, sort_keys=False)
