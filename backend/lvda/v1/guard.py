"""Output guard of the V1 engine (d11 defense in depth, output layer). Applied to every executed SQL and every answer,
on every path (compiled metric, ad-hoc, SQL check, operations on a previous result).

- Protected columns = the PII tags of the catalog (schema.yml) plus their lineage: the raw-layer columns a tagged column
  is built from, and any column built from such a raw column (an untagged staging copy is still personal data).
- A viewer never receives a result whose SQL projects a protected column at row level (aggregates such as
  COUNT(DISTINCT customer_unique_id) are fine). Structural: sqlglot + the verifier's lineage fingerprint.
- Text rules are allowed here only (owner decision 2): e-mail addresses and phone numbers in the answer text are masked.
"""

from __future__ import annotations

import re
import threading
from typing import Any

from sqlglot import exp

_cache: dict[int, frozenset[str]] = {}
_lock = threading.Lock()
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
THOUSANDS = re.compile(r"\d{1,3}(?:[.,]\d{3})+")  # 123.456.789: an amount, not a phone number
PHONE = re.compile(r"(?<![\d.,])\+?\d[\d .-]{8,14}\d(?!\d|[.,]\d)")


def protected(database_id: int) -> frozenset[str]:
    with _lock:
        if database_id in _cache:
            return _cache[database_id]
    from lvda.catalog import catalog_for

    cat = catalog_for(database_id)
    pii = set(cat.pii)
    raw = {c for c in pii if c.split(".", 1)[0] not in ("mart",)}
    for c in list(pii):
        raw |= set(cat.mart_lineage.get(c) or [])
    pii |= raw
    for col, srcs in (cat.mart_lineage or {}).items():
        if set(srcs or []) & raw:
            pii.add(col)
    out = frozenset(pii)
    with _lock:
        _cache[database_id] = out
    return out


def projected(database_id: int, sql: str | None) -> list[str]:
    """Protected columns the SQL returns at row level (empty when none or when the SQL cannot be read)."""
    if not sql:
        return []
    from lvda.catalog import catalog_for
    from lvda.verifier import guard
    from lvda.verifier.fingerprint import analyze

    cat = catalog_for(database_id)
    pii = protected(database_id)
    try:
        g = guard.check(sql, cat.allowed_schemas)
        if g.tree is None:
            return []
        an = analyze(g.tree, cat)
    except Exception:  # noqa: BLE001 - an unreadable SQL is stopped by the verifier, not here
        return []
    hit: set[str] = set()
    for o in an.outputs:
        cols = set(o.get("columns") or [])
        if cols & pii and not o.get("aggregated"):
            hit |= cols & pii
    if an.tree is not None:
        try:
            hit |= _returned(an.tree, pii)
        except Exception:  # noqa: BLE001 - cannot follow the SQL: fail closed on the protected columns it reads
            names = {c.name for c in an.tree.find_all(exp.Column)}
            hit |= {c for c in pii if c.rsplit(".", 1)[0] in an.tables and c.rsplit(".", 1)[1] in names}
    return sorted(hit)


# Aggregates whose value is not one row's value (counts; sums and averages over a group). MIN/MAX, STRING_AGG, ARRAY_AGG,
# percentiles, LAG… return the protected values themselves. Inside a window only counts are safe (one row per input row).
_SAFE_AGG = (exp.Count, exp.CountIf, exp.ApproxDistinct, exp.Sum, exp.Avg, exp.Stddev, exp.StddevPop, exp.StddevSamp,
             exp.Variance, exp.VariancePop)
_SAFE_WINDOW = (exp.Count, exp.CountIf, exp.ApproxDistinct)


def _leaves(scope: Any) -> list[Any]:
    """The SELECT scopes whose rows a scope returns: every branch of a set operation (UNION, INTERSECT, EXCEPT)."""
    if scope.union_scopes:
        return [s for u in scope.union_scopes for s in _leaves(u)]
    return [scope]


def _returned(tree: exp.Expression, pii: frozenset[str]) -> set[str]:
    """Protected columns whose row values reach the output of a qualified SELECT (structural, sqlglot scopes): every
    branch of a set operation, through CTEs and subqueries, scalar subqueries in the projection, window functions and
    value-returning aggregates."""
    from sqlglot.optimizer.scope import build_scope

    root = build_scope(tree)
    if root is None:
        return set()
    out: set[str] = set()
    for leaf in _leaves(root):
        if isinstance(leaf.expression, exp.Select):
            for proj in leaf.expression.selects:
                out |= _reaches(leaf, proj, pii, 0)
    return out


def _reaches(scope: Any, node: exp.Expression, pii: frozenset[str], depth: int) -> set[str]:
    from sqlglot.optimizer.scope import Scope

    from lvda.sqlscope import table_name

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


def _through(scope: Any, name: str, pii: frozenset[str], depth: int) -> set[str]:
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


def mask_text(text: str | None) -> tuple[str | None, int]:
    if not text:
        return text, 0
    n = 0

    def sub(m: re.Match) -> str:
        nonlocal n
        n += 1
        return "[đã che]"

    out = EMAIL.sub(sub, text)
    out = PHONE.sub(lambda m: sub(m) if sum(ch.isdigit() for ch in m.group(0)) >= 9 and not THOUSANDS.fullmatch(m.group(0))
                    else m.group(0), out)
    return out, n


def apply(database_id: int, role: str, run: dict[str, Any], sql: str | None = None) -> dict[str, Any]:
    """Last step before a run leaves the engine: no row-level protected column for a viewer, no contact data in text.
    sql: the SQL behind a result the run has no SQL of its own for (an operation on a previous table)."""
    notes = []
    if role != "engineer":
        cols = sorted(set(projected(database_id, run.get("final_sql"))) | set(projected(database_id, sql)))
        if cols and run.get("result"):
            run["result"] = None
            for p in (run.get("interpretation") or {}).get("part_results") or []:
                p["result"] = None
            (run.get("interpretation") or {}).pop("base_table", None)
            if isinstance(run.get("answer"), dict):
                # headline, points, charts, focus… are built from the rows: only the note below is left
                run["answer"] = {"text": "", "headline": None}
            notes.append("Không hiện kết quả: câu SQL trả cột dữ liệu cá nhân " + ", ".join(c.rsplit(".", 1)[-1] for c in cols)
                         + " ở mức từng dòng, bị che với quyền người xem.")
            if run.get("status") == "answered":
                run["status"] = "held"
            run.setdefault("interpretation", {})["guard"] = {"pii_columns": cols}
    ans = run.get("answer")
    if isinstance(ans, dict):
        masked = 0
        for k in ("text", "headline", "preface"):
            if isinstance(ans.get(k), str):
                ans[k], n = mask_text(ans[k])
                masked += n
        if isinstance(ans.get("points"), list):
            pts = []
            for p in ans["points"]:
                t, n = mask_text(p) if isinstance(p, str) else (p, 0)
                masked += n
                pts.append(t)
            ans["points"] = pts
        if notes:
            ans["text"] = " ".join(notes) + (" " + ans["text"] if ans.get("text") and run.get("status") != "held" else "")
        if masked:
            run.setdefault("interpretation", {}).setdefault("guard", {})["masked_text"] = masked
    return run
