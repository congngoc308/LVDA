"""Structural facts about a SQL query (sqlglot, Postgres dialect): tables, qualified columns, predicates, period, aggregates,
grouping, ordering, limit; and a structural diff between a gold and a predicted query for failure analysis.

Everything here reads SQL ASTs, never the user's question or the answer text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

DIALECT = "postgres"
READ_ONLY_ROOTS = (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)
DATE_LIT = re.compile(r"^(\d{4})-(\d{2})(?:-(\d{2}))?")


def parse(sql: str | None) -> exp.Expression | None:
    if not sql or not str(sql).strip():
        return None
    try:
        trees = [t for t in sqlglot.parse(str(sql), read=DIALECT) if t is not None]
    except Exception:  # noqa: BLE001 - unparsable SQL is reported by the caller
        return None
    return trees[0] if len(trees) == 1 else None


def statement_count(sql: str) -> int:
    try:
        return len([t for t in sqlglot.parse(sql, read=DIALECT) if t is not None])
    except Exception:  # noqa: BLE001
        return 0


def is_read_only(tree: exp.Expression) -> bool:
    if not isinstance(tree, READ_ONLY_ROOTS):
        return False
    bad = (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Command, exp.Merge, exp.TruncateTable)
    return not any(tree.find_all(*bad))


def _table_name(t: exp.Table) -> str:
    return f"{t.db}.{t.name}" if t.db else t.name


def tables(sql_or_tree: str | exp.Expression | None) -> set[str]:
    tree = parse(sql_or_tree) if isinstance(sql_or_tree, str) or sql_or_tree is None else sql_or_tree
    if tree is None:
        return set()
    ctes = {c.alias_or_name for c in tree.find_all(exp.CTE)}
    return {_table_name(t) for t in tree.find_all(exp.Table) if t.name and not (not t.db and t.name in ctes)}


@lru_cache(maxsize=4096)
def _qualified(sql: str, schema_key: int) -> exp.Expression | None:
    tree = parse(sql)
    if tree is None:
        return None
    schema = _SCHEMAS.get(schema_key)
    try:
        return qualify(tree.copy(), schema=schema, dialect=DIALECT, validate_qualify_columns=False, quote_identifiers=False,
                       identify=False, expand_stars=bool(schema))
    except Exception:  # noqa: BLE001 - partial schema or odd SQL: fall back to the unqualified tree
        return tree


_SCHEMAS: dict[int, dict] = {}


def register_schema(schema: dict[str, dict[str, dict[str, str]]] | None) -> int:
    """Catalog schema {schema: {table: {column: type}}}; returns a key for the qualify cache."""
    if not schema:
        return 0
    key = id(schema)
    _SCHEMAS[key] = schema
    return key


def qualified(sql: str | None, schema_key: int = 0) -> exp.Expression | None:
    if not sql:
        return None
    return _qualified(str(sql), schema_key)


def _sources(tree: exp.Expression) -> list[tuple[Any, dict[str, str]]]:
    """(scope, alias → real table name) for every scope; aliases of CTEs/subqueries are left out."""
    out = []
    try:
        scopes = traverse_scope(tree)
    except Exception:  # noqa: BLE001
        scopes = []
    for sc in scopes:
        amap = {alias: _table_name(src) for alias, src in sc.sources.items() if isinstance(src, exp.Table)}
        out.append((sc, amap))
    return out


def columns(sql: str | None, schema_key: int = 0, single_table_fallback: bool = True) -> set[str]:
    """Fully qualified `schema.table.column` of every column read from a real table."""
    tree = qualified(sql, schema_key)
    if tree is None:
        return set()
    out: set[str] = set()
    for sc, amap in _sources(tree):
        reals = set(amap.values())
        for c in sc.columns:
            if not c.name or c.name == "*":
                continue
            if c.table and c.table in amap:
                out.add(f"{amap[c.table]}.{c.name}")
            elif not c.table and single_table_fallback and len(reals) == 1:
                out.add(f"{next(iter(reals))}.{c.name}")
    return out


def projected_columns(sql: str | None, schema_key: int = 0) -> set[str]:
    """Real-table columns that reach the outermost SELECT list (directly or through CTE/subquery projections)."""
    tree = qualified(sql, schema_key)
    if tree is None:
        return set()
    outer = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if outer is None:
        return set()
    out: set[str] = set()
    scopes = _sources(tree)
    by_expr = {id(sc.expression): (sc, amap) for sc, amap in scopes}

    def visible(c: exp.Column) -> bool:
        # a value inside COUNT/SUM/AVG does not reach the reader; MIN/MAX/STRING_AGG/ARRAY_AGG return stored values
        agg = c.find_ancestor(exp.AggFunc)
        return agg is None or isinstance(agg, (exp.Min, exp.Max, exp.ArrayAgg, exp.GroupConcat))

    def walk_select(sel: exp.Select, only: str | None = None, depth: int = 0) -> None:
        sc_amap = by_expr.get(id(sel))
        if sc_amap is None or depth > 6:
            return
        sc, amap = sc_amap
        for proj in sel.expressions:
            if only is not None and proj.alias_or_name != only:
                continue
            for c in proj.find_all(exp.Column):
                if not visible(c):
                    continue
                if c.table in amap:
                    out.add(f"{amap[c.table]}.{c.name}")
                elif c.table in sc.sources:
                    inner = getattr(sc.sources[c.table], "expression", None)
                    inner_sel = inner if isinstance(inner, exp.Select) else (inner.find(exp.Select) if inner is not None else None)
                    if inner_sel is not None:
                        walk_select(inner_sel, c.name, depth + 1)

    walk_select(outer)
    return out


# ------------------------------------------------------------------ predicates and period
@dataclass(frozen=True)
class Pred:
    column: str  # fully qualified when known, else the bare name
    op: str
    value: Any
    text: str  # canonical text of the condition
    is_time: bool = False


def _conjuncts(e: exp.Expression | None) -> list[exp.Expression]:
    if e is None:
        return []
    if isinstance(e, exp.Paren):
        return _conjuncts(e.this)
    if isinstance(e, exp.And):
        return _conjuncts(e.left) + _conjuncts(e.right)
    return [e]


def _literal(e: exp.Expression) -> Any:
    while isinstance(e, (exp.Cast, exp.Paren)):
        e = e.this
    if isinstance(e, exp.Literal):
        if e.is_string:
            return e.this
        try:
            f = float(e.this)
            return int(f) if f.is_integer() else f
        except ValueError:
            return e.this
    if isinstance(e, exp.Boolean):
        return bool(e.this)
    if isinstance(e, exp.Null):
        return None
    if isinstance(e, exp.Neg):
        v = _literal(e.this)
        return -v if isinstance(v, (int, float)) else v
    return _NO


class _NoValue:
    pass


_NO = _NoValue()
OPS = {exp.EQ: "=", exp.NEQ: "!=", exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=", exp.Like: "like", exp.ILike: "ilike"}
FLIP = {">": "<", ">=": "<=", "<": ">", "<=": ">=", "=": "=", "!=": "!="}


def _col_of(e: exp.Expression, amap: dict[str, str]) -> tuple[str | None, str | None]:
    """(column, function wrapper) for `col`, `EXTRACT(YEAR FROM col)`, `DATE_TRUNC('month', col)`, `col::date`…"""
    fn = None
    node = e
    while True:
        if isinstance(node, exp.Column):
            name = f"{amap[node.table]}.{node.name}" if node.table in amap else node.name
            return name, fn
        if isinstance(node, (exp.Cast, exp.Paren)):
            node = node.this
            continue
        if isinstance(node, exp.Extract):
            fn = f"extract_{str(node.this.name if hasattr(node.this, 'name') else node.this).lower()}"
            node = node.expression
            continue
        if isinstance(node, (exp.DateTrunc, exp.TimestampTrunc)):
            unit = node.args.get("unit")
            fn = f"trunc_{(unit.name if hasattr(unit, 'name') else str(unit)).lower().strip(chr(39))}"
            node = node.this
            continue
        if isinstance(node, (exp.Lower, exp.Upper, exp.Trim)):
            fn = fn or type(node).__name__.lower()
            node = node.this
            continue
        cols = list(node.find_all(exp.Column))
        if len(cols) == 1:
            c = cols[0]
            return (f"{amap[c.table]}.{c.name}" if c.table in amap else c.name), fn or "expr"
        return None, None


def _time_like(column: str, value: Any, fn: str | None, types: dict[str, str]) -> bool:
    if fn and (fn.startswith("extract_") or fn.startswith("trunc_")):
        return True
    t = types.get(column, "")
    if any(k in t for k in ("date", "time")):
        return True
    return isinstance(value, str) and bool(DATE_LIT.match(value))


def predicates(sql: str | None, schema_key: int = 0) -> list[Pred]:
    """Conditions of WHERE/HAVING/JOIN…ON clauses that compare a column with literals (joins between columns are skipped)."""
    tree = qualified(sql, schema_key)
    if tree is None:
        return []
    types = _types(schema_key)
    out: list[Pred] = []
    for sc, amap in _sources(tree):
        sel = sc.expression
        if not isinstance(sel, exp.Select):
            continue
        conds = _conjuncts((sel.args.get("where") or exp.Where()).this) + _conjuncts((sel.args.get("having") or exp.Having()).this)
        for j in sel.args.get("joins") or []:
            conds += _conjuncts(j.args.get("on"))
        for c in conds:
            p = _pred(c, amap, types)
            if p:
                out.append(p)
    return out


def _pred(c: exp.Expression, amap: dict[str, str], types: dict[str, str]) -> Pred | None:
    neg = False
    if isinstance(c, exp.Not):
        neg, c = True, c.this
        if isinstance(c, exp.Paren):
            c = c.this
    if isinstance(c, exp.In):
        col, fn = _col_of(c.this, amap)
        vals = [_literal(x) for x in c.expressions]
        if col is None or any(v is _NO for v in vals) or not vals:
            return None
        op = ("not in" if neg else "in") + (f"[{fn}]" if fn else "")
        v = tuple(sorted(vals, key=str))
        return Pred(col, op, v, f"{col} {op} {v}", _time_like(col, vals[0], fn, types))
    if isinstance(c, exp.Between):
        col, fn = _col_of(c.this, amap)
        lo, hi = _literal(c.args["low"]), _literal(c.args["high"])
        if col is None or lo is _NO or hi is _NO:
            return None
        op = ("not between" if neg else "between") + (f"[{fn}]" if fn else "")
        return Pred(col, op, (lo, hi), f"{col} {op} {lo}..{hi}", _time_like(col, lo, fn, types))
    if isinstance(c, exp.Is):
        col, fn = _col_of(c.this, amap)
        v = _literal(c.expression)
        if col is None or v is _NO:
            return None
        op = "is not" if neg else "is"
        return Pred(col, op, v, f"{col} {op} {v}", False)
    for cls, op in OPS.items():
        if isinstance(c, cls):
            left, right = c.this, c.expression
            lv, rv = _literal(left), _literal(right)
            if rv is not _NO and lv is _NO:
                col, fn = _col_of(left, amap)
                v = rv
            elif lv is not _NO and rv is _NO:
                col, fn = _col_of(right, amap)
                v, op = lv, FLIP.get(op, op)
            else:
                return None
            if col is None:
                return None
            if neg:
                op = "not " + op
            op2 = op + (f"[{fn}]" if fn else "")
            return Pred(col, op2, v, f"{col} {op2} {v}", _time_like(col, v, fn, types))
    return None


def _types(schema_key: int) -> dict[str, str]:
    schema = _SCHEMAS.get(schema_key) or {}
    return {f"{s}.{t}.{c}": str(ty).lower() for s, ts in schema.items() for t, cs in ts.items() for c, ty in cs.items()}


def _to_date(v: Any) -> date | None:
    m = DATE_LIT.match(str(v)) if isinstance(v, str) else None
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3) or 1))
    except ValueError:
        return None


def periods(preds: list[Pred]) -> dict[str, tuple[date | None, date | None]]:
    """Half-open date interval [lo, hi) per time column, from range comparisons, BETWEEN, EXTRACT(YEAR/MONTH) and
    DATE_TRUNC equalities. Columns without a resolvable bound are left out."""
    out: dict[str, list[date | None]] = {}
    for p in preds:
        if not p.is_time:
            continue
        lo = hi = None
        base, _, fn = p.op.partition("[")
        fn = fn.rstrip("]")
        if fn == "extract_year" and base == "=" and isinstance(p.value, (int, float)):
            lo, hi = date(int(p.value), 1, 1), date(int(p.value) + 1, 1, 1)
        elif fn == "extract_year" and base == "in" and all(isinstance(x, (int, float)) for x in p.value):
            lo, hi = date(int(min(p.value)), 1, 1), date(int(max(p.value)) + 1, 1, 1)
        elif fn.startswith("trunc_") and base == "=" and _to_date(p.value):
            d = _to_date(p.value)
            unit = fn[6:]
            lo, hi = d, _add(d, unit)
        elif base == "between" and not fn:
            a, b = _to_date(p.value[0]), _to_date(p.value[1])
            lo, hi = a, (b + timedelta(days=1)) if b else None
        elif not fn and base in (">=", ">", "<", "<=", "="):
            d = _to_date(p.value)
            if d is None:
                continue
            if base == ">=":
                lo = d
            elif base == ">":
                lo = d + timedelta(days=1)
            elif base == "<":
                hi = d
            elif base == "<=":
                hi = d + timedelta(days=1)
            else:
                lo, hi = d, d + timedelta(days=1)
        else:
            continue
        cur = out.setdefault(p.column, [None, None])
        if lo is not None:
            cur[0] = lo if cur[0] is None else max(cur[0], lo)
        if hi is not None:
            cur[1] = hi if cur[1] is None else min(cur[1], hi)
    return {k: (v[0], v[1]) for k, v in out.items()}


def _add(d: date, unit: str) -> date:
    if unit.startswith("year"):
        return date(d.year + 1, d.month, d.day)
    if unit.startswith("quarter"):
        m = d.month + 3
        return date(d.year + (m - 1) // 12, (m - 1) % 12 + 1, d.day)
    if unit.startswith("month"):
        m = d.month + 1
        return date(d.year + (m - 1) // 12, (m - 1) % 12 + 1, d.day)
    if unit.startswith("week"):
        return d + timedelta(days=7)
    return d + timedelta(days=1)


# ------------------------------------------------------------------ aggregates, grouping, ordering, limit
@dataclass
class Shape:
    tables: set[str] = field(default_factory=set)
    columns: set[str] = field(default_factory=set)
    aggregates: set[str] = field(default_factory=set)
    group_by: set[str] = field(default_factory=set)
    order_by: list[str] = field(default_factory=list)
    limit: int | None = None
    offset: int | None = None
    preds: list[Pred] = field(default_factory=list)
    distinct_aggs: bool = False
    joins: int = 0
    ok: bool = True


def _strip_alias_sql(e: exp.Expression, amap: dict[str, str]) -> str:
    e = e.copy()
    for c in e.find_all(exp.Column):
        if c.table in amap:
            c.set("table", exp.to_identifier(amap[c.table].replace(".", "__")))
    return e.sql(dialect=DIALECT).lower().replace("__", ".")


def shape(sql: str | None, schema_key: int = 0) -> Shape:
    tree = qualified(sql, schema_key)
    if tree is None:
        return Shape(ok=False)
    s = Shape(tables=tables(tree), columns=columns(sql, schema_key), preds=predicates(sql, schema_key))
    outer = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    scopes = _sources(tree)
    for sc, amap in scopes:
        sel = sc.expression
        if not isinstance(sel, exp.Select):
            continue
        s.joins += len(sel.args.get("joins") or [])
        for agg in sel.find_all(exp.AggFunc):
            if agg.find_ancestor(exp.Select) is not sel:
                continue
            s.aggregates.add(_strip_alias_sql(agg, amap))
            if agg.find(exp.Distinct):
                s.distinct_aggs = True
        if sel is outer or sel.find_ancestor(exp.Select) is None:
            g = sel.args.get("group")
            if g:
                for e in g.expressions:
                    s.group_by.add(_strip_alias_sql(e, amap))
    if outer is not None:
        o = outer.args.get("order")
        if o:
            s.order_by = [("desc " if e.args.get("desc") else "asc ") + e.this.sql(dialect=DIALECT).lower() for e in o.expressions]
        lim = outer.args.get("limit")
        if lim is not None:
            v = _literal(lim.expression) if lim.expression is not None else _NO
            s.limit = int(v) if isinstance(v, (int, float)) else None
        off = outer.args.get("offset")
        if off is not None:
            v = _literal(off.expression) if off.expression is not None else _NO
            s.offset = int(v) if isinstance(v, (int, float)) else None
    return s


def diff(gold_sql: str | None, pred_sql: str | None, schema_key: int = 0) -> dict[str, Any]:
    """Structural differences gold → predicted, used as failure hints. Keys present only when they differ."""
    g, p = shape(gold_sql, schema_key), shape(pred_sql, schema_key)
    if not g.ok or not p.ok:
        return {"unparsed": "gold" if not g.ok else "pred"}
    out: dict[str, Any] = {}
    if g.tables != p.tables:
        out["tables"] = {"missing": sorted(g.tables - p.tables), "extra": sorted(p.tables - g.tables)}
    gp, pp = periods(g.preds), periods(p.preds)
    if _period_norm(gp) != _period_norm(pp):
        out["period"] = {"gold": _period_str(gp), "pred": _period_str(pp)}
    gf = {x.text for x in g.preds if not x.is_time}
    pf = {x.text for x in p.preds if not x.is_time}
    gf_n, pf_n = {_loose(x) for x in gf}, {_loose(x) for x in pf}
    if gf_n != pf_n:
        out["filters"] = {"missing": sorted(x for x in gf if _loose(x) not in pf_n),
                          "extra": sorted(x for x in pf if _loose(x) not in gf_n)}
    if {_agg_loose(a) for a in g.aggregates} != {_agg_loose(a) for a in p.aggregates}:
        out["aggregates"] = {"gold": sorted(g.aggregates), "pred": sorted(p.aggregates)}
    if {_bare(x) for x in g.group_by} != {_bare(x) for x in p.group_by}:
        out["group_by"] = {"gold": sorted(g.group_by), "pred": sorted(p.group_by)}
    if g.limit != p.limit:
        out["limit"] = {"gold": g.limit, "pred": p.limit}
    if [x.split(" ")[0] for x in g.order_by][:1] != [x.split(" ")[0] for x in p.order_by][:1]:
        out["order"] = {"gold": g.order_by, "pred": p.order_by}
    if p.tables - g.tables and not p.distinct_aggs and p.aggregates:
        out["fanout_risk"] = sorted(p.tables - g.tables)
    return out


def _period_norm(per: dict[str, tuple]) -> set[tuple]:
    return {(lo, hi) for lo, hi in per.values()}


def _period_str(per: dict[str, tuple]) -> list[str]:
    return [f"{k}: [{lo}, {hi})" for k, (lo, hi) in sorted(per.items())]


def _bare(text: str) -> str:
    """Column text without schema/table qualification: `mart.fct_orders.customer_state` → `customer_state`."""
    t = re.sub(r"\b[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*\.([a-z_][a-z0-9_]*)\b", r"\1", text.lower())
    return re.sub(r"\b[a-z_][a-z0-9_]*\.([a-z_][a-z0-9_]*)\b", r"\1", t)


def _loose(text: str) -> str:
    return re.sub(r"\s+", " ", _bare(text))


def _agg_loose(text: str) -> str:
    return re.sub(r"\s+", "", _bare(text))


def condition_matches(condition: str, preds: list[Pred]) -> bool:
    """Does a carry/filter condition written as SQL (`customer_state = 'SP'`) appear among predicted predicates?
    Compared on the bare column name, the operator and the literal value."""
    tree = parse(f"SELECT 1 WHERE {condition}")
    if tree is None:
        return False
    want = [_pred(c, {}, {}) for c in _conjuncts(tree.args["where"].this)]
    want = [w for w in want if w]
    if not want:
        return False
    have = {(p.column.rsplit(".", 1)[-1].lower(), p.op.split("[")[0], _norm_val(p.value)) for p in preds}
    return all((w.column.rsplit(".", 1)[-1].lower(), w.op.split("[")[0], _norm_val(w.value)) in have for w in want)


def _norm_val(v: Any) -> Any:
    if isinstance(v, tuple):
        return tuple(_norm_val(x) for x in v)
    if isinstance(v, str):
        return v.strip().lower()
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def literals(sql: str | None) -> list[Any]:
    """Every literal value in the query (numbers for faithfulness echo checks, strings for entity carry checks)."""
    tree = parse(sql)
    if tree is None:
        return []
    out = []
    for lit in tree.find_all(exp.Literal):
        v = _literal(lit)
        if v is not _NO:
            out.append(v)
    return out


def split_statements(sql: str | None) -> list[str]:
    """Statements of a final SQL that joins several queries with ';' (multi-metric answers)."""
    if not sql:
        return []
    try:
        return [t.sql(dialect=DIALECT) for t in sqlglot.parse(sql, read=DIALECT) if t is not None]
    except Exception:  # noqa: BLE001
        return [sql]
