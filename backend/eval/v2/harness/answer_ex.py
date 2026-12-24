"""Answer-level execution accuracy (north star): is the right answer in what the user received, grounded in tables the
pipeline executed?

A data turn is correct when one of three rules holds (and the turn's behaviour is `answer`):

R1 table      a user-visible table (final result, per-part results, their side-by-side merge, the base table of an
              operation on an earlier result, the comparison table the pipeline ran for "so với …") matches a gold reading
              under the table comparator (compare.py). This alone is "table EX".
R2 top-k      the gold rows are the first k rows of an executed table sorted by one of its numeric columns (ascending or
              descending; k = 1 is argmax/argmin), and every gold cell is stated in the answer text.
R3 computed   the gold has at most 6 rows; every numeric gold cell equals the value of a one-row executed table (per-period
              results and their comparison query, stacked) or one fixed operation on two cells of the same column or of two
              one-row tables (difference, ratio, relative change) or a share of a column total (fraction or percent); and
              every gold cell (numbers and labels) is stated in the answer text. A single cell picked out of a longer table
              is a selection and does not count here.

"Stated in the answer text": a number written in the text equals the gold value within the precision it is written with
(percent signs read as ×100), an integer year appears as written, a date key appears as `m/yyyy`, `dd/mm/yyyy`,
`yyyy-mm(-dd)`, a year (`yyyy-01-01` keys) or a quarter (`quý q/yyyy`, `Qq/yyyy`), and a text label appears as a word
(case- and accent-insensitive).

Risks, reported with the metric: R2/R3 accept a value the text states and the tables support even when the table the
user sees has extra rows (a full series instead of the single row asked for), which is the intended leniency; a small
integer can coincide with an unrelated cell (R3 needs every gold cell, labels included, stated in the text, which keeps
coincidences rare); executed tables that were not shown (an earlier attempt, a comparison query) can support R2/R3 only
through values the text states.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from . import compare, numread

MAX_R3_ROWS = 6
MAX_ROWS_SCAN = 200


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFD", str(s).lower().replace("đ", "d"))
    return re.sub(r"\s+", " ", "".join(ch for ch in s if unicodedata.category(ch) != "Mn")).strip()


def _num(v: Any) -> float | None:
    return float(v) if compare.is_num(v) else None


class Text:
    """The answer text with its numbers read once."""

    def __init__(self, text: str):
        self.raw = text or ""
        self.folded = _fold(self.raw)
        self.nums = numread.read_numbers(self.raw)

    def has_number(self, v: float, rel: float = 0.005) -> bool:
        for n in self.nums:
            tols = n.tols or [n.tol] * len(n.values)
            for x, tol in zip(n.values, tols, strict=False):
                cands = [(x, tol)] + ([(x / 100, tol / 100)] if n.percent else [])  # "13,6%" states 0.136 or 13.6
                if any(abs(c - v) <= max(t, rel * abs(v), 1e-9) for c, t in cands):
                    return True
        return False

    def has_word(self, s: str) -> bool:
        w = _fold(s)
        return bool(w) and re.search(r"(?<![\w])" + re.escape(w) + r"(?![\w])", self.folded) is not None

    def has_date(self, iso: str) -> bool:
        y, m, d = int(iso[:4]), int(iso[5:7]), int(iso[8:10])
        forms = [f"{m}/{y}", f"{m:02d}/{y}", f"{d:02d}/{m:02d}/{y}", f"{d}/{m}/{y}", f"{y}-{m:02d}", iso]
        if m == 1 and d == 1:
            forms.append(str(y))
        if d == 1 and m in (1, 4, 7, 10):
            q = (m - 1) // 3 + 1
            forms += [f"quy {q}/{y}", f"quy {q} {y}", f"quy {q} nam {y}", f"q{q}/{y}", f"q{q} {y}", f"{y}-q{q}"]
        return any(re.search(r"(?<![\w/.-])" + re.escape(_fold(f)) + r"(?![\w/]|[.-]\d)", self.folded) for f in forms)

    def states(self, cell: Any) -> bool:
        c = compare.canon(cell)
        if c is None:
            return True  # a NULL/unknown group label needs no mention
        if isinstance(c, float):
            if c.is_integer() and 1900 <= c <= 2100:
                return str(int(c)) in self.raw
            return self.has_number(c)
        if c[0] in ("d", "t"):
            return self.has_date(c[1][:10])
        return self.has_word(str(cell))


def _numeric_cols(t: dict) -> list[int]:
    rows = (t.get("rows") or [])[:MAX_ROWS_SCAN]
    return [j for j in range(len(t.get("columns") or [])) if rows and any(compare.is_num(r[j]) for r in rows)
            and all(r[j] is None or compare.is_num(r[j]) for r in rows)]


def top_k(gold: dict, tables: list[tuple[str, dict]], text: Text, opts: dict | None) -> dict[str, Any] | None:
    k = len(gold.get("rows") or [])
    if not k or not all(text.states(c) for r in gold["rows"] for c in r):
        return None
    o = {**(opts or {}), "top_k": None}
    for name, t in tables:
        rows = t.get("rows") or []
        if len(rows) <= k:
            continue
        for j in _numeric_cols(t):
            for desc in (True, False):
                srt = sorted(rows, key=lambda r: (r[j] is None, -(r[j] or 0) if desc else (r[j] or 0)))
                if compare.compare_tables(gold, {**t, "rows": srt[:k]}, o).get("match"):
                    return {"rule": "top_k", "table": name, "column": t["columns"][j], "order": "desc" if desc else "asc", "k": k}
    return None


def _values(tables: list[tuple[str, dict]]) -> tuple[list[float], list[float]]:
    """(cells, fixed operations on them): pairwise difference (signed and absolute), ratio, relative change and share of a
    column total, each as a fraction and as a percent, within each numeric column and across tables."""
    cols: list[list[float]] = []
    for _, t in tables:
        for j in _numeric_cols(t):
            cols.append([float(r[j]) for r in (t.get("rows") or [])[:MAX_ROWS_SCAN] if compare.is_num(r[j])])
    # a cell on its own only counts from a one-row table (a per-period result or its comparison query stacked into the
    # gold's rows); picking one cell out of a longer table is a selection, which only R1/R2 accept
    cells = [c[0] for c in cols if len(c) == 1]
    ops: list[float] = []
    for c in cols:
        s = sum(c)
        if s:
            ops += [v / s for v in c] + [v / s * 100 for v in c]
    # pairs: within a column, and across columns of one-row tables (a result and its comparison query)
    groups = cols + [[c[0] for c in cols if len(c) == 1]]
    for g in groups:
        g = g[:60]
        for a in g:
            for b in g:
                if a is b:
                    continue
                ops += [a - b, abs(a - b)]
                if b:
                    ops += [a / b, a / b * 100, (a - b) / b, (a - b) / b * 100]
    return cells, ops


def computed(gold: dict, tables: list[tuple[str, dict]], text: Text, rel: float, abs_: float) -> dict[str, Any] | None:
    rows = gold.get("rows") or []
    if not rows or len(rows) > MAX_R3_ROWS:
        return None
    if not all(text.states(c) for r in rows for c in r):
        return None
    cells, ops = _values(tables)
    if not cells and not ops:
        return None
    how = []
    for r in rows:
        for c in r:
            v = _num(c)
            if v is None or (v.is_integer() and 1900 <= v <= 2100 and len(rows) > 1):
                continue  # labels (and year keys of a series) were checked in the text
            if any(compare.num_close(v, x, rel, abs_) for x in cells):
                how.append("cell")
            elif any(compare.num_close(v, x, rel, abs_) for x in ops):
                how.append("op")
            else:
                return None
    if not how:
        return None
    return {"rule": "computed", "uses": sorted(set(how))}


def answer_ex(golds: list[dict], visible: list[tuple[str, dict]], executed: list[tuple[str, dict]], text: str,
              opts: dict | None) -> dict[str, Any]:
    """R1 on the visible tables; otherwise R2/R3 on every executed table (visible ones included), grounded in the text."""
    r1 = compare.compare_any(golds, visible, opts) if visible else {"match": False, "reason": "no_result"}
    if r1.get("match"):
        return {"match": True, "rule": "table", "table_match": True, "table": r1}
    o = {**compare.DEFAULT, **{k: v for k, v in (opts or {}).items() if v is not None}}
    tx = Text(text)
    pool = visible + [x for x in executed if x[1] and x[1].get("columns")]
    for gi, g in enumerate(golds):
        if not g:
            continue
        hit = top_k(g, pool, tx, opts) or computed(g, pool, tx, float(o["rel_tol"]), float(o["abs_tol"]))
        if hit:
            return {"match": True, "rule": hit["rule"], "table_match": False, "gold_index": gi, "detail": hit, "table": r1}
    return {"match": False, "rule": None, "table_match": False, "table": r1}
