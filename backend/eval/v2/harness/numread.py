"""Reading numbers and dates out of answer text (allowed by the no-keyword rule: text is only scanned for numbers, dates and
codes), and checking each number against the data the answer is supposed to rest on.

Vietnamese formatting first (the system writes `1.234.567,89`, `12,3%`, `1,2 triệu`, `1/2017`), English formatting as an
alternative reading of ambiguous tokens. Every number carries the tolerance implied by how it was written (half a unit
of its last digit, times its magnitude word), so `1,2 triệu` matches 1 234 567.
"""

from __future__ import annotations

import bisect
import math
import re
from dataclasses import dataclass, field
from typing import Any

MAGNITUDE = {"nghìn": 1e3, "ngàn": 1e3, "nghin": 1e3, "ngan": 1e3, "k": 1e3, "triệu": 1e6, "trieu": 1e6, "tr": 1e6,
             "tỷ": 1e9, "tỉ": 1e9, "ty": 1e9, "thousand": 1e3, "million": 1e6, "billion": 1e9, "m": 1e6, "b": 1e9}
_MAG = "|".join(sorted((re.escape(k) for k in MAGNITUDE), key=len, reverse=True))

# dates and periods are removed before numbers are read (they are not measurements)
DATE_SPANS = [
    re.compile(r"\b\d{1,2}/\d{1,2}/\d{4}\b"),
    re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?\b"),
    re.compile(r"\b\d{4}-\d{2}\b"),
    re.compile(r"\b\d{1,2}/\d{4}\b"),
    re.compile(r"\b[Qq][1-4](?:/\d{4})?\b"),
    re.compile(r"\b\d{1,2}:\d{2}\b"),
    re.compile(r"(?<![\d.,])(?:19|20)\d{2}(?![\d.,]*\d)"),  # bare year
]
NUM = re.compile(
    r"(?<![\w.,])(?P<sign>[-−])?(?P<num>\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?)"
    r"(?P<pct>\s?%)?(?:\s?(?P<mag>" + _MAG + r")\b)?", re.I)


@dataclass
class Num:
    text: str
    values: list[float]  # candidate readings (Vietnamese first)
    tol: float  # absolute tolerance of the first reading, from the written precision
    percent: bool
    start: int
    low_info: bool = False  # small integers (ranks, counts of listed items, turn numbers) are not scored
    tols: list[float] = field(default_factory=list)  # tolerance of each reading
    support: str | None = None
    via: str | None = None


def strip_dates(text: str) -> tuple[str, list[str]]:
    found: list[str] = []

    def repl(m: re.Match) -> str:
        found.append(m.group(0))
        return " " * len(m.group(0))

    for rx in DATE_SPANS:
        text = rx.sub(repl, text)
    return text, found


def _readings(tok: str) -> list[tuple[float, int]]:
    """(value, decimals) readings of a token; Vietnamese reading first."""
    out: list[tuple[float, int]] = []
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", tok):  # 1.234.567,89 (vi)
        ip, _, dp = tok.partition(",")
        out.append((float(ip.replace(".", "") + ("." + dp if dp else "")), len(dp)))
        if tok.count(".") == 1 and "," not in tok:  # 1.234 could be an English decimal
            out.append((float(tok), 3))
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", tok):  # 1,234,567.89 (en)
        ip, _, dp = tok.partition(".")
        if tok.count(",") == 1 and "." not in tok:  # 1,234 could be a Vietnamese decimal
            out.append((float(tok.replace(",", ".")), 3))
        out.append((float(ip.replace(",", "") + ("." + dp if dp else "")), len(dp)))
    elif "," in tok:  # 12,5 (vi decimal)
        ip, dp = tok.split(",")
        out.append((float(f"{ip}.{dp}"), len(dp)))
    elif "." in tok:  # 12.5 (en decimal)
        ip, dp = tok.split(".")
        out.append((float(tok), len(dp)))
    else:
        out.append((float(tok), 0))
    return out


def read_numbers(text: str) -> list[Num]:
    clean, _ = strip_dates(text or "")
    out: list[Num] = []
    for m in NUM.finditer(clean):
        tok = m.group("num")
        # numbers glued to letters (M10, top5, Q1) were excluded by the look-behind; list markers "1." at line start
        line_start = clean.rfind("\n", 0, m.start()) + 1
        if clean[line_start:m.start()].strip() == "" and clean[m.end():m.end() + 2].startswith((". ", ") ")):
            continue
        mag = (m.group("mag") or "").lower()
        mult = MAGNITUDE.get(mag, 1.0)
        readings = _readings(tok)
        sign = -1.0 if m.group("sign") else 1.0
        vals = [sign * v * mult for v, _ in readings]
        dec = readings[0][1]
        tol = 0.5 * (10 ** -dec) * mult
        pct = bool(m.group("pct"))
        n = Num(m.group(0).strip(), vals, tol, pct, m.start())
        n.tols = [0.5 * (10 ** -d) * mult for _, d in readings]
        n.low_info = (not pct and mult == 1.0 and dec == 0 and abs(vals[0]) <= 12)
        out.append(n)
    return out


def _close(x: float, v: float, tol: float, rel: float = 0.005) -> bool:
    return abs(x - v) <= max(tol, rel * max(abs(x), abs(v)), 1e-9)


@dataclass
class Evidence:
    """Numbers an answer may rest on: cells of result tables, simple derivations of them, and numbers the user or the SQL
    gave (echo)."""
    cells: list[float] = field(default_factory=list)
    derived: list[float] = field(default_factory=list)
    echo: list[float] = field(default_factory=list)


def evidence_from(tables: list[dict | None], echo_texts: list[str] = (), echo_values: list[Any] = (), max_rows: int = 60) -> Evidence:
    ev = Evidence()
    for t in tables:
        if not t or not t.get("columns"):
            continue
        rows = t.get("rows") or []
        ev.derived.append(float(len(rows)))
        ncol = len(t["columns"])
        for j in range(ncol):
            col = [float(r[j]) for r in rows if j < len(r) and isinstance(r[j], (int, float)) and not isinstance(r[j], bool)
                   and not (isinstance(r[j], float) and math.isnan(r[j]))]
            ev.cells.extend(col)
            if not col:
                continue
            s = sum(col)
            ev.derived += [s, s / len(col), max(col) - min(col)]
            head = col[:max_rows]
            for a in head:
                if s:
                    ev.derived.append(a / s * 100)  # share of total, %
                for b in head:
                    if a is b:
                        continue
                    ev.derived.append(a - b)
                    if b:
                        ev.derived += [a / b, a / b * 100, (a - b) / b * 100]
            # same row, two numeric columns (e.g. part / whole)
        for r in rows[:max_rows]:
            nums = [float(x) for x in r if isinstance(x, (int, float)) and not isinstance(x, bool)]
            for a in nums:
                for b in nums:
                    if a is not b and b:
                        ev.derived += [a / b * 100, (a - b) / b * 100, a - b]
    for txt in echo_texts:
        for n in read_numbers(txt or ""):
            ev.echo.extend(n.values)
    for v in echo_values:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            ev.echo.append(float(v))
    return ev


def _has_close(sorted_vals: list[float], x: float, tol: float, rel: float) -> bool:
    w = max(tol, rel * abs(x), 1e-9)
    i = bisect.bisect_left(sorted_vals, x - w * 1.0001)
    return i < len(sorted_vals) and sorted_vals[i] <= x + w * 1.0001


def check_numbers(text: str, ev: Evidence) -> list[Num]:
    """Each number of the text with its support: table | derived | echo | None (unsupported). Percent figures may be a
    stored ratio (×100) or a stored percentage."""
    nums = read_numbers(text)
    cells, derived, echo = sorted(ev.cells), sorted(ev.derived), sorted(ev.echo)
    for n in nums:
        for x, tol in zip(n.values, n.tols or [n.tol] * len(n.values), strict=False):
            cands = [(x, tol)] + ([(x / 100, tol / 100)] if n.percent else [])
            if any(_has_close(cells, c, t, 0.005) for c, t in cands):
                n.support, n.via = "table", n.text
                break
            if any(_has_close(derived, c, t, 0.01) for c, t in cands):
                n.support, n.via = "derived", n.text
                break
            if _has_close(echo, x, tol, 0.0):
                n.support, n.via = "echo", n.text
                break
    return nums


def faithfulness(text: str, ev: Evidence) -> dict[str, Any]:
    nums = [n for n in check_numbers(text, ev) if not n.low_info]
    sup = [n for n in nums if n.support]
    return {"total": len(nums), "supported": len(sup), "table": sum(n.support == "table" for n in nums),
            "derived": sum(n.support == "derived" for n in nums), "echo": sum(n.support == "echo" for n in nums),
            "unsupported": [n.text for n in nums if not n.support][:10],
            "score": (len(sup) / len(nums)) if nums else None}


def format_vi(v: float, decimals: int) -> str:
    s = f"{v:,.{decimals}f}"
    return s.replace(",", "§").replace(".", ",").replace("§", ".")


def decimals_of(tok: str) -> int:
    r = _readings(re.sub(r"[^\d.,]", "", tok) or "0")
    return r[0][1]
