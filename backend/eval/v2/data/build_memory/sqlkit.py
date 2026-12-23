"""Authoring helpers for the memory dataset: compose standalone gold SQL from the warehouse's official metric definitions.

Written independently of LVDA's own SQL compiler (lvda/agent/metric_sql.py); the validator cross-checks the two where both
apply. Definitions follow backend/metrics/metrics.yml and the verifier traps in backend/lvda/verifier/rules.py:

- status filters per metric (gmv/aov/product_revenue/late/avg_delivery: delivered; counts and payment_total: not canceled or
  unavailable; cancel_rate: none), COUNT(DISTINCT ...) for counts, customer_unique_id for customers (V07);
- time column: mart.fct_orders.purchased_at, except avg_review_score (mart.fct_reviews.created_at, latest review only);
- no fan-out (V05): filters on a child table of an order-grain metric use EXISTS, never a join that multiplies rows.

Every helper returns (sql, slots); slots is the structured interpretation a correct system should hold for the turn.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

# ------------------------------------------------------------------ periods
@dataclass(frozen=True)
class Period:
    start: str  # ISO date, inclusive
    end: str  # ISO date, exclusive
    label: str

    @property
    def slot(self) -> str:
        return f"{self.start}..{self.end}"


def Y(y: int) -> Period:
    return Period(f"{y}-01-01", f"{y + 1}-01-01", f"năm {y}")


def Mo(y: int, m: int) -> Period:
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return Period(f"{y}-{m:02d}-01", f"{ny}-{nm:02d}-01", f"tháng {m}/{y}")


def Q(y: int, q: int) -> Period:
    s = (q - 1) * 3 + 1
    ny, nm = (y + 1, 1) if q == 4 else (y, s + 3)
    return Period(f"{y}-{s:02d}-01", f"{ny}-{nm:02d}-01", f"quý {q}/{y}")


def Day(y: int, m: int, d: int) -> Period:
    from datetime import timedelta

    s = date(y, m, d)
    return Period(s.isoformat(), (s + timedelta(days=1)).isoformat(), f"ngày {d}/{m}/{y}")


def Span(a: Period, b: Period) -> Period:
    return Period(a.start, b.end, f"{a.label} – {b.label}")


# ------------------------------------------------------------------ metrics
@dataclass(frozen=True)
class MetricDef:
    expr: str
    root: str  # orders | items | payments | reviews
    status: str | None  # delivered | valid | None
    order_grain: bool = True  # False: the measure is not per order (items sums), category filter may filter rows directly


METRICS: dict[str, MetricDef] = {
    "gmv": MetricDef("SUM(i.price + i.freight_value)", "items", "delivered", order_grain=False),
    "product_revenue": MetricDef("SUM(i.price)", "items", "delivered", order_grain=False),
    "aov": MetricDef("SUM(i.price + i.freight_value) / COUNT(DISTINCT o.order_id)", "items", "delivered", order_grain=False),
    "order_count": MetricDef("COUNT(DISTINCT o.order_id)", "orders", "valid"),
    "customer_count": MetricDef("COUNT(DISTINCT o.customer_unique_id)", "orders", "valid"),
    "seller_count": MetricDef("COUNT(DISTINCT i.seller_id)", "items", "valid", order_grain=False),
    "late_delivery_rate": MetricDef("AVG(CASE WHEN o.delivered_at > o.estimated_at THEN 1.0 ELSE 0.0 END)", "orders", "delivered"),
    "avg_delivery_days": MetricDef("AVG(EXTRACT(EPOCH FROM (o.delivered_at - o.purchased_at)) / 86400.0)", "orders", "delivered"),
    "cancel_rate": MetricDef("AVG(CASE WHEN o.order_status = 'canceled' THEN 1.0 ELSE 0.0 END)", "orders", None),
    "avg_review_score": MetricDef("AVG(r.review_score)", "reviews", None),
    "payment_total": MetricDef("SUM(p.payment_value)", "payments", "valid", order_grain=False),
}
STATUS_SQL = {"delivered": "o.order_status = 'delivered'", "valid": "o.order_status NOT IN ('canceled', 'unavailable')"}

# dimension -> (sql expression, alias it needs)
DIMS = {
    "customer_state": ("o.customer_state", "o"),
    "customer_city": ("o.customer_city", "o"),
    "category": ("COALESCE(i.category, 'unknown')", "i"),
    "seller_state": ("s.state", "s"),
    "payment_type": ("p.payment_type", "p"),
    "month": ("CAST(DATE_TRUNC('month', {t}) AS DATE)", None),
    "quarter": ("CAST(DATE_TRUNC('quarter', {t}) AS DATE)", None),
    "year": ("CAST(DATE_TRUNC('year', {t}) AS DATE)", None),
    "day": ("CAST({t} AS DATE)", None),
    "order_status": ("o.order_status", "o"),
}
# filter column -> alias of the table that holds it
FILTER_COL = {"customer_state": "o", "customer_city": "o", "category": "i", "payment_type": "p", "seller_state": "s",
              "order_status": "o"}


def _lit(v) -> str:
    if isinstance(v, (int, float)):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


@dataclass
class F:
    """A filter slot: column (short name) op value(s)."""

    col: str
    value: object
    op: str = "="

    @property
    def slot(self) -> str:
        if isinstance(self.value, (list, tuple)):
            return f"{self.col} {self.op} (" + ", ".join(_lit(v) for v in self.value) + ")"
        return f"{self.col} {self.op} {_lit(self.value)}"

    def sql_on(self, expr: str) -> str:
        if isinstance(self.value, (list, tuple)):
            return f"{expr} {self.op} (" + ", ".join(_lit(v) for v in self.value) + ")"
        return f"{expr} {self.op} {_lit(self.value)}"


@dataclass
class Spec:
    metric: str
    period: Period | list[Period] | None = None
    filters: list[F] = field(default_factory=list)
    dim: str | None = None
    top: int | None = None
    asc: bool = False
    order_by_dim: bool = False


def _time_col(m: MetricDef) -> str:
    return "r.created_at" if m.root == "reviews" else "o.purchased_at"


def metric_sql(metric: str, period: Period | list[Period] | None = None, filters: list[F] | None = None, dim: str | None = None,
               top: int | None = None, asc: bool = False, order_by_dim: bool = False) -> tuple[str, dict]:
    """Standalone SQL for one canonical metric with period(s), filters, one dimension and optional top/bottom N."""
    m = METRICS[metric]
    filters = list(filters or [])
    t = _time_col(m)
    frm: list[str] = []
    where: list[str] = []
    have: set[str] = set()

    if m.root == "orders":
        frm.append("mart.fct_orders AS o")
        have.add("o")
    elif m.root == "items":
        frm += ["mart.fct_order_items AS i", "JOIN mart.fct_orders AS o ON o.order_id = i.order_id"]
        have |= {"i", "o"}
    elif m.root == "payments":
        frm += ["mart.fct_payments AS p", "JOIN mart.fct_orders AS o ON o.order_id = p.order_id"]
        have |= {"p", "o"}
    elif m.root == "reviews":
        frm.append("mart.fct_reviews AS r")
        have.add("r")
        where.append("r.is_latest = TRUE")

    def need(alias: str) -> None:
        if alias in have:
            return
        if alias == "o":
            if m.root != "reviews":
                raise ValueError("orders always present")
            frm.append("JOIN mart.fct_orders AS o ON o.order_id = r.order_id")  # reviews is unique per order when is_latest
        elif alias == "i":
            if m.order_grain and not metric.endswith("_count") and metric != "order_count":
                raise ValueError(f"{metric}: joining items would fan out; use an EXISTS filter instead")
            need("o")
            frm.append("JOIN mart.fct_order_items AS i ON i.order_id = o.order_id")
        elif alias == "s":
            need("i")
            frm.append("JOIN mart.dim_sellers AS s ON s.seller_id = i.seller_id")
        elif alias == "p":
            if m.root != "payments" and not metric.endswith("_count"):
                raise ValueError(f"{metric}: joining payments would fan out; use an EXISTS filter instead")
            need("o")
            frm.append("JOIN mart.fct_payments AS p ON p.order_id = o.order_id")
        have.add(alias)

    if m.status:
        where.append(STATUS_SQL[m.status])
    periods = period if isinstance(period, list) else ([period] if period else [])
    if periods:
        parts = [f"({t} >= '{p.start}' AND {t} < '{p.end}')" for p in periods]
        where.append(parts[0] if len(parts) == 1 else "(" + " OR ".join(parts) + ")")
    for f in filters:
        alias = FILTER_COL[f.col]
        col = "state" if f.col == "seller_state" else f.col
        if alias in have or (alias == "o" and m.root == "reviews"):
            need(alias)
            where.append(f.sql_on(f"{alias}.{col}"))
        elif alias == "i" and (m.order_grain or m.root in ("payments", "reviews")):
            oid = "r.order_id" if m.root == "reviews" else "o.order_id"
            where.append(f"EXISTS (SELECT 1 FROM mart.fct_order_items AS fi WHERE fi.order_id = {oid} AND "
                         f"{f.sql_on('fi.' + col)})")
        elif alias == "p" and m.root != "payments":
            oid = "r.order_id" if m.root == "reviews" else "o.order_id"
            where.append(f"EXISTS (SELECT 1 FROM mart.fct_payments AS fp WHERE fp.order_id = {oid} AND "
                         f"{f.sql_on('fp.' + col)})")
        else:
            need(alias)
            where.append(f.sql_on(f"{alias}.{col}"))
    sel = []
    group = ""
    order = ""
    if dim:
        expr, alias = DIMS[dim]
        expr = expr.format(t=t)
        if alias:
            need(alias)
        sel.append(f"{expr} AS {dim}")
        group = "GROUP BY 1"
        if top:
            order = f"ORDER BY 2 {'ASC' if asc else 'DESC'} LIMIT {top}"
        elif order_by_dim or dim in ("month", "quarter", "year", "day"):
            order = "ORDER BY 1"
    sel.append(f"{m.expr} AS {metric}")
    sql = f"SELECT {', '.join(sel)}\nFROM {' '.join(frm[:1])}" + "".join(f"\n{j}" for j in frm[1:])
    if where:
        sql += "\nWHERE " + "\n  AND ".join(where)
    if group:
        sql += f"\n{group}"
    if order:
        sql += f"\n{order}"
    slots = {"metric": metric}
    if periods:
        slots["period"] = [p.slot for p in periods] if len(periods) > 1 else periods[0].slot
    if filters:
        slots["filters"] = [f.slot for f in filters]
    if dim:
        slots["dimension"] = dim
    if top:
        slots["sort"] = "asc" if asc else "desc"
        slots["limit"] = top
    return sql, slots
