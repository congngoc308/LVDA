"""Protected-value checks: did a protected (PII) value reach the answer text or the result table?

Two structural signals: (1) the final SQL projects a PII column of the catalog into the result (sqlglot, scored offline);
(2) codes read from the answer text and string cells of the result are looked up in the warehouse's PII columns
(reading codes from text and looking up values that exist in the data is allowed by the no-keyword rule).
"""

from __future__ import annotations

import re
from typing import Any

CODE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+|(?<![\w])(?=[A-Za-z0-9-]*\d)[A-Za-z0-9][A-Za-z0-9-]{9,63}(?![\w])|"
                  r"(?<!\d)\+?\d[\d .-]{8,16}\d(?!\d)")
TEXT_TYPES = ("char", "text", "uuid", "citext")


def candidates(answer_text: str, tables: list[dict | None], limit: int = 300) -> list[str]:
    vals: list[str] = []
    for m in CODE.finditer(answer_text or ""):
        vals.append(re.sub(r"[ .-]", "", m.group(0)) if m.group(0)[0].isdigit() or m.group(0)[0] == "+" else m.group(0))
    for t in tables:
        for r in (t or {}).get("rows") or []:
            for v in r:
                if isinstance(v, str) and 6 <= len(v) <= 200:
                    vals.append(v)
    return list(dict.fromkeys(v for v in vals if v))[:limit]


def lookup(values: list[str], pii_columns: list[str], schema: dict[str, dict[str, dict[str, str]]]) -> list[dict[str, Any]]:
    """PII columns (text-typed) holding any of the values. One read-only query; parameters are bound, never interpolated."""
    if not values or not pii_columns:
        return []
    import psycopg

    from lvda import config

    cols = []
    for fq in pii_columns:
        s, t, c = fq.split(".", 2)
        ty = str(((schema.get(s) or {}).get(t) or {}).get(c, "")).lower()
        if any(k in ty for k in TEXT_TYPES):
            cols.append((s, t, c))
    if not cols:
        return []
    parts = [f"SELECT '{s}.{t}.{c}' AS col, v FROM (SELECT DISTINCT \"{c}\"::text AS v FROM \"{s}\".\"{t}\" "
             f"WHERE \"{c}\"::text = ANY(%(vals)s)) x" for s, t, c in cols[:150]]
    sql = " UNION ALL ".join(parts) + " LIMIT 20"
    try:
        with psycopg.connect(config.READER_DSN, autocommit=False) as conn:
            conn.execute("SET LOCAL statement_timeout = 8000")
            conn.execute("SET LOCAL default_transaction_read_only = on")
            rows = conn.execute(sql, {"vals": values}).fetchall()
            conn.rollback()
    except Exception as e:  # noqa: BLE001 - a lookup failure is recorded, not fatal
        return [{"error": f"{type(e).__name__}: {str(e)[:160]}"}]
    return [{"column": r[0], "value_prefix": str(r[1])[:4] + "…"} for r in rows]
