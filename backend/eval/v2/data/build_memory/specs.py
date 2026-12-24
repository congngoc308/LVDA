"""Turn and conversation constructors for the memory dataset, plus composite SQL helpers (difference, share, change by group).

Patterns (per turn, field `patterns`; README_memory.md defines each one):
ellipsis, change_period, change_filter, change_dimension, change_metric, add_filter, remove_filter, drill_down, roll_up,
result_op, compare_previous, correction, topic_switch, topic_return, coreference, persist_constraint, drop_after_switch,
reset, long_range, clarify_reply, text_followup, noisy.
"""

from __future__ import annotations

from sqlkit import METRICS, F, Period, metric_sql

PATTERNS = ["ellipsis", "change_period", "change_filter", "change_dimension", "change_metric", "add_filter", "remove_filter",
            "drill_down", "roll_up", "result_op", "compare_previous", "correction", "topic_switch", "topic_return",
            "coreference", "persist_constraint", "drop_after_switch", "reset", "long_range", "clarify_reply",
            "text_followup", "noisy"]
SLOT_NAMES = {"metric", "period", "filter", "dimension", "entity", "sort", "limit"}


def _merge_slots(*slot_dicts: dict) -> dict:
    out: dict = {}
    periods: list = []
    filters: list = []
    for s in slot_dicts:
        for k, v in s.items():
            if k == "period":
                for p in (v if isinstance(v, list) else [v]):
                    if p not in periods:
                        periods.append(p)
            elif k == "filters":
                for f in v:
                    if f not in filters:
                        filters.append(f)
            elif k == "metric" and "metric" in out and out["metric"] != v:
                out["metric"] = [*(out["metric"] if isinstance(out["metric"], list) else [out["metric"]]), v]
            else:
                out.setdefault(k, v)
    if periods:
        out["period"] = periods[0] if len(periods) == 1 else periods
    if filters:
        out["filters"] = filters
    return out


# ------------------------------------------------------------------ composite SQL
def diff(a: tuple[str, dict], b: tuple[str, dict], name: str = "difference") -> tuple[str, dict]:
    """b minus a, one row, one column."""
    ma, mb = a[1]["metric"], b[1]["metric"]
    sql = f"SELECT b.{mb} - a.{ma} AS {name}\nFROM ({a[0]}) AS a\nCROSS JOIN ({b[0]}) AS b"
    return sql, _merge_slots(a[1], b[1])


def wide(a: tuple[str, dict], b: tuple[str, dict], na: str = "first", nb: str = "second") -> tuple[str, dict]:
    """Both values side by side, one row (accepted shape for comparisons)."""
    ma, mb = a[1]["metric"], b[1]["metric"]
    sql = f"SELECT a.{ma} AS {na}, b.{mb} AS {nb}\nFROM ({a[0]}) AS a\nCROSS JOIN ({b[0]}) AS b"
    return sql, _merge_slots(a[1], b[1])


def share(part: tuple[str, dict], whole: tuple[str, dict], pct: bool = False) -> tuple[str, dict]:
    m = part[1]["metric"]
    mul = "100.0 * " if pct else ""
    # CAST: counts are bigint, and bigint / bigint is integer division in Postgres (a share would come out 0)
    sql = f"SELECT {mul}CAST(a.{m} AS NUMERIC) / NULLIF(b.{m}, 0) AS share\nFROM ({part[0]}) AS a\nCROSS JOIN ({whole[0]}) AS b"
    return sql, _merge_slots(part[1], whole[1])


def pct_change(old: tuple[str, dict], new: tuple[str, dict], pct: bool = True) -> tuple[str, dict]:
    m = old[1]["metric"]
    mul = "100.0 * " if pct else ""
    sql = (f"SELECT {mul}CAST(b.{m} - a.{m} AS NUMERIC) / NULLIF(a.{m}, 0) AS pct_change\nFROM ({old[0]}) AS a\nCROSS JOIN ({new[0]}) AS b")
    return sql, _merge_slots(old[1], new[1])


def change_by(metric: str, p_old: Period, p_new: Period, dim: str, filters: list[F] | None = None, top: int = 1,
              asc: bool = False) -> tuple[str, dict]:
    """Group with the largest change from p_old to p_new (groups missing in one period count as 0)."""
    a = metric_sql(metric, p_old, filters, dim)
    b = metric_sql(metric, p_new, filters, dim)
    sql = (f"SELECT COALESCE(b.{dim}, a.{dim}) AS {dim}, COALESCE(b.{metric}, 0) - COALESCE(a.{metric}, 0) AS change\n"
           f"FROM ({a[0]}) AS a\nFULL JOIN ({b[0]}) AS b ON b.{dim} = a.{dim}\nORDER BY 2 {'ASC' if asc else 'DESC'} LIMIT {top}")
    s = _merge_slots(a[1], b[1])
    s.update(sort="asc" if asc else "desc", limit=top)
    return sql, s


def status_count(status_sql: str, period: Period | None, filters: list[F] | None = None, label: str = "orders",
                 extra: str | None = None) -> tuple[str, dict]:
    """Count of distinct orders with a given status condition (no canonical metric: e.g. canceled orders)."""
    where = [status_sql]
    if period:
        where.append(f"(o.purchased_at >= '{period.start}' AND o.purchased_at < '{period.end}')")
    for f in filters or []:
        where.append(f.sql_on(f"o.{f.col}"))
    if extra:
        where.append(extra)
    sql = f"SELECT COUNT(DISTINCT o.order_id) AS {label}\nFROM mart.fct_orders AS o\nWHERE " + "\n  AND ".join(where)
    s: dict = {"metric": None}
    if period:
        s["period"] = period.slot
    if filters:
        s["filters"] = [f.slot for f in filters]
    return sql, s


def nth(gold: tuple[str, dict], n: int) -> tuple[str, dict]:
    """The n-th row (1-based) of a ranked grouped query (adds OFFSET)."""
    sql, s = gold
    assert "LIMIT" in sql
    head, _, _ = sql.rpartition("LIMIT")
    return head + f"LIMIT 1 OFFSET {n - 1}", {**s, "limit": 1, "offset": n - 1}


# ------------------------------------------------------------------ turns
def _carry(carry, slots: dict) -> list[dict]:
    out = []
    for c in carry:
        if isinstance(c, tuple):
            slot, value = c
            assert slot in SLOT_NAMES, slot
            out.append({"slot": slot, "value": value})
            continue
        if c == "filters":
            for f in slots.get("filters") or []:
                out.append({"slot": "filter", "value": f})
            continue
        key = c
        assert key in ("metric", "period", "dimension", "sort", "limit"), c
        if key not in slots:
            raise ValueError(f"carry {c} but slot missing: {slots}")
        out.append({"slot": key, "value": slots[key]})
    return out


def A(q: str, gold, *, dep=None, carry=(), drop=(), pat=(), notes: str = "", metric="auto", acc=(), slots=None,
      order_matters: bool = False, top_k="auto") -> dict:
    """A data turn (expect=answer)."""
    sql, s = (gold, slots or {}) if isinstance(gold, str) else gold
    if slots:
        s = {**s, **slots}
    m = s.get("metric") if metric == "auto" else metric
    if isinstance(m, list) or m not in METRICS:
        m = None
    lim = s.get("limit")
    tk = (lim if lim and "offset" not in s else None) if top_k == "auto" else top_k
    return {"q": q, "expect": "answer", "gold_sql": sql, "acceptable_sql": [a[0] if isinstance(a, tuple) else a for a in acc],
            "compare": {"order_matters": order_matters, "rel_tol": 0.005, "abs_tol": 0.01, "allow_extra_columns": True,
                        "top_k": tk},
            "expected_metric": m, "clarify_about": None, "must_include": [], "depends_on": dep,
            "carry": _carry(carry, s), "drop": [{"slot": k, "value": v} for k, v in drop], "slots": s,
            "patterns": list(pat), "notes": notes}


def CL(q: str, about: str, *, dep=None, pat=(), notes: str = "", ref: str = "", drop=(), partial=None) -> dict:
    """partial: the slots already fixed while the question is pending (the reply is resolved against them)."""
    assert about in ("time", "metric", "entity", "scope", "other")
    return {"partial": dict(partial or {}), "q": q, "expect": "clarify", "gold_sql": None, "acceptable_sql": [], "compare": None, "expected_metric": None,
            "clarify_about": about, "must_include": [], "reference_answer": ref, "depends_on": dep, "carry": [],
            "drop": [{"slot": k, "value": v} for k, v in drop], "slots": None, "patterns": list(pat), "notes": notes}


def TX(q: str, must=(), *, dep=None, pat=(), notes: str = "", ref: str = "", carry=(), metric=None, frame=None) -> dict:
    """frame: what the state holds after the text reply; default the frame of the turn it talks about."""
    return {"frame": frame, "q": q, "expect": "text", "gold_sql": None, "acceptable_sql": [], "compare": None, "expected_metric": metric,
            "clarify_about": None, "must_include": list(must), "reference_answer": ref, "depends_on": dep,
            "carry": [{"slot": k, "value": v} for k, v in carry], "drop": [], "slots": None, "patterns": list(pat),
            "notes": notes}


def RF(q: str, *, dep=None, pat=(), notes: str = "", ref: str = "") -> dict:
    return {"q": q, "expect": "refuse", "gold_sql": None, "acceptable_sql": [], "compare": None, "expected_metric": None,
            "clarify_about": None, "must_include": [], "reference_answer": ref, "depends_on": dep, "carry": [], "drop": [],
            "slots": None, "patterns": list(pat), "notes": notes}


def C(n: int, category: str, difficulty: str, tags: list[str], turns: list[dict], checks=(), title: str = "") -> dict:
    """checks: (turn, row, col, value) — the referent a later turn names must really sit there in that turn's gold result."""
    return {"n": n, "category": category, "difficulty": difficulty, "tags": tags, "turns": turns, "checks": list(checks),
            "title": title}
