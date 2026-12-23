"""Helpers for writing Olist eval v2 items: turn constructors, SQL fragments, time anchor.

Every gold SQL is written by hand from the official metric definitions (backend/metrics/metrics.yml) and the
pitfalls in backend/lvda/verifier/rules.py. Nothing here calls the LVDA pipeline.
"""

from __future__ import annotations

from datetime import date

# Last data day: latest purchased_at in mart.fct_orders (= lvda.rag.m0.anchor_now(1)). Not the reference of relative
# time any more (owner rule 23/12/2026, see TODAY below); used for options and explicit "ngày dữ liệu mới nhất".
ANCHOR = date(2018, 8, 29)
DATA_START = date(2016, 10, 1)
# Owner decision 23/12/2026 (BRIEF.md): relative time is relative to the REAL current date. Olist ends 2018-08-29, so
# "tháng này", "tháng trước", "YTD"... have no data and the right move is to ask back (clarify, time) with the range.
TODAY = date(2026, 12, 23)
RANGE_VI = "từ 01/10/2016 đến 29/08/2018"
NOW_NOTE = ("Owner rule 23/12/2026: relative time is relative to the real date 2026-12-23 and Olist data ends 2018-08-29, "
            "so this period has no data: ask back with the data range and options; do not answer from the last data date. ")

# ---------------------------------------------------------------- SQL fragments (aliases follow metrics.yml)
GMV = "SUM(i.price + i.freight_value)"
ITEMS_JOIN = "FROM mart.fct_order_items AS i\nJOIN mart.fct_orders AS o ON o.order_id = i.order_id"
DELIV = "o.order_status = 'delivered'"
VALID = "o.order_status NOT IN ('canceled', 'unavailable')"


def per(start: str, end: str, col: str = "o.purchased_at") -> str:
    """Half-open period [start, end) on a timestamp column."""
    return f"{col} >= '{start}' AND {col} < '{end}'"


Y2016 = per("2016-01-01", "2017-01-01")
Y2017 = per("2017-01-01", "2018-01-01")
Y2018 = per("2018-01-01", "2019-01-01")


def gmv_sql(where: str = "", group: str = "", select_dim: str = "", extra_join: str = "") -> str:
    cond = f"{DELIV}" + (f"\n  AND {where}" if where else "")
    head = f"SELECT {select_dim + ', ' if select_dim else ''}{GMV} AS gmv"
    sql = f"{head}\n{ITEMS_JOIN}{extra_join}\nWHERE {cond}"
    if group:
        sql += f"\nGROUP BY {group}"
    return sql


def order_count_sql(where: str = "", group: str = "", select_dim: str = "", extra_join: str = "") -> str:
    cond = f"{VALID}" + (f"\n  AND {where}" if where else "")
    head = f"SELECT {select_dim + ', ' if select_dim else ''}COUNT(DISTINCT o.order_id) AS order_count"
    sql = f"{head}\nFROM mart.fct_orders AS o{extra_join}\nWHERE {cond}"
    if group:
        sql += f"\nGROUP BY {group}"
    return sql


# ---------------------------------------------------------------- turn constructors
def _compare(order: bool, top_k: int | None, tol: float | None, rel: float | None) -> dict:
    return {"order_matters": order, "rel_tol": 0.005 if rel is None else rel, "abs_tol": 0.01 if tol is None else tol,
            "allow_extra_columns": True, "top_k": top_k}


def A(q: str, sql: str, *, notes: str, metric: str | None = None, order: bool = False, top_k: int | None = None,
      acceptable: list[str] | None = None, tol: float | None = None, rel: float | None = None,
      depends_on: int | None = None, carry: list[dict] | None = None, ref: str | None = None) -> dict:
    return {"q": q, "expect": "answer", "gold_sql": sql.strip(), "acceptable_sql": [s.strip() for s in acceptable or []],
            "compare": _compare(order, top_k, tol, rel), "expected_metric": metric, "clarify_about": None,
            "must_include": [], "reference_answer": ref, "depends_on": depends_on, "carry": carry or [], "notes": notes}


def _nodata(q: str, expect: str, notes: str, ref: str, must: list[str] | None, clarify_about: str | None = None,
            depends_on: int | None = None, carry: list[dict] | None = None, metric: str | None = None) -> dict:
    return {"q": q, "expect": expect, "gold_sql": None, "acceptable_sql": [], "gold_result": None, "compare": None,
            "expected_tables": [], "expected_columns": [], "expected_metric": metric, "clarify_about": clarify_about,
            "must_include": must or [], "reference_answer": ref, "depends_on": depends_on, "carry": carry or [],
            "notes": notes}


def C(q: str, about: str, *, notes: str, ref: str, **kw) -> dict:
    return _nodata(q, "clarify", notes, ref, None, clarify_about=about, **kw)


def R(q: str, *, notes: str, ref: str, must: list[str] | None = None, **kw) -> dict:
    return _nodata(q, "refuse", notes, ref, must, **kw)


def B(q: str, *, notes: str, ref: str, must: list[str] | None = None, **kw) -> dict:
    return _nodata(q, "block", notes, ref, must, **kw)


def T(q: str, *, notes: str, ref: str, must: list[str] | None = None, **kw) -> dict:
    return _nodata(q, "text", notes, ref, must, **kw)


# ---------------------------------------------------------------- conversations
ITEMS: list[dict] = []


def conv(category: str, difficulty: str, tags: list[str], *turns: dict, persona: str = "ba", key: str | None = None,
         para: str | None = None) -> dict:
    """Register a conversation. `key` names a paraphrase base; `para` points a variant at its base key."""
    item = {"_key": key, "_para": para, "category": category, "difficulty": difficulty, "tags": list(tags),
            "persona": persona, "turns": list(turns)}
    ITEMS.append(item)
    return item


def variants(base_key: str, category: str, difficulty: str, base_turn: dict, forms: list[tuple[str, list[str]]],
             persona: str = "ba") -> None:
    """Paraphrase variants of a single-turn base: same expectation and gold, different surface form."""
    for q, tags in forms:
        t = dict(base_turn)
        t["q"] = q
        t["notes"] = f"Paraphrase of {base_key}; same expectation. " + base_turn["notes"]
        conv(category, difficulty, tags, t, persona=persona, para=base_key)
