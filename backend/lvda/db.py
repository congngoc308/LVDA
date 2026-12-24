"""Kết nối Postgres: owner cho metadata (schema app), reader chỉ đọc cho warehouse."""

import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from lvda import config

Row = dict[str, Any]


@contextmanager
def app_conn() -> Iterator[psycopg.Connection[Row]]:
    with psycopg.connect(config.OWNER_DSN, row_factory=dict_row, autocommit=False) as conn:
        yield conn


def fetch_all(sql: str, params: Any = None) -> list[Row]:
    with app_conn() as conn:
        return list(conn.execute(sql, params).fetchall())


def fetch_one(sql: str, params: Any = None) -> Row | None:
    with app_conn() as conn:
        return conn.execute(sql, params).fetchone()


def execute(sql: str, params: Any = None) -> Row | None:
    """Chạy một câu ghi; trả dòng RETURNING nếu có."""
    with app_conn() as conn:
        cur = conn.execute(sql, params)
        row = cur.fetchone() if cur.description else None
        conn.commit()
        return row


def jsonb(value: Any) -> Jsonb:
    return Jsonb(value)


class Blocked(psycopg.ProgrammingError):
    """A statement the SQL guard refuses at the executor (defense in depth: every path checks SQL before running it)."""


_ROLE_TTL_S = 300.0
_roles: dict[int, tuple[float, str | None]] = {}


def _database() -> int | None:
    from lvda import llm_keys

    return llm_keys.current_db.get()


def _role_for(conn: psycopg.Connection, database_id: int | None) -> str | None:
    """The database's own read-only role (lvda_ro_db<id>, warehouse/migrations/2026-12-24_per_database_reader_roles.sql)
    when it exists and the reader may switch to it; None keeps the reader's own privileges."""
    if database_id is None:
        return None
    now = time.monotonic()
    hit = _roles.get(int(database_id))
    if hit and now - hit[0] < _ROLE_TTL_S:
        return hit[1]
    name = f"lvda_ro_db{int(database_id)}"
    row = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s AND pg_has_role(current_user, oid, 'MEMBER')",
                       (name,)).fetchone()
    role = name if row else None
    _roles[int(database_id)] = (now, role)
    return role


def screen(sql: str, database_id: int | None = None) -> None:
    """The SQL guard at the executor: one read statement, no blocked function, only the database's own schemas (all paths
    verify before executing; this is the last line). Raises Blocked."""
    from lvda.verifier import guard

    dbid = database_id if database_id is not None else _database()
    allowed = None
    if dbid is not None:
        from lvda.catalog import catalog_for

        try:
            allowed = catalog_for(dbid).allowed_schemas
        except Exception:  # noqa: BLE001 - no catalog: the function policy still applies
            allowed = None
    g = guard.check(sql, allowed)
    if g.blocked:
        raise Blocked(g.blocked)


@contextmanager
def reader(database_id: int | None = None, timeout_ms: int | None = None) -> Iterator[psycopg.Connection]:
    """Read-only transaction for warehouse SQL: statement timeout, READ ONLY, and SET LOCAL ROLE to the database's own
    role so a statement can read only that database's schemas (also relations named inside strings)."""
    dbid = database_id if database_id is not None else _database()
    with psycopg.connect(config.READER_DSN, autocommit=False) as conn:
        conn.execute(f"SET LOCAL statement_timeout = {int(timeout_ms or config.STATEMENT_TIMEOUT_MS)}")
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL default_transaction_read_only = on")
        role = _role_for(conn, dbid)
        if role:
            conn.execute(f'SET LOCAL ROLE "{role}"')
        try:
            yield conn
        finally:
            with suppress(psycopg.Error):
                conn.rollback()


def run_readonly(sql: str, max_rows: int = config.MAX_ROWS, database_id: int | None = None) -> Row:
    """Chạy SQL bằng role chỉ đọc (role riêng của database nếu có), có timeout và giới hạn dòng."""
    screen(sql, database_id)
    with reader(database_id) as conn:
        cur = conn.execute(sql)  # SQL động đã qua guard + role chỉ đọc
        columns = [d.name for d in cur.description] if cur.description else []
        rows = cur.fetchmany(max_rows + 1)
    truncated = len(rows) > max_rows
    return {
        "columns": columns,
        "rows": [[_jsonable(v) for v in r] for r in rows[:max_rows]],
        "truncated": truncated,
    }


def _jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v
