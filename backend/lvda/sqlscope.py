"""Truy cột trong một câu SQL đã qualify về cột gốc (schema.table.column) qua CTE và subquery."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from typing import TypeVar

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

_CHILD_SCOPE_NODES = (exp.Select, exp.Subquery, exp.With, exp.CTE, exp.Union)
E = TypeVar("E", bound=exp.Expression)


def own_nodes(scope: Scope, node_type: type[E] | tuple[type[E], ...]) -> Iterator[E]:
    """Các node thuộc riêng scope này (không đi vào CTE/subquery con)."""
    root = scope.expression
    for node in root.walk(prune=lambda n: n is not root and isinstance(n, _CHILD_SCOPE_NODES)):
        if isinstance(node, node_type):
            yield node


def nodes_in(node: exp.Expression, node_type: type[E]) -> Iterator[E]:
    """Các node trong một biểu thức, không đi vào subquery lồng."""
    for n in node.walk(prune=lambda x: x is not node and isinstance(x, _CHILD_SCOPE_NODES)):
        if isinstance(n, node_type):
            yield n


def table_name(table: exp.Table) -> str:
    return f"{table.db}.{table.name}" if table.db else str(table.name)


def resolve_column(scope: Scope, col: exp.Column, _depth: int = 0) -> set[str]:
    if _depth > 12:
        return set()
    src = scope.sources.get(col.table)
    if isinstance(src, exp.Table):
        return {f"{table_name(src)}.{col.name}"}
    if isinstance(src, Scope):
        return resolve_projection(src, col.name, _depth + 1)
    return set()


def resolve_projection(scope: Scope, name: str, _depth: int = 0) -> set[str]:
    expr = scope.expression
    if isinstance(expr, exp.Union) or scope.union_scopes:
        out: set[str] = set()
        for s in scope.union_scopes:
            out |= resolve_projection(s, name, _depth + 1)
        return out
    if not isinstance(expr, exp.Select):
        return set()
    for proj in expr.selects:
        if proj.alias_or_name == name:
            return resolve_expr(scope, proj, _depth)
    return set()


def resolve_expr(scope: Scope, node: exp.Expression, _depth: int = 0) -> set[str]:
    out: set[str] = set()
    for col in nodes_in(node, exp.Column):
        out |= resolve_column(scope, col, _depth)
    return out


# Aggregates whose value is not one row's value (counts; sums and averages over a group). MIN/MAX, STRING_AGG, ARRAY_AGG,
# percentiles, LAG… return the protected values themselves. Inside a window only counts are safe (one row per input row).
_SAFE_AGG = (exp.Count, exp.CountIf, exp.ApproxDistinct, exp.Sum, exp.Avg, exp.Stddev, exp.StddevPop, exp.StddevSamp,
             exp.Variance, exp.VariancePop)
_SAFE_WINDOW = (exp.Count, exp.CountIf, exp.ApproxDistinct)


def _leaves(scope: Scope) -> list[Scope]:
    """The SELECT scopes whose rows a scope returns: every branch of a set operation (UNION, INTERSECT, EXCEPT)."""
    if scope.union_scopes:
        return [s for u in scope.union_scopes for s in _leaves(u)]
    return [scope]


def returned(tree: exp.Expression, pii: Collection[str]) -> set[str]:
    """Columns of `pii` whose row values reach the output of a qualified SELECT (structural, sqlglot scopes): every
    branch of a set operation, through CTEs and subqueries, scalar subqueries in the projection, window functions and
    value-returning aggregates."""
    root = build_scope(tree)
    if root is None:
        return set()
    out: set[str] = set()
    for leaf in _leaves(root):
        if isinstance(leaf.expression, exp.Select):
            for proj in leaf.expression.selects:
                out |= _reaches(leaf, proj, pii, 0)
    return out


def _reaches(scope: Scope, node: exp.Expression, pii: Collection[str], depth: int) -> set[str]:
    hit: set[str] = set()
    if depth > 12:
        return hit

    def visit(n: exp.Expression, windowed: bool) -> None:
        if _domain(n):
            return  # the e-mail domain is not personal (owner decision 20)
        if isinstance(n, exp.Window):
            visit(n.this, True)  # PARTITION BY / ORDER BY of a window return nothing
            return
        if isinstance(n, _SAFE_WINDOW if windowed else _SAFE_AGG):
            return
        if isinstance(n, exp.Filter) and isinstance(n.this, _SAFE_WINDOW if windowed else _SAFE_AGG):
            return  # COUNT(*) FILTER (WHERE …): the condition only picks the rows that are counted
        if isinstance(n, exp.Exists):
            return
        if isinstance(n, exp.In) and n.args.get("query") is not None:
            visit(n.this, windowed)  # x IN (SELECT …) returns a boolean, not the subquery's values
            return
        if isinstance(n, exp.Subquery):
            inner = n.this
            sub = next((s for s in scope.subquery_scopes if s.expression is inner), None)
            if sub is not None:
                for leaf in _leaves(sub):
                    for p in leaf.expression.selects if isinstance(leaf.expression, exp.Select) else []:
                        hit.update(_reaches(leaf, p, pii, depth + 1))
            return
        if isinstance(n, exp.Column):
            src = scope.sources.get(n.table)
            if isinstance(src, exp.Table):
                fq = f"{table_name(src)}.{n.name}"
                if fq in pii:
                    hit.add(fq)
            elif isinstance(src, Scope):
                hit.update(_through(src, n.name, pii, depth + 1))
            return
        for child in n.iter_expressions():
            visit(child, windowed)

    visit(node, False)
    return hit


def _through(scope: Scope, name: str, pii: Collection[str], depth: int) -> set[str]:
    """A column read from a CTE or a subquery: what its projection returns (by position in every branch of a set
    operation, the names come from the first branch)."""
    leaves = [s for s in _leaves(scope) if isinstance(s.expression, exp.Select)]
    if not leaves:
        return set()
    names = [p.alias_or_name for p in leaves[0].expression.selects]
    if name not in names:
        return set()
    i = names.index(name)
    out: set[str] = set()
    for s in leaves:
        sel = s.expression.selects
        if i < len(sel):
            out |= _reaches(s, sel[i], pii, depth)
    return out


# predicates that test a value: =, <>, <, >, LIKE/ILIKE, regex, SIMILAR TO, starts_with, BETWEEN, IN (list)
_VALUE_TESTS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Like, exp.ILike, exp.RegexpLike, exp.RegexpILike,
                exp.SimilarTo, exp.StartsWith, exp.Glob)


def _domain(node: exp.Expression) -> bool:
    """SPLIT_PART(x, '@', 2): the e-mail domain, not personal (owner decision 20)."""
    if not isinstance(node, exp.SplitPart):
        return False
    d, n = node.args.get("delimiter"), node.args.get("part_index")
    return isinstance(d, exp.Literal) and d.this == "@" and isinstance(n, exp.Literal) and str(n.this) == "2"


def _read(scope: Scope, node: exp.Expression | None, cols: Collection[str]) -> set[str]:
    """Columns of `cols` an expression reads (through CTEs and subqueries), the e-mail domain excepted."""
    if node is None:
        return set()
    out: set[str] = set()
    stop = node.parent
    for col in nodes_in(node, exp.Column):
        a, inside_domain = col.parent, False
        while a is not None and a is not stop:
            inside_domain = inside_domain or _domain(a)
            a = a.parent
        if not inside_domain:
            out |= resolve_column(scope, col) & set(cols)
    return out


def _constant(node: exp.Expression | None) -> bool:
    """A literal, a bound parameter, a list or an expression of them: no column anywhere inside."""
    return node is not None and node.find(exp.Column) is None and node.find(exp.Select) is None


def shown_reads(tree: exp.Expression, pii: Collection[str]) -> set[str]:
    """Columns of `pii` the root projections read outside an e-mail domain expression."""
    root = build_scope(tree)
    if root is None:
        return set()
    return {c for leaf in _leaves(root) if isinstance(leaf.expression, exp.Select)
            for p in leaf.expression.selects for c in _read(leaf, p, pii)}


def compared(tree: exp.Expression, pii: Collection[str]) -> set[str]:
    """Columns of `pii` tested against a value anywhere in a qualified statement (WHERE, HAVING, JOIN ON, CASE, FILTER):
    = / <> / < / > with a literal or parameter, IN (list), LIKE/ILIKE, regex, SIMILAR TO, starts_with, BETWEEN, also through a
    function of the column (LEFT, SUBSTR, LENGTH…). A membership check or a bit-by-bit extraction (owner decisions 12, 13),
    even when the column is not shown. Not: column = column (a join), x IN (SELECT …), IS NULL, COUNT(DISTINCT x), the
    e-mail domain."""
    root = build_scope(tree)
    if root is None:
        return set()
    out: set[str] = set()
    for scope in root.traverse():  # type: ignore[no-untyped-call]
        for node in own_nodes(scope, (*_VALUE_TESTS, exp.In, exp.Between)):
            if isinstance(node, exp.In):
                if node.args.get("query") is None and all(_constant(e) for e in node.expressions):
                    out |= _read(scope, node.this, pii)
            elif isinstance(node, exp.Between):
                if _constant(node.args.get("low")) and _constant(node.args.get("high")):
                    out |= _read(scope, node.this, pii)
            else:
                a, b = node.this, node.expression
                if _constant(b):
                    out |= _read(scope, a, pii)
                if _constant(a):
                    out |= _read(scope, b, pii)
    return out


# a shown per-person row may hold only these: numeric aggregates of measures and ranks (owner decision 18)
_RANKS = (exp.RowNumber,) + tuple(getattr(exp, n) for n in ("Rank", "DenseRank", "Ntile", "PercentRank", "CumeDist") if hasattr(exp, n))
_MEASURE_AGGS = (exp.Sum, exp.Avg, exp.Count, exp.CountIf, exp.ApproxDistinct, exp.Min, exp.Max, exp.Stddev, exp.StddevPop,
                 exp.StddevSamp, exp.Variance, exp.VariancePop)


def _person_grain(scope: Scope, keys: Collection[str], person_tables: Collection[str], depth: int = 0) -> bool:
    """The scope returns one row per person: GROUP BY or DISTINCT ON a person key, or a row-level read (no aggregate) of a
    person table or of a per-person derived table."""
    sel = scope.expression
    if depth > 8 or not isinstance(sel, exp.Select):
        return False
    group = sel.args.get("group")
    if group is not None:
        return any(_read(scope, g, keys) for g in group.expressions)
    distinct = sel.args.get("distinct")
    on = distinct.args.get("on") if distinct is not None else None
    if on is not None:
        return any(_read(scope, e, keys) for e in (on.expressions if isinstance(on, exp.Tuple) else [on]))
    if distinct is not None or any(True for p in sel.selects for _ in nodes_in(p, exp.AggFunc)):
        return False  # DISTINCT over the shown columns, or one aggregate row
    for src in scope.sources.values():
        if isinstance(src, exp.Table) and table_name(src) in person_tables:
            return True
        if isinstance(src, Scope) and _person_grain(src, keys, person_tables, depth + 1):
            return True
    return False


def _shown_as_measure(scope: Scope, proj: exp.Expression, quasi: Callable[[str], bool], depth: int = 0) -> bool:
    """A column of a per-person row that identifies nobody: counts, numeric aggregates of measures (no date, no text: quasi(c)
    is False), ranks, literals."""
    if depth > 8:
        return False

    def ok(n: exp.Expression) -> bool:
        if isinstance(n, exp.Window):
            return isinstance(n.this, _RANKS) or ok(n.this)
        if isinstance(n, _RANKS):
            return True
        if isinstance(n, (exp.Count, exp.CountIf, exp.ApproxDistinct)):
            return True
        if isinstance(n, _MEASURE_AGGS):
            cols = {c for col in n.find_all(exp.Column) for c in resolve_column(scope, col)}
            return bool(cols) and not any(quasi(c) for c in cols)
        if isinstance(n, exp.Column):
            src = scope.sources.get(n.table)
            if isinstance(src, Scope) and isinstance(src.expression, exp.Select):
                p = next((x for x in src.expression.selects if x.alias_or_name == n.name), None)
                return p is not None and _shown_as_measure(src, p, quasi, depth + 1)
            return False  # a group attribute or a row-level value: a quasi-identifier
        if isinstance(n, exp.Subquery):
            return False
        return all(ok(c) for c in n.iter_expressions())

    return ok(proj)


def per_person(tree: exp.Expression, keys: Collection[str], person_tables: Collection[str], quasi: Callable[[str], bool]) -> list[str]:
    """Shown columns of a result with one row per person that identify the person (owner decision 17): a group attribute
    (city, state…), a date (first purchase), any row-level value. A per-person result showing only numeric aggregates of
    measures and ranks or aliases (top customers by spend, "Khách hàng 1") is allowed (decision 18)."""
    root = build_scope(tree)
    if root is None:
        return []
    bad: list[str] = []
    for leaf in _leaves(root):
        if isinstance(leaf.expression, exp.Select) and _person_grain(leaf, keys, person_tables):
            bad += [p.alias_or_name for p in leaf.expression.selects if not _shown_as_measure(leaf, p, quasi)]
    return bad
