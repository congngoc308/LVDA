"""Truy cột trong một câu SQL đã qualify về cột gốc (schema.table.column) qua CTE và subquery."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from typing import TypeVar

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

_CHILD_SCOPE_NODES = (exp.Select, exp.Subquery, exp.With, exp.CTE, exp.Union)
E = TypeVar("E", bound=exp.Expression)


def own_nodes(scope: Scope, node_type: type[E]) -> Iterator[E]:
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
