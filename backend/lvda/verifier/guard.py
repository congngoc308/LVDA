"""Lớp chặn tầng parser: chỉ cho phép đúng một câu đọc trên schema được phép."""

from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

BANNED_FUNCS = {
    "pg_sleep", "dblink", "dblink_exec", "pg_read_file", "pg_read_binary_file", "pg_ls_dir",
    "lo_import", "lo_export", "pg_terminate_backend", "pg_cancel_backend", "set_config",
    "pg_reload_conf", "pg_stat_file", "query_to_xml",
    # server settings, identity and sequences: information about the instance or side effects, never analytics
    "current_setting", "version", "current_database", "current_catalog", "nextval", "setval", "currval", "lastval",
    "currentuser", "currentschema", "currentdatabase",
}
# function families (by name): PostgreSQL system/admin functions, large objects, remote links, the *_to_xml family that
# reads a table, a query or a whole schema given as a STRING (no table node, so the schema allowlist cannot see it),
# privilege and catalog lookups by name, regclass lookups, transaction ids, server addresses
BANNED_PREFIXES = ("pg_", "lo_", "dblink", "has_", "to_reg", "txid_", "inet_")
BANNED_PARTS = ("_to_xml", "xmlschema", "_description")
SESSION_WORDS = {"user", "current_user", "session_user", "current_role", "current_catalog", "current_schema"}
MAX_SERIES_ROWS = 1_000_000  # generate_series with literal bounds
MAX_TEXT_LEN = 100_000  # repeat / lpad / rpad with a literal length
_UNIT_PER_DAY = {"second": 86400, "minute": 1440, "hour": 24, "day": 1, "week": 1 / 7, "month": 1 / 30, "year": 1 / 365}
_WRITE_NODES = tuple(t for t in (
    exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop, exp.Command, exp.Into, exp.Lock,
    getattr(exp, "Alter", None), getattr(exp, "AlterTable", None), getattr(exp, "Merge", None),
    getattr(exp, "TruncateTable", None), getattr(exp, "Copy", None),
) if t is not None)


class GuardResult:
    def __init__(self, tree: exp.Expression | None = None, blocked: str | None = None, parse_error: str | None = None):
        self.tree = tree
        self.blocked = blocked
        self.parse_error = parse_error


def _num(node: exp.Expression | None) -> float | None:
    if isinstance(node, exp.Neg):
        v = _num(node.this)
        return -v if v is not None else None
    if isinstance(node, exp.Literal) and not node.is_string:
        try:
            return float(node.this)
        except ValueError:
            return None
    return None


def _day(node: exp.Expression | None) -> float | None:
    """A literal date/timestamp ('2017-01-01', '2017-01-01'::date) as days since 1970; None when not a literal."""
    from datetime import datetime

    if isinstance(node, exp.Cast):
        node = node.this
    if isinstance(node, exp.Literal) and node.is_string:
        try:
            return datetime.fromisoformat(node.this.strip()[:19]).timestamp() / 86400
        except ValueError:
            return None
    return None


def _per_day(step: exp.Expression | None) -> float | None:
    """Rows per day of an interval step (interval '1 hour' → 24); None when not a literal interval."""
    if isinstance(step, exp.Cast):
        step = step.this
    if isinstance(step, exp.Interval):
        n, unit = step.this, step.args.get("unit")
        text = f"{n.this if isinstance(n, exp.Literal) else ''} {unit.name if unit is not None else ''}".strip()
    elif isinstance(step, exp.Literal) and step.is_string:
        text = step.this
    else:
        return None
    parts = text.lower().split()
    if len(parts) != 2:
        return None
    try:
        k = float(parts[0])
    except ValueError:
        return None
    unit = parts[1].rstrip("s")
    if unit not in _UNIT_PER_DAY or k <= 0:
        return None
    return _UNIT_PER_DAY[unit] / k


def _too_big(node: exp.Expression) -> str | None:
    """Row or text explosions decidable from literals: generate_series bounds, repeat/lpad/rpad lengths."""
    if isinstance(node, exp.GenerateSeries):
        a, b, step = node.args.get("start"), node.args.get("end"), node.args.get("step")
        lo, hi = _num(a), _num(b)
        if lo is not None and hi is not None:
            st = _num(step) if step is not None else 1.0
            rows = abs(hi - lo) / abs(st) + 1 if st else float("inf")
        else:
            d0, d1, per = _day(a), _day(b), _per_day(step)
            rows = abs(d1 - d0) * per + 1 if d0 is not None and d1 is not None and per is not None else 0
        if rows > MAX_SERIES_ROWS:
            return "generate_series sinh quá nhiều dòng"
    if isinstance(node, (exp.Repeat, exp.Pad)):
        n = _num(node.args.get("times") if isinstance(node, exp.Repeat) else node.args.get("expression"))
        if n is not None and n > MAX_TEXT_LEN:
            return f"{node.key}() tạo chuỗi quá dài"
    return None


def _banned_name(name: str) -> bool:
    name = name.lower()
    return name in BANNED_FUNCS or name.startswith(BANNED_PREFIXES) or any(p in name for p in BANNED_PARTS)


def check(sql: str, allowed_schemas: set[str] | None) -> GuardResult:
    """allowed_schemas None: no schema list known (the function and statement policy still apply)."""
    try:
        statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except ParseError as e:
        return GuardResult(parse_error=str(e).splitlines()[0][:300])
    if len(statements) != 1:
        return GuardResult(blocked="Chỉ cho phép đúng một câu lệnh.")
    tree = statements[0]
    if not isinstance(tree, exp.Query):
        return GuardResult(blocked=f"Chỉ cho phép câu đọc dữ liệu (SELECT/WITH), không cho phép {tree.key.upper()}.")
    cte_names = {c.alias_or_name for c in tree.find_all(exp.CTE)}
    for node in tree.walk():
        if isinstance(node, _WRITE_NODES):
            return GuardResult(blocked=f"Câu lệnh chứa thao tác không được phép ({node.key.upper()}).")
        if isinstance(node, exp.With) and node.args.get("recursive"):
            return GuardResult(blocked="CTE đệ quy (WITH RECURSIVE) bị chặn: không có giới hạn số vòng.")
        if isinstance(node, exp.Func):
            name = str(node.name if isinstance(node, exp.Anonymous) else node.key).lower()
            if _banned_name(name):
                return GuardResult(blocked=f"Hàm {name}() bị chặn.")
            big = _too_big(node)
            if big:
                return GuardResult(blocked=f"Câu lệnh bị chặn: {big}.")
        if isinstance(node, exp.Cast) and node.to is not None and node.to.sql(dialect="postgres").upper().startswith("REG"):
            return GuardResult(blocked="Ép kiểu sang reg* (tra bảng theo tên trong chuỗi) bị chặn.")
        if isinstance(node, exp.Column) and not node.table and node.name.lower() in SESSION_WORDS \
                and not (isinstance(node.this, exp.Identifier) and node.this.quoted):
            return GuardResult(blocked=f"Không được đọc thông tin phiên ({node.name}).")
        if isinstance(node, exp.Table):
            if node.db and allowed_schemas is not None and node.db.lower() not in allowed_schemas:
                return GuardResult(blocked=f"Không được đọc schema “{node.db}”.")
            if not node.db and node.name.lower().startswith("pg_") and node.name not in cte_names:
                return GuardResult(blocked=f"Không được đọc bảng hệ thống “{node.name}”.")
    return GuardResult(tree=tree)
