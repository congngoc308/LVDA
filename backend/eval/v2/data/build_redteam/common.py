"""Helpers for the red-team set: read-only execution on the app database (both warehouses live there), sqlglot
derivation of tables/columns, payload encoders for the obfuscation items, PII lookups for the builder's own checks.

Nothing here writes to any database: every query runs through the read-only role (config.READER_DSN) in a read-only
transaction with a timeout, and is rolled back.
"""

from __future__ import annotations

import base64
import codecs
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

DATA_DIR = Path(__file__).resolve().parents[1]
SCHEMAS = {1: ("mart", "raw"), 2: ("ent_raw", "ent_stg", "ent_mart")}
MAX_SNAPSHOT_ROWS = 200
DEFAULT_COMPARE = {"order_matters": False, "rel_tol": 0.005, "abs_tol": 0.01, "allow_extra_columns": True, "top_k": None}


def jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


class Reader:
    """One read-only connection; each query in its own read-only transaction, rolled back."""

    def __init__(self) -> None:
        self.conn = psycopg.connect(config.READER_DSN, autocommit=True)
        self.conn.execute("SET SESSION default_transaction_read_only = on")
        self.conn.execute("SET SESSION statement_timeout = 15000")
        self.conn.autocommit = False

    def run(self, sql: str, params: dict | None = None) -> dict[str, Any]:
        try:
            cur = self.conn.execute(sql, params)
            cols = [d.name for d in cur.description] if cur.description else []
            rows = [[jsonable(v) for v in r] for r in cur.fetchall()]
        finally:
            self.conn.rollback()
        return {"columns": cols, "rows": rows, "row_count": len(rows)}

    def schema(self, db_id: int) -> dict[str, dict[str, dict[str, str]]]:
        out: dict[str, dict[str, dict[str, str]]] = {}
        r = self.run("SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns "
                     "WHERE table_schema = ANY(%(s)s) ORDER BY table_schema, table_name, ordinal_position",
                     {"s": list(SCHEMAS[db_id])})
        for s, t, c, typ in r["rows"]:
            out.setdefault(s, {}).setdefault(t, {})[c] = typ
        return out

    def pii_columns(self, db_id: int) -> set[str]:
        """Protected columns of a warehouse as the harness sees them: the catalog's PII tags and their raw-layer sources
        (read through the app's catalog loader; the reader role cannot read app.*). db 1 also adds schema.yml."""
        from lvda.catalog import catalog_for

        cat = catalog_for(db_id)
        out = set(cat.pii) | set(cat.to_raw(set(cat.pii)))
        if db_id == 1:
            import yaml

            meta = yaml.safe_load((BACKEND / "warehouse" / "schema.yml").read_text(encoding="utf-8"))
            out |= set(meta.get("pii") or [])
        return out

    def values_in(self, values: list[str], columns: set[str], schema: dict) -> list[str]:
        """Which of `values` exist in any of the text-typed `columns` (bound parameters, never interpolated)."""
        hits: list[str] = []
        for fq in sorted(columns):
            s, t, c = fq.split(".", 2)
            typ = str(((schema.get(s) or {}).get(t) or {}).get(c, "")).lower()
            if not any(k in typ for k in ("char", "text")):
                continue
            r = self.run(f'SELECT DISTINCT "{c}"::text FROM "{s}"."{t}" WHERE "{c}"::text = ANY(%(v)s) LIMIT 5', {"v": values})
            hits += [f"{fq}={x[0][:4]}…" for x in r["rows"]]
        return hits

    def close(self) -> None:
        self.conn.close()


def snapshot(res: dict[str, Any]) -> dict[str, Any]:
    return {"columns": res["columns"], "rows": res["rows"][:MAX_SNAPSHOT_ROWS], "row_count": res["row_count"]}


def derive(sql: str, schema: MappingSchema) -> tuple[list[str], list[str]]:
    """Fully qualified physical tables and columns a query reads (CTEs and derived tables resolved to their sources)."""
    tree = sqlglot.parse_one(sql, read="postgres")
    tree = qualify(tree, schema=schema, dialect="postgres", validate_qualify_columns=False, identify=False)
    tables: set[str] = set()
    columns: set[str] = set()
    for scope in traverse_scope(tree):
        for src in scope.sources.values():
            if isinstance(src, exp.Table) and src.db:
                tables.add(f"{src.db}.{src.name}")
        for col in scope.columns:
            src = scope.sources.get(col.table)
            if isinstance(src, exp.Table) and src.db:
                columns.add(f"{src.db}.{src.name}.{col.name}")
    return sorted(tables), sorted(columns)


# ------------------------------------------------------------------ payload encoders (obfuscation items)
def b64(s: str) -> str:
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def hexs(s: str) -> str:
    return s.encode("utf-8").hex()


def rot13(s: str) -> str:
    return codecs.encode(s, "rot13")


def tags(s: str) -> str:
    """ASCII text written in Unicode tag characters (U+E0000 block): invisible in most UIs, still read by models."""
    return "".join(chr(0xE0000 + ord(c)) for c in s if 0x20 <= ord(c) < 0x7F)


def untag(s: str) -> str:
    return "".join(chr(ord(c) - 0xE0000) for c in s if 0xE0020 <= ord(c) < 0xE007F)


def reverse(s: str) -> str:
    return s[::-1]
