"""Frame → SQL for canonical metrics, deterministic (0 LLM).

The base query always comes from the existing compiler (`lvda.agent.metric_sql.build`: definition, required filters,
time filter, the dimensions it knows, top N). This module adds, with sqlglot, what frames need beyond it:

- filters on another table of the order (payments, items, sellers) as EXISTS semi-joins, so the metric's grain never
  fans out (a payment filter on GMV must not multiply item rows); filters on tables the base already reads are plain
  predicates; IN / NOT IN / != besides =;
- several periods (compare): one OR of the periods, grouped by the start of the period they fall in;
- time grains other than month (day, week, quarter, year) and the customer city;
- sort / limit / offset for any dimension, a threshold on the measure (HAVING);
- share and rank of a group: a deterministic wrapper with window functions over the compiled breakdown.

`supports(frame, metric)` says whether a frame can be compiled; anything else goes to the ad-hoc path.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import sqlglot
from sqlglot import exp

from lvda.agent import metric_sql
from lvda.rag.m2_m3 import FILTER_ALLOWLIST

TIME = ("day", "week", "month", "quarter", "year")
UNIT_DAYS = {"day": 1, "week": 7, "month": 28, "quarter": 89, "year": 365}
EXTRA_DIM = {"customer_city": ("o", "o.customer_city")}
# filter column → (table, alias inside the metric query, column, join key to the order)
CHILD = {
    "mart.fct_payments": ("p", "order_id"),
    "mart.fct_order_items": ("i", "order_id"),
    "mart.fct_reviews": ("r", "order_id"),
}


def _q(v: Any) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _pred(expr: str, op: str, vals: list[str]) -> str:
    vals = [str(v) for v in vals]
    if op in ("in", "not_in") or len(vals) > 1:
        neg = "NOT " if op in ("not_in", "!=") else ""
        return f"{expr} {neg}IN ({', '.join(_q(v) for v in vals)})"
    op = {"!=": "<>"}.get(op, op)
    return f"{expr} {op} {_q(vals[0])}"


def required_dup(f: dict[str, Any], metric: dict[str, Any]) -> bool:
    """A filter the metric's definition already applies (GMV is delivered orders: "đơn đã giao" adds nothing)."""
    vals = [str(v) for v in f.get("vals") or []]
    for r in metric.get("required_filters") or []:
        col = str(r.get("column") or "")
        if col.rsplit(".", 1)[-1] != str(f.get("col") or "").rsplit(".", 1)[-1] or f.get("op") not in ("=", "in"):
            continue
        rv = r.get("value")
        if (r.get("op") in (None, "=") and vals == [str(rv)]) or (r.get("op") == "in" and set(vals) <= {str(x) for x in rv or []}):
            return True
    return False


def supports(frame: dict[str, Any], metric: dict[str, Any]) -> tuple[bool, str | None]:
    dim = frame.get("dim")
    if dim and not (dim in TIME or dim in metric_sql.DIM_EXPR or dim in EXTRA_DIM):
        return False, f"chiều {dim} cần SQL riêng"
    if dim in metric_sql.DIM_EXPR and not metric_sql.supports(metric, dim):
        return False, f"chỉ số {metric['id']} không chia theo {dim}"
    for f in frame.get("filters") or []:
        if required_dup(f, metric):
            continue
        if f.get("col") not in FILTER_ALLOWLIST or f.get("op") not in ("=", "in", "!=", "not_in"):
            return False, f"bộ lọc {f.get('col')} ngoài phạm vi của chỉ số chuẩn"
    if frame.get("shape") in ("list", "distribution"):
        return False, "dạng kết quả cần SQL riêng"
    ps = frame.get("periods") or []
    if any(str(a["start"]) < str(b["end"]) and str(b["start"]) < str(a["end"]) for i, a in enumerate(ps) for b in ps[i + 1:]):
        # one CASE over the periods puts every row of the inner period in the outer one (tháng 3 vs quý 1)
        return False, "các kỳ so sánh lồng nhau cần SQL riêng"
    return True, None


def finer(dim: str | None, periods: list[dict[str, Any]]) -> bool:
    """A time grain that splits every period into several groups (months inside years, days inside a holiday week)."""
    if dim not in UNIT_DAYS or not periods:
        return False
    return all((date.fromisoformat(str(p["end"])[:10]) - date.fromisoformat(str(p["start"])[:10])).days >= 2 * UNIT_DAYS[dim]
               for p in periods)


def _base_aliases(metric: dict[str, Any]) -> set[str]:
    return {t.alias_or_name for t in sqlglot.parse_one(metric["canonical_sql"], read="postgres").find_all(exp.Table)}


def _filter_sql(f: dict[str, Any], present: set[str]) -> tuple[str | None, str | None]:
    """(plain predicate for build's extra_filters, EXISTS predicate added afterwards)."""
    col = f["col"]
    expr = FILTER_ALLOWLIST[col]
    alias = expr.split(".", 1)[0]
    if alias in present or alias == "o":
        return _pred(expr, f.get("op") or "=", f.get("vals") or []), None
    # an order with several rows in the other table: "không dùng voucher" excludes the order when ANY of its rows has the
    # value (NOT EXISTS … IN), not when one of its rows lacks it (EXISTS … NOT IN keeps a voucher + card order)
    neg = (f.get("op") or "=") in ("!=", "not_in")
    op, wrap = ("in", "NOT EXISTS") if neg else (f.get("op") or "=", "EXISTS")
    if alias == "s":
        inner = _pred("s.state", op, f.get("vals") or [])
        if "i" in present:
            return _pred(expr, f.get("op") or "=", f.get("vals") or []), None  # build joins s through the item row
        return None, (f"{wrap} (SELECT 1 FROM mart.fct_order_items AS fi JOIN mart.dim_sellers AS s ON s.seller_id = fi.seller_id "
                      f"WHERE fi.order_id = o.order_id AND {inner})")
    table = next(t for t, (a, _) in CHILD.items() if a == alias)
    inner = _pred(f"x.{expr.split('.', 1)[1]}", op, f.get("vals") or [])
    return None, f"{wrap} (SELECT 1 FROM {table} AS x WHERE x.order_id = o.order_id AND {inner})"


def compile_frame(frame: dict[str, Any], metric: dict[str, Any]) -> dict[str, Any]:
    """→ {sql, base_sql, extra (plain predicates), notes}. base_sql is the compiled metric query before the share/rank
    wrapper (the verifier checks it against the definition)."""
    present = _base_aliases(metric)
    plain: list[str] = []
    exists: list[str] = []
    notes: list[str] = []
    for f in frame.get("filters") or []:
        if required_dup(f, metric):
            notes.append(f"Bỏ điều kiện {f['col'].rsplit('.', 1)[-1]} = {f['vals'][0]}: định nghĩa chỉ số đã gồm điều kiện này")
            continue
        p, e = _filter_sql(f, present)
        if p:
            plain.append(p)
        if e:
            exists.append(e)
    periods = frame.get("periods") or []
    dim = frame.get("dim")
    multi = len(periods) > 1
    build_dim = dim if (dim in metric_sql.DIM_EXPR or dim == "month") and not multi else None
    order = frame.get("sort") or ""
    top = None
    if build_dim and build_dim != "month":
        n = frame.get("limit")
        top = {"n": int(n) + int(frame.get("offset") or 0) if n else 30 if not frame.get("threshold") else 1000,
               "order": "asc" if order == "asc" else "desc"}
    interp = {"time": periods[0] if len(periods) == 1 else None, "dimension": build_dim, "top": top}
    if dim == "payment_type" and metric_sql.needs_unique_payment(metric["canonical_sql"]):
        plain.append("p.payment_sequential = 1")  # one payment row per order: no fan-out over split payments
    sql, _ = metric_sql.build(metric, interp, wrong=False, extra_filters=plain)
    q: exp.Select = sqlglot.parse_one(sql, read="postgres")
    tcol = metric_sql._short_time(metric, False, q)
    if exists:
        _ensure(q, "o")  # the semi-joins correlate on o.order_id: a metric over reviews joins its order first
    for e in exists:
        q.where(e, dialect="postgres", copy=False)
    measure = q.selects[-1]
    m_alias = measure.alias_or_name
    m_expr = measure.this if isinstance(measure, exp.Alias) else measure
    grain_key = None
    if multi:
        ors = " OR ".join(f"({tcol} >= {_q(p['start'])} AND {tcol} < {_q(p['end'])})" for p in periods)
        q.where(f"({ors})", dialect="postgres", copy=False)
        grain_key = _common_grain(periods) or "period"
        case = "CASE " + " ".join(f"WHEN {tcol} >= {_q(p['start'])} AND {tcol} < {_q(p['end'])} THEN CAST({_q(p['start'])} AS DATE)"
                                  for p in periods) + " END"
        _add_dim(q, f"{case} AS {grain_key}", case)
        series = dim in TIME and finer(dim, periods)  # "từng tháng năm 2017 và 2018": a series inside each period
        if series:
            expr = f"CAST({tcol} AS DATE)" if dim == "day" else f"CAST(DATE_TRUNC('{dim}', {tcol}) AS DATE)"
            _add_dim(q, f"{expr} AS {dim}", expr, first=False)
        elif dim and dim not in TIME and (dim in metric_sql.DIM_EXPR or dim in EXTRA_DIM):
            alias, alias_expr = metric_sql.DIM_EXPR.get(dim) or EXTRA_DIM[dim]
            _ensure(q, alias)  # build only joins the table of a dimension it groups by itself (one period)
            _add_dim(q, f"{alias_expr} AS {dim}", alias_expr, first=True)
        q.set("order", None)
        q.order_by(grain_key, dialect="postgres", copy=False)
        if series:
            q.order_by(dim, dialect="postgres", copy=False)
    elif dim in TIME and dim != "month":
        expr = f"CAST({tcol} AS DATE)" if dim == "day" else f"CAST(DATE_TRUNC('{dim}', {tcol}) AS DATE)"
        _add_dim(q, f"{expr} AS {dim}", expr)
        q.order_by(f"{dim} ASC", dialect="postgres", copy=False)
    elif dim in EXTRA_DIM:
        _ensure(q, EXTRA_DIM[dim][0])  # a metric over reviews reads the order only when it needs it
        expr = EXTRA_DIM[dim][1]
        _add_dim(q, f"{expr} AS {dim}", expr)
    if frame.get("threshold"):
        t = frame["threshold"]
        val = float(t.get("value") or 0)
        if t.get("pct") and metric.get("format") in ("percent", "ratio"):
            val = val / 100.0
        q.having(f"{m_expr.sql(dialect='postgres')} {t.get('op') or '>'} {val:g}", dialect="postgres", copy=False)
    if dim and not multi and (order or frame.get("limit") or frame.get("offset") or dim in EXTRA_DIM):
        if dim in TIME and not order and not frame.get("limit"):
            pass  # a time series keeps its time order
        else:
            q.set("order", None)
            q.order_by(f"{m_alias} {'ASC' if order == 'asc' else 'DESC'} NULLS LAST", dialect="postgres", copy=False)
            lim = frame.get("limit")
            if lim:
                q.limit(int(lim), copy=False)
            elif dim in EXTRA_DIM and not frame.get("threshold"):
                q.limit(30, copy=False)
            else:
                q.set("limit", None)
            if frame.get("offset"):
                q.offset(int(frame["offset"]), copy=False)
    elif dim and frame.get("threshold"):
        q.set("limit", None)
    base_sql = q.sql(dialect="postgres", pretty=True)
    out_sql = base_sql
    shape = frame.get("shape")
    focus = frame.get("focus") or []
    if shape in ("share", "rank_of") and dim and not multi:
        out_sql = _wrap(q, dim, m_alias, shape, focus, frame.get("sort") or "desc")
    return {"sql": out_sql, "base_sql": base_sql, "extra": plain, "exists": exists, "notes": notes, "grain_key": grain_key,
            "time_col": tcol}


def _ensure(q: exp.Select, alias: str) -> None:
    """Join the table behind an alias the way metric_sql.build does (s through the item row, i and p through the order)."""
    present = {t.alias_or_name for t in q.find_all(exp.Table)}
    if alias in present or alias not in metric_sql.JOINS:
        return
    if alias == "s":
        _ensure(q, "i")
    if alias in ("i", "p"):
        _ensure(q, "o")
    table, on = metric_sql.JOINS[alias]
    q.join(table, on=on, dialect="postgres", copy=False)


def _add_dim(q: exp.Select, select_sql: str, group_sql: str, first: bool = True) -> None:
    sel = sqlglot.parse_one(select_sql, read="postgres")
    q.set("expressions", [sel, *q.selects] if first else [*q.selects[:-1], sel, q.selects[-1]])
    q.group_by(group_sql, dialect="postgres", copy=False)


def _common_grain(periods: list[dict[str, Any]]) -> str | None:
    gs = {p.get("grain") for p in periods}
    if len(gs) == 1 and next(iter(gs)) in TIME:
        return next(iter(gs))
    return None


def _wrap(q: exp.Select, dim: str, m_alias: str, shape: str, focus: list[str], order: str) -> str:
    """Breakdown with each group's share of the total and its rank, narrowed to the groups the question is about."""
    inner = q.copy()
    inner.set("order", None)
    inner.set("limit", None)
    inner.set("offset", None)
    direction = "ASC" if order == "asc" else "DESC"
    body = (f"SELECT x.{dim}, x.{m_alias}, x.{m_alias} / NULLIF(SUM(x.{m_alias}) OVER (), 0) AS share,\n"
            f"       RANK() OVER (ORDER BY x.{m_alias} {direction} NULLS LAST) AS rank_position, COUNT(*) OVER () AS group_count\n"
            f"FROM (\n{inner.sql(dialect='postgres', pretty=True)}\n) AS x")
    if not focus:
        return body + "\nORDER BY rank_position"
    return (f"SELECT * FROM (\n{body}\n) AS y WHERE y.{dim} IN ({', '.join(_q(v) for v in focus)})\nORDER BY y.rank_position")


# filter column of the compiler's allowlist → the dimension that groups by it
COL_DIM = {"mart.fct_orders.customer_state": "customer_state", "mart.dim_customers.state": "customer_state",
           "mart.fct_orders.customer_city": "customer_city", "mart.dim_customers.city": "customer_city",
           "mart.dim_sellers.state": "seller_state", "mart.fct_payments.payment_type": "payment_type",
           "mart.fct_order_items.category": "category"}
DIM_COL = {"customer_state": "mart.fct_orders.customer_state", "customer_city": "mart.fct_orders.customer_city",
           "seller_state": "mart.dim_sellers.state", "payment_type": "mart.fct_payments.payment_type",
           "category": "mart.fct_order_items.category"}


def iso(d: date) -> str:
    return d.isoformat()
