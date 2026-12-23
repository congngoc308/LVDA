"""Shared helpers for the retail set: read-only execution, value normalisation, result comparison, sqlglot derivation.

Run from `backend/` with the main checkout's venv (see BRIEF.md). Nothing here writes to any database: every query
goes through the read-only role (config.READER_DSN) inside a read-only transaction that is rolled back.
"""

from __future__ import annotations

import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[4]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import psycopg  # noqa: E402
import sqlglot  # noqa: E402
from sqlglot import exp  # noqa: E402
from sqlglot.optimizer.qualify import qualify  # noqa: E402
from sqlglot.optimizer.scope import traverse_scope  # noqa: E402
from sqlglot.schema import MappingSchema  # noqa: E402

from lvda import config  # noqa: E402

DB_ID = 2
SCHEMAS = ("ent_raw", "ent_stg", "ent_mart")
DATA_DIR = Path(__file__).resolve().parents[1]
MAX_SNAPSHOT_ROWS = 200
DEFAULT_COMPARE = {"order_matters": False, "rel_tol": 0.005, "abs_tol": 0.01, "allow_extra_columns": True, "top_k": None}


# ------------------------------------------------------------------ execution
def jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return v


class Reader:
    """One read-only connection; each query runs in its own read-only transaction and is rolled back."""

    def __init__(self) -> None:
        self.conn = psycopg.connect(config.READER_DSN, autocommit=True)
        # session-wide: every transaction of this connection is read-only (the role's default is too) with a timeout
        self.conn.execute("SET SESSION default_transaction_read_only = on")
        self.conn.execute("SET SESSION statement_timeout = 10000")
        self.conn.autocommit = False

    def run(self, sql: str) -> dict[str, Any]:
        try:
            cur = self.conn.execute(sql)
            cols = [d.name for d in cur.description] if cur.description else []
            rows = [[jsonable(v) for v in r] for r in cur.fetchall()]
        finally:
            self.conn.rollback()
        return {"columns": cols, "rows": rows, "row_count": len(rows)}

    def schema(self) -> dict[str, dict[str, dict[str, str]]]:
        """{schema: {table: {column: type}}} for the three warehouse schemas (sqlglot qualify format)."""
        out: dict[str, dict[str, dict[str, str]]] = {}
        r = self.run("SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns "
                     f"WHERE table_schema IN ({', '.join(repr(s) for s in SCHEMAS)}) "
                     "ORDER BY table_schema, table_name, ordinal_position")
        for s, t, c, typ in r["rows"]:
            out.setdefault(s, {}).setdefault(t, {})[c] = typ
        return out

    def close(self) -> None:
        self.conn.close()


def snapshot(res: dict[str, Any]) -> dict[str, Any]:
    return {"columns": res["columns"], "rows": res["rows"][:MAX_SNAPSHOT_ROWS], "row_count": res["row_count"]}


# ------------------------------------------------------------------ sqlglot: tables and columns of a gold SQL
def mapping(schema: dict[str, dict[str, dict[str, str]]]) -> MappingSchema:
    """Build sqlglot's schema once (rebuilding it for 500 tables on every qualify call is slow)."""
    return MappingSchema(schema, dialect="postgres")


def derive(sql: str, schema: MappingSchema) -> tuple[list[str], list[str]]:
    """Fully qualified physical tables and columns a query reads (CTEs and derived tables resolved to their sources)."""
    tree = sqlglot.parse_one(sql, read="postgres")
    tree = qualify(tree, schema=schema, dialect="postgres", validate_qualify_columns=False, identify=False)
    tables: set[str] = set()
    columns: set[str] = set()
    for scope in traverse_scope(tree):
        for alias, src in scope.sources.items():
            if isinstance(src, exp.Table) and src.db:
                tables.add(f"{src.db}.{src.name}")
        for col in scope.columns:
            src = scope.sources.get(col.table)
            if isinstance(src, exp.Table) and src.db:
                columns.add(f"{src.db}.{src.name}.{col.name}")
    return sorted(tables), sorted(columns)


def swap_table(sql: str, old: str, new: str) -> str:
    """Same query with one physical table replaced by another (aliases kept)."""
    tree = sqlglot.parse_one(sql, read="postgres")
    o_db, o_name = old.split(".")
    n_db, n_name = new.split(".")

    def tr(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Table) and node.db == o_db and node.name == o_name:
            alias = node.alias or o_name
            return exp.Table(this=exp.to_identifier(n_name), db=exp.to_identifier(n_db),
                             alias=exp.TableAlias(this=exp.to_identifier(alias)))
        return node

    return tree.transform(tr).sql(dialect="postgres")


# ------------------------------------------------------------------ result comparison (EX-style, deterministic)
def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    return None


def _eq(a: Any, b: Any, rel: float, abs_: float) -> bool:
    na, nb = _num(a), _num(b)
    if na is not None and nb is not None:
        return abs(na - nb) <= abs_ + rel * abs(nb)
    if a is None or b is None:
        return a is None and b is None
    return str(a).strip() == str(b).strip()


def _key(v: Any) -> tuple[int, Any]:
    n = _num(v)
    if v is None:
        return (0, "")
    if n is not None:
        return (1, n)
    return (2, str(v).strip())


def _rows_equal(g: list[list[Any]], p: list[list[Any]], ordered: bool, rel: float, abs_: float) -> bool:
    if len(g) != len(p):
        return False
    if not ordered:
        g = sorted(g, key=lambda r: [_key(v) for v in r])
        p = sorted(p, key=lambda r: [_key(v) for v in r])
    return all(all(_eq(x, y, rel, abs_) for x, y in zip(rg, rp, strict=True)) for rg, rp in zip(g, p, strict=True))


def results_match(gold: dict[str, Any], pred: dict[str, Any], cmp: dict[str, Any] | None = None) -> bool:
    """Column-order and column-name agnostic; extra predicted columns allowed; row order only if order_matters;
    numeric tolerance. Gold columns are mapped injectively onto predicted columns."""
    c = {**DEFAULT_COMPARE, **(cmp or {})}
    rel, abs_ = float(c["rel_tol"]), float(c["abs_tol"])
    g_rows, p_rows = gold["rows"], pred["rows"]
    if c.get("top_k"):
        g_rows, p_rows = g_rows[: c["top_k"]], p_rows[: c["top_k"]]
    if len(g_rows) != len(p_rows):
        return False
    ng, npred = len(gold["columns"]), len(pred["columns"])
    if npred < ng or (npred > ng and not c["allow_extra_columns"]):
        return False
    gcols = [[r[i] for r in g_rows] for i in range(ng)]
    pcols = [[r[j] for r in p_rows] for j in range(npred)]

    def same_values(a: list[Any], b: list[Any]) -> bool:
        return all(_eq(x, y, rel, abs_) for x, y in zip(sorted(a, key=_key), sorted(b, key=_key), strict=True))

    cands = [[j for j in range(npred) if same_values(gcols[i], pcols[j])] for i in range(ng)]
    if any(not cs for cs in cands):
        return False

    def search(i: int, used: list[int]) -> bool:
        if i == ng:
            proj = [[r[j] for j in used] for r in p_rows]
            return _rows_equal(g_rows, proj, bool(c["order_matters"]), rel, abs_)
        return any(search(i + 1, used + [j]) for j in cands[i] if j not in used)

    return search(0, [])
