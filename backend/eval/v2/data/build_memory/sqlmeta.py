"""Read-only execution of gold SQL and schema-linking metadata (tables/columns) derived with sqlglot."""

from __future__ import annotations

import os
import re
from datetime import date, datetime
from decimal import Decimal

import psycopg
import sqlglot
from sqlglot import exp

READER_DSN = os.getenv("LVDA_READER_DSN", "postgresql://lvda_reader:lvda_reader@localhost:5460/lvda")
MAX_ROWS = 200
READONLY_ROOTS = (exp.Select, exp.Union, exp.Intersect, exp.Except)


def _val(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def run(sql: str, timeout_ms: int = 30000) -> dict:
    """Execute with the read-only role inside a read-only transaction; full row count, first MAX_ROWS rows kept."""
    assert_readonly(sql)
    with psycopg.connect(READER_DSN, autocommit=False, connect_timeout=10) as conn:
        conn.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
        conn.execute("SET LOCAL default_transaction_read_only = on")
        cur = conn.execute(sql)
        cols = [d.name for d in cur.description]
        rows = cur.fetchall()
        conn.rollback()
    return {"columns": cols, "rows": [[_val(x) for x in r] for r in rows[:MAX_ROWS]], "row_count": len(rows)}


def assert_readonly(sql: str) -> None:
    trees = sqlglot.parse(sql, read="postgres")
    if len(trees) != 1 or trees[0] is None:
        raise ValueError("gold SQL must be exactly one statement")
    t = trees[0]
    if not isinstance(t, READONLY_ROOTS):
        raise ValueError(f"gold SQL is not a SELECT: {type(t).__name__}")
    for node in t.walk():
        if isinstance(node, (exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop, exp.Alter, exp.Command)):
            raise ValueError(f"non read-only node {type(node).__name__}")


def tables_and_columns(sql: str) -> tuple[list[str], list[str], list[str]]:
    """(expected_tables, expected_columns, unqualified) fully qualified (schema.table[.column]).

    Columns are resolved through the table aliases of their own SELECT scope and the enclosing scopes. A column whose
    qualifier is a derived table / CTE (e.g. a.gmv over a subquery) is not a warehouse column and is skipped; a bare
    column name that is an output alias of some SELECT (ORDER BY 2, ORDER BY gmv) is skipped as well. Anything else left
    unqualified is reported so the validator can reject it."""
    tree = sqlglot.parse_one(sql, read="postgres")
    ctes = {c.alias_or_name for c in tree.find_all(exp.CTE)}
    tables: list[str] = []
    for t in tree.find_all(exp.Table):
        if t.name in ctes or not t.db:
            continue
        tables.append(f"{t.db}.{t.name}")
    tables = sorted(set(tables))
    output_aliases = {a.alias for a in tree.find_all(exp.Alias)}
    columns: set[str] = set()
    unqualified: list[str] = []
    for col in tree.find_all(exp.Column):
        name = col.name
        if not name or isinstance(col.this, exp.Star):
            continue
        q = col.table
        scope_map = _alias_map(col)
        if q:
            if q in scope_map:
                columns.add(f"{scope_map[q]}.{name}")
            # qualifier that is a subquery alias: derived value, not a warehouse column
        elif name in output_aliases:
            continue
        else:
            unqualified.append(name)
    return tables, sorted(columns), unqualified


def _alias_map(node: exp.Expression) -> dict[str, str]:
    """alias -> schema.table for every SELECT scope enclosing the node (inner scopes win)."""
    out: dict[str, str] = {}
    scopes = []
    p = node
    while p is not None:
        if isinstance(p, exp.Select):
            scopes.append(p)
        p = p.parent
    for sel in reversed(scopes):
        for t in sel.find_all(exp.Table):
            # only tables that belong to this select's own FROM/JOIN (not nested subqueries)
            if t.find_ancestor(exp.Select) is not sel or not t.db:
                continue
            out[t.alias_or_name] = f"{t.db}.{t.name}"
    return out


def last_number_series(result: dict) -> list:
    return [r[-1] for r in result["rows"]]


_LIMIT = re.compile(r"LIMIT\s+(\d+)(?:\s+OFFSET\s+(\d+))?\s*$", re.I)


def tie_free(sql: str) -> tuple[bool, str]:
    """For a ranked query ending with LIMIT n [OFFSET k]: the boundary rows must not tie on the ranking value."""
    m = _LIMIT.search(sql)
    if not m:
        return True, ""
    n, k = int(m.group(1)), int(m.group(2) or 0)
    wide = sql[:m.start()] + f"LIMIT {n + k + 1}"
    res = run(wide)
    vals = [r[-1] for r in res["rows"]]
    bounds = [k + n - 1] + ([k - 1] if k else [])
    for b in bounds:
        if 0 <= b < len(vals) - 1 and _same(vals[b], vals[b + 1]):
            return False, f"tie at rank {b + 1}/{b + 2}: {vals[b]}"
    return True, ""


def _same(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))
    return a == b


def same_result(a: dict, b: dict, rel_tol: float = 1e-6, ordered: bool = False) -> tuple[bool, str]:
    """Value equality of two result tables, column names ignored, row order ignored unless ordered."""
    if a["row_count"] != b["row_count"]:
        return False, f"row_count {a['row_count']} != {b['row_count']}"

    def norm(rows):
        out = []
        for r in rows:
            out.append(tuple(round(x, 4) if isinstance(x, float) else x for x in r))
        return out if ordered else sorted(out, key=repr)

    ra, rb = norm(a["rows"]), norm(b["rows"])
    if len(ra) != len(rb):
        return False, "stored rows differ in length"
    for x, y in zip(ra, rb):
        if len(x) != len(y):
            return False, "column count differs"
        for p, q in zip(x, y):
            if isinstance(p, (int, float)) and isinstance(q, (int, float)):
                if abs(p - q) > max(rel_tol * max(abs(p), abs(q)), 1e-4):
                    return False, f"{p} != {q}"
            elif p != q:
                return False, f"{p!r} != {q!r}"
    return True, ""
