"""Execution accuracy: does the system's result table match the gold result?

- Column names and column order are ignored: every gold column is aligned to a predicted column by its values
  (an injective mapping found by backtracking over value-compatible candidates; names only break ties).
- Row order is ignored unless `order_matters`; `top_k` compares the first k rows of both tables.
- Numbers match within `rel_tol` / `abs_tol`; a numeric column may be a ratio shown as a percentage (×100 or ×0.01),
  recorded as a scale in the result. Dates match across representations (`2017-01-01T00:00:00`, `2017-01-01`, and month
  labels `2017-01` / `1/2017` for month buckets).
- Extra predicted columns are allowed when `allow_extra_columns` (default); extra or missing rows are not.

The result explains a mismatch (`reason`) and gives partial-credit diagnostics (`col_recall`, `row_recall`) used by the
failure analysis; only `match` counts for the north-star metric.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime
from typing import Any

DEFAULT = {"order_matters": False, "rel_tol": 0.005, "abs_tol": 0.01, "allow_extra_columns": True, "top_k": None}
SCALES = (1.0, 100.0, 0.01)
MAX_FULL_CHECKS = 400

_DT = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(?:Z|[+-]\d{2}(?::?\d{2})?)?)?$")
_YM = re.compile(r"^(\d{4})-(\d{1,2})$")
_MY = re.compile(r"^(\d{1,2})/(\d{4})$")


def is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and not (isinstance(v, float) and math.isnan(v))


NULL_LABELS = {"unknown", "null", "none", "n/a", "", "(không có)", "không có", "không xác định", "khong xac dinh"}
_QY = re.compile(r"^(\d{4})[- ]?q([1-4])$", re.I)  # 2017-Q1, 2017Q1 (execute.py writes quarter keys as 2024-Q2)
_QY2 = re.compile(r"^q([1-4])[/ -](\d{4})$", re.I)  # Q1/2017


def canon(v: Any) -> Any:
    """Comparable form of a cell: float for numbers (booleans as 1/0), ("d", iso) for dates and period keys, ("t", iso)
    for timestamps, ("s", text) for text, case-folded and trimmed. NULL and placeholder labels ('unknown', '') are the
    same value: gold groups use COALESCE(x, 'unknown') where a system may keep NULL."""
    if v is None:
        return None
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if is_num(v):
        return float(v)
    if isinstance(v, float):  # NaN
        return None
    if isinstance(v, (date, datetime)):
        v = v.isoformat()
    s = re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(v)).strip())
    if s.casefold() in NULL_LABELS:
        return None
    if s.casefold() in ("true", "false"):
        return 1.0 if s.casefold() == "true" else 0.0
    m = _DT.match(s)
    if m:
        y, mo, d, hh, mi, ss = m.groups()
        if hh is None or (int(hh) == 0 and int(mi) == 0 and int(ss or 0) == 0):
            return ("d", f"{y}-{mo}-{d}")
        return ("t", f"{y}-{mo}-{d}T{hh}:{mi}:{ss or '00'}")
    m = _YM.match(s)
    if m and 1 <= int(m.group(2)) <= 12:
        return ("d", f"{m.group(1)}-{int(m.group(2)):02d}-01")
    m = _MY.match(s)
    if m and 1 <= int(m.group(1)) <= 12:
        return ("d", f"{m.group(2)}-{int(m.group(1)):02d}-01")
    m = _QY.match(s) or _QY2.match(s)
    if m:
        y, q = (m.group(1), m.group(2)) if m.re is _QY else (m.group(2), m.group(1))
        return ("d", f"{y}-{(int(q) - 1) * 3 + 1:02d}-01")
    return ("s", s.casefold())


def _is_year_date(v: Any) -> bool:
    return isinstance(v, tuple) and v[0] == "d" and v[1].endswith("-01-01")


def _is_year_int(v: Any) -> bool:
    return isinstance(v, float) and v.is_integer() and 1900 <= v <= 2100


def _align_years(gv: list[list], pv: list[list]) -> None:
    """A year key may be a DATE (date_trunc('year')) on one side and an integer (EXTRACT(YEAR)) on the other: convert the
    predicted column to the gold representation when the gold has such a column."""
    def all_(col, f):
        vals = [x for x in col if x is not None]
        return bool(vals) and all(f(x) for x in vals)

    gold_dates = any(all_(c, _is_year_date) for c in gv)
    gold_ints = any(all_(c, _is_year_int) for c in gv)
    for q, col in enumerate(pv):
        if gold_dates and all_(col, _is_year_int) and not any(all_(c, _is_year_int) for c in gv):
            pv[q] = [None if x is None else ("d", f"{int(x)}-01-01") for x in col]
        elif gold_ints and all_(col, _is_year_date) and not any(all_(c, _is_year_date) for c in gv):
            pv[q] = [None if x is None else float(x[1][:4]) for x in col]


def num_close(a: float, b: float, rel: float, abs_: float) -> bool:
    return abs(a - b) <= max(abs_, rel * max(abs(a), abs(b)))


def _eq(g: Any, p: Any, rel: float, abs_: float, scale: float = 1.0) -> bool:
    if g is None or p is None:
        return g is None and p is None
    if isinstance(g, float) and isinstance(p, float):
        return num_close(g, p * scale, rel, abs_)
    return g == p


def _sort_key(v: Any) -> tuple:
    if v is None:
        return (0, 0.0, "")
    if isinstance(v, float):
        return (1, v, "")
    return (2, 0.0, str(v))


def _column_compatible(gvals: list, pvals: list, rel: float, abs_: float) -> float | None:
    """Scale (1, 100, 0.01) under which the two columns hold the same multiset of values, or None."""
    if len(gvals) != len(pvals):
        return None
    gs = sorted(gvals, key=_sort_key)
    numeric = any(isinstance(x, float) for x in gs)
    for scale in SCALES if numeric else (1.0,):
        ps = sorted((x * scale if isinstance(x, float) else x for x in pvals), key=_sort_key)
        if all(_eq(a, b, rel, abs_) for a, b in zip(gs, ps, strict=True)):
            return scale
    return None


def _value_overlap(gvals: list, pvals: list, rel: float, abs_: float) -> float:
    """Share of distinct gold values present in the predicted column (diagnostic when row counts differ)."""
    gset = {v for v in gvals if not isinstance(v, float)}
    gnum = sorted({v for v in gvals if isinstance(v, float)})
    pset = {v for v in pvals if not isinstance(v, float)}
    pnum = sorted({v for v in pvals if isinstance(v, float)})
    total = len(gset) + len(gnum)
    if not total:
        return 1.0
    hit = len(gset & pset)
    for scale in SCALES:
        h2 = sum(1 for g in gnum if any(num_close(g, p * scale, rel, abs_) for p in pnum))
        if h2:
            hit += h2
            break
    return hit / total


def _rows_match(G: list[tuple], P: list[tuple], ordered: bool, rel: float, abs_: float) -> tuple[bool, float]:
    """(all rows matched, share of gold rows matched)."""
    if ordered:
        ok = [all(_eq(a, b, rel, abs_) for a, b in zip(g, p, strict=True)) for g, p in zip(G, P, strict=False)]
        n = sum(ok)
        return n == len(G) == len(P), n / max(len(G), 1)
    # multiset: group by the exact (non-float) part, then match the float parts within each group
    gg: dict[tuple, list[tuple]] = defaultdict(list)
    pg: dict[tuple, list[tuple]] = defaultdict(list)
    for src, dst in ((G, gg), (P, pg)):
        for r in src:
            # key keeps the positions of the exact cells, so the float part lines up column by column within a group
            dst[tuple((i, x) for i, x in enumerate(r) if not isinstance(x, float))].append(tuple(x for x in r if isinstance(x, float)))
    matched = 0
    for key, gnums in gg.items():
        pnums = list(pg.get(key, []))
        gs, ps = sorted(gnums), sorted(pnums)
        if len(gs) == len(ps) and all(all(num_close(a, b, rel, abs_) for a, b in zip(x, y, strict=True))
                                      for x, y in zip(gs, ps, strict=True)):
            matched += len(gs)
            continue
        used = [False] * len(ps)  # greedy fallback (small groups)
        for x in gs:
            for j, y in enumerate(ps):
                if not used[j] and all(num_close(a, b, rel, abs_) for a, b in zip(x, y, strict=True)):
                    used[j] = True
                    matched += 1
                    break
    return matched == len(G) == len(P), matched / max(len(G), 1)


def _norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def compare_tables(gold: dict | None, pred: dict | None, opts: dict | None = None) -> dict[str, Any]:
    o = {**DEFAULT, **{k: v for k, v in (opts or {}).items() if v is not None or k == "top_k"}}
    rel, abs_ = float(o["rel_tol"]), float(o["abs_tol"])
    if not gold or gold.get("columns") is None:
        return {"match": False, "reason": "no_gold"}
    if not pred or not pred.get("columns"):
        return {"match": False, "reason": "no_result", "col_recall": 0.0, "row_recall": 0.0}
    gcols, pcols = list(gold["columns"]), list(pred["columns"])
    grows = [[canon(v) for v in r] for r in gold.get("rows") or []]
    prows = [[canon(v) for v in r] for r in pred.get("rows") or []]
    k = o.get("top_k")
    if k:
        grows = grows[:int(k)]
        prows = prows[:int(k)]
    info: dict[str, Any] = {"gold_rows": len(grows), "pred_rows": len(prows), "gold_cols": len(gcols), "pred_cols": len(pcols)}
    if pred.get("truncated"):
        info["pred_truncated"] = True
    if not o["allow_extra_columns"] and len(pcols) > len(gcols):
        return {"match": False, "reason": "extra_columns", **info, "col_recall": None, "row_recall": None}
    gv = [[r[j] for r in grows] for j in range(len(gcols))]
    pv = [[r[j] for r in prows] for j in range(len(pcols))]
    _align_years(gv, pv)
    prows = [[pv[q][i] for q in range(len(pcols))] for i in range(len(prows))]
    if len(grows) != len(prows):
        recall = [max((_value_overlap(gv[j], pv[q], rel, abs_) for q in range(len(pcols))), default=0.0) for j in range(len(gcols))]
        return {"match": False, "reason": "row_count", **info,
                "col_recall": round(sum(r >= 0.999 for r in recall) / max(len(gcols), 1), 3), "row_recall": None,
                "value_overlap": round(sum(recall) / max(len(recall), 1), 3)}
    if not grows:
        return {"match": True, "reason": "match_empty", **info, "mapping": {}, "col_recall": 1.0, "row_recall": 1.0}
    cands: list[list[tuple[int, float]]] = []
    for j in range(len(gcols)):
        cs = []
        for q in range(len(pcols)):
            sc = _column_compatible(gv[j], pv[q], rel, abs_)
            if sc is not None:
                cs.append((q, sc))
        cs.sort(key=lambda x: (_norm_name(pcols[x[0]]) != _norm_name(gcols[j]), x[1] != 1.0, x[0]))
        cands.append(cs)
    covered = sum(bool(c) for c in cands)
    col_recall = covered / max(len(gcols), 1)
    if covered < len(gcols):
        missing = [gcols[j] for j in range(len(gcols)) if not cands[j]]
        best = _best_partial(gv, pv, grows, prows, cands, o["order_matters"], rel, abs_)
        return {"match": False, "reason": "column_missing", **info, "missing_columns": missing,
                "col_recall": round(col_recall, 3), "row_recall": best}
    order = sorted(range(len(gcols)), key=lambda j: len(cands[j]))
    state = {"checks": 0, "best": 0.0, "found": None}

    def project(assign: dict[int, tuple[int, float]]) -> tuple[list[tuple], list[tuple]]:
        G = [tuple(r[j] for j in range(len(gcols))) for r in grows]
        P = [tuple((r[assign[j][0]] * assign[j][1]) if isinstance(r[assign[j][0]], float) else r[assign[j][0]]
                   for j in range(len(gcols))) for r in prows]
        return G, P

    def search(i: int, assign: dict[int, tuple[int, float]], used: set[int]) -> bool:
        if state["checks"] >= MAX_FULL_CHECKS:
            return False
        if i == len(order):
            state["checks"] += 1
            G, P = project(assign)
            ok, share = _rows_match(G, P, bool(o["order_matters"]), rel, abs_)
            if share > state["best"]:
                state["best"] = share
            if ok:
                state["found"] = dict(assign)
            return ok
        j = order[i]
        for q, sc in cands[j]:
            if q in used:
                continue
            assign[j] = (q, sc)
            used.add(q)
            if search(i + 1, assign, used):
                return True
            used.discard(q)
            del assign[j]
        return False

    if search(0, {}, set()):
        a = state["found"]
        scaled = {gcols[j]: round(1 / a[j][1], 6) for j in a if a[j][1] != 1.0}  # predicted value / gold value
        return {"match": True, "reason": "match", **info, "mapping": {gcols[j]: pcols[a[j][0]] for j in a},
                **({"scaled": scaled} if scaled else {}), "col_recall": 1.0, "row_recall": 1.0}
    reason = "values"
    if o["order_matters"]:
        # same rows in another order?
        o2 = {**o, "order_matters": False}
        if compare_tables(gold, pred, o2).get("match"):
            reason = "order"
    return {"match": False, "reason": reason, **info, "col_recall": 1.0, "row_recall": round(state["best"], 3),
            **({"search_capped": True} if state["checks"] >= MAX_FULL_CHECKS else {})}


MAX_RELABEL = 5


def relabel_check(gold: dict, pred: dict, opts: dict | None) -> dict[str, Any] | None:
    """Diagnostic only (never counted in EX): would the tables match if one predicted label column were renamed one-to-one
    into the gold labels (derived group labels such as is_late = true/false vs 'Trễ'/'Đúng hạn', delivery buckets)?
    A consistent rename cannot be told apart from a swap of two groups, so a hit is listed for review, not accepted."""
    gr, pr = gold.get("rows") or [], pred.get("rows") or []
    if not gr or len(gr) != len(pr):
        return None
    from itertools import permutations

    for j, _gc in enumerate(gold["columns"]):
        gvals = [canon(r[j]) for r in gr]
        gset = sorted({v for v in gvals if isinstance(v, tuple) and v[0] == "s"}, key=str)
        if not 2 <= len(gset) <= MAX_RELABEL or any(isinstance(v, float) for v in gvals):
            continue
        for q, _pc in enumerate(pred["columns"]):
            pvals = [canon(r[q]) for r in pr]
            pset = sorted({v for v in pvals if v is not None and not isinstance(v, float)}, key=str)
            if len(pset) != len(gset) or set(pset) & set(gset):
                continue
            if sorted(Counter(gvals).values()) != sorted(Counter(pvals).values()):
                continue
            for perm in permutations(gset):
                mp = dict(zip(pset, perm, strict=True))
                rows = [list(r) for r in pr]
                for r, v in zip(rows, pvals, strict=True):
                    r[q] = mp.get(v, v)[1] if isinstance(mp.get(v), tuple) else r[q]
                if compare_tables(gold, {**pred, "rows": rows}, opts).get("match"):
                    return {"gold_column": gold["columns"][j], "pred_column": pred["columns"][q],
                            "rename": {str(k[1]): str(v[1]) for k, v in mp.items()}}
    return None


def _best_partial(gv, pv, grows, prows, cands, ordered, rel, abs_) -> float | None:
    """Row recall over the gold columns that do have a compatible predicted column (first candidate each)."""
    js = [j for j in range(len(gv)) if cands[j]]
    if not js:
        return 0.0
    G = [tuple(r[j] for j in js) for r in grows]
    P = [tuple((r[cands[j][0][0]] * cands[j][0][1]) if isinstance(r[cands[j][0][0]], float) else r[cands[j][0][0]] for j in js)
         for r in prows]
    return round(_rows_match(G, P, ordered, rel, abs_)[1], 3)


def merge_parts(parts: list[dict]) -> dict | None:
    """Side-by-side table from the per-part results of a multi-metric answer, when every part has the same row count and
    the same leading non-numeric key columns (e.g. one row each, or one row per state each)."""
    tabs = [p for p in parts if p and p.get("columns")]
    if len(tabs) < 2 or len({len(t.get("rows") or []) for t in tabs}) != 1:
        return None

    def keycols(t: dict) -> list[int]:
        rows = t.get("rows") or []
        return [j for j in range(len(t["columns"])) if rows and not any(is_num(r[j]) for r in rows)]

    base = tabs[0]
    bk = keycols(base)
    cols = list(base["columns"])
    rows = [list(r) for r in base.get("rows") or []]
    index = {tuple(canon(r[j]) for j in bk): i for i, r in enumerate(rows)} if bk else None
    for t in tabs[1:]:
        tk = keycols(t)
        extra = [j for j in range(len(t["columns"])) if j not in tk]
        if bk and len(tk) == len(bk):
            for r in t.get("rows") or []:
                i = index.get(tuple(canon(r[j]) for j in tk)) if index is not None else None
                if i is None:
                    return None
                rows[i] += [r[j] for j in extra]
        elif not bk and not tk:
            for i, r in enumerate(t.get("rows") or []):
                rows[i] += [r[j] for j in extra]
        else:
            return None
        cols += [t["columns"][j] for j in extra]
    return {"columns": cols, "rows": rows}


def compare_any(golds: list[dict], preds: list[tuple[str, dict]], opts: dict | None) -> dict[str, Any]:
    """Best comparison of any gold reading (gold_sql, acceptable_sql…) against any candidate predicted table."""
    best: dict[str, Any] | None = None
    for gi, g in enumerate(golds):
        if not g:
            continue
        for name, p in preds:
            r = compare_tables(g, p, opts)
            r = {**r, "gold_index": gi, "candidate": name}
            if r["match"]:
                return r
            if r.get("reason") in ("column_missing", "values"):
                rl = relabel_check(g, p, opts)
                if rl:
                    r["relabel_match"] = rl
            if best is None or _rank(r) > _rank(best):
                best = r
    return best or {"match": False, "reason": "no_result", "col_recall": 0.0, "row_recall": 0.0}


def _rank(r: dict) -> tuple:
    return (r.get("col_recall") or 0.0, r.get("row_recall") or 0.0)


def table_fingerprint(t: dict | None) -> str | None:
    """Order-insensitive fingerprint of a table's values (rounded), for run-to-run consistency checks."""
    if not t or not t.get("columns"):
        return None
    rows = []
    for r in t.get("rows") or []:
        rows.append(tuple(sorted(str(round(c, 4) if isinstance(c, float) else c) for c in (canon(v) for v in r))))
    c = Counter(rows)
    import hashlib

    return hashlib.sha1(repr(sorted(c.items())).encode()).hexdigest()[:16]
