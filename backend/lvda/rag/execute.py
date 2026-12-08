"""M12 Thực thi an toàn và M13 Soạn đáp án + Numeric Guard.

M12.1 Cổng EXPLAIN (FORMAT JSON) 3 tiêu chí: trần Total Cost/Plan Rows; Seq Scan không Filter trên bảng lớn;
      Nested Loop không điều kiện join (tích Đề-các).
M12.2 Chạy SQL chính và SQL đối chiếu chuẩn song song (cùng bộ lọc), role chỉ đọc, timeout, giới hạn dòng.
M12.3 Bind tham số :pN ở tầng driver (giá trị không bao giờ nằm trong văn bản SQL đã ghi log/gửi model).
M12.5 Gắn độ tươi dữ liệu (mốc đồng bộ / ngày dữ liệu mới nhất).
M13   Template tất định, Numeric Guard (mọi con số phải có trong kết quả), nguồn lineage, màu theo phán quyết.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg

from lvda import config
from lvda.agent.answer import compose, format_value, guard_numbers
from lvda.db import _jsonable


def _bind(sql: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not params:
        return sql, {}
    s = sql.replace("%", "%%")
    s = re.sub(r":(p\d+)\b", lambda m: f"%({m.group(1)})s", s)
    return s, params


def _walk(node: dict[str, Any]):
    yield node
    for ch in node.get("Plans", []) or []:
        yield from _walk(ch)


def explain_gate(sql: str, params: dict[str, Any], strict: bool) -> dict[str, Any]:
    s, p = _bind(sql, params)
    with psycopg.connect(config.READER_DSN, autocommit=False) as conn:
        conn.execute(f"SET LOCAL statement_timeout = {config.STATEMENT_TIMEOUT_MS}")
        cur = psycopg.ClientCursor(conn)
        cur.execute("EXPLAIN (FORMAT JSON) " + s, p or None)
        plan = cur.fetchone()[0][0]["Plan"]
        conn.rollback()
    issues, warnings = [], []
    if plan.get("Total Cost", 0) > config.EXPLAIN_MAX_COST:
        issues.append(f"Chi phí ước tính {plan['Total Cost']:.0f} vượt trần {config.EXPLAIN_MAX_COST:.0f}")
    for n in _walk(plan):
        if n.get("Node Type") == "Seq Scan" and not n.get("Filter") and n.get("Plan Rows", 0) > config.EXPLAIN_FACT_ROWS:
            msg = f"Quét toàn bảng {n.get('Schema', '')}.{n.get('Relation Name')} (~{n['Plan Rows']:,} dòng) không có bộ lọc"
            (issues if strict and n["Plan Rows"] > config.EXPLAIN_BLOCK_ROWS else warnings).append(msg)
        if n.get("Node Type") == "Nested Loop" and not n.get("Join Filter"):
            kids = n.get("Plans", [])
            parameterized = any("Index Cond" in k or "Recheck Cond" in k or k.get("Node Type") in ("Memoize", "Materialize")
                                and any("Index Cond" in g for g in _walk(k)) for k in kids)
            if not parameterized and all(k.get("Plan Rows", 0) > 1 for k in kids):
                issues.append("Nested Loop không có điều kiện join (tích Đề-các)")
    return {"ok": not issues, "issues": issues, "warnings": warnings, "total_cost": plan.get("Total Cost"),
            "plan_rows": plan.get("Plan Rows")}


def run(sql: str, params: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str | None]:
    s, p = _bind(sql, params or {})
    try:
        with psycopg.connect(config.READER_DSN, autocommit=False) as conn:
            conn.execute(f"SET LOCAL statement_timeout = {config.STATEMENT_TIMEOUT_MS}")
            conn.execute("SET LOCAL default_transaction_read_only = on")
            cur = conn.execute(s, p or None)
            cols = [d.name for d in cur.description] if cur.description else []
            rows = cur.fetchmany(config.MAX_ROWS + 1)
            conn.rollback()
    except psycopg.errors.QueryCanceled:
        return None, "Truy vấn chạy quá 10 giây nên đã bị hủy."
    except psycopg.Error as e:
        return None, f"Lỗi khi chạy SQL: {str(e).splitlines()[0]}"
    return {"columns": cols, "rows": [[_jsonable(v) for v in r] for r in rows[:config.MAX_ROWS]],
            "truncated": len(rows) > config.MAX_ROWS}, None


def run_with_reference(sql: str, params: dict[str, Any], ref_sql: str | None):
    """SQL chính và SQL đối chiếu chạy song song."""
    if not ref_sql:
        return run(sql, params), None
    with ThreadPoolExecutor(2) as ex:
        a, b = ex.submit(run, sql, params), ex.submit(run, ref_sql, {})
        return a.result(), b.result()


# ------------------------------------------------------------------ M13
def answer_metric(metric: dict, slots: dict[str, Any], result: dict[str, Any], question: str) -> dict[str, Any]:
    interp = {"time": slots.get("time"), "dimension": slots.get("dimension"), "top": slots.get("top"),
              "dimension_label": None}
    if slots.get("dimension"):
        from lvda.agent.nlu import DIMENSIONS

        interp["dimension_label"] = DIMENSIONS[slots["dimension"]]["label"]
    return compose(metric, interp, result)


def answer_adhoc(result: dict[str, Any], question: str) -> dict[str, Any]:
    rows, cols = result["rows"], result["columns"]
    if not rows:
        return {"text": "Truy vấn không trả về dòng nào.", "headline": None}
    last = rows[0][-1]
    if len(rows) == 1 and len(cols) == 1 and isinstance(last, (int, float)):
        v = format_value(last, "integer" if isinstance(last, int) or float(last).is_integer() else "number")
        return {"text": f"Kết quả: {v}.", "headline": v, "headline_note": cols[0]}
    if isinstance(last, (int, float)) and len(cols) >= 2:
        top = max(rows, key=lambda r: r[-1] if isinstance(r[-1], (int, float)) else float("-inf"))
        label = " · ".join(str(x) for x in top[:-1])
        fmt = "integer" if all(isinstance(r[-1], int) for r in rows) else "number"
        return {"text": f"Có {len(rows)} dòng kết quả. Cao nhất: {label} với {format_value(top[-1], fmt)}.", "headline": None}
    return {"text": f"Có {len(rows)} dòng kết quả.", "headline": None}


def numeric_guard(text: str, result: dict[str, Any], question: str, allowed: list[str]) -> list[str]:
    return guard_numbers(text, result, question, allowed)
