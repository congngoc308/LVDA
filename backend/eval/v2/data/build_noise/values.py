"""Meaning invariants checked on every generated variant (dev and test alike).

`values(text)` reads every number, date, month, quarter and year written in a question, in the clean forms of the
source sets and in every rendering the date/number operator produces ('t6/18', 'q2/18', 'năm 17', '1k5', '2tr',
'R$500', '>= 3 món' ...), as a multiset of canonical tuples. A variant passes when its multiset equals its parent's:
no number or period was changed, dropped or added (a Telex/VNI residue word such as 'tha1ng' is not a number, and a
teencode letter next to a number that a reader could take for a month, 't 5', fails the check on purpose).
"""

from __future__ import annotations

import re
from collections import Counter

import lexicon as L
import vn

ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4}
VNI_WORD = re.compile(r"\S*(?:[a-z][1-9][a-z]|[aeiouy][1-9])\S*")


def _y(s: str) -> int:
    y = int(s)
    return 2000 + y if y < 100 else y


def _q(s: str) -> int:
    return ROMAN.get(s, None) or int(s)


def _n(s: str) -> float:
    s = s.strip()
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", s):
        return float(s.replace(".", ""))
    return float(s.replace(",", "."))


PATTERNS = [
    ("date", re.compile(r"(?<![\d.])(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})(?![\d])"),
     lambda g: ("date", int(g[0]), int(g[1]), _y(g[2]))),
    ("quarter_year", re.compile(r"(?<![a-z])(?:quy|qui|q)\s*(iv|i{1,3}|[1-4])\s*(?:/|-|\s+nam\s+|\s+)\s*(\d{4}|\d{2})(?![\d/])"),
     lambda g: ("quarter", _q(g[0]), _y(g[1]))),
    ("month_year", re.compile(r"(?<![a-z])(?:thang|thg|th|t)\s*\.?\s*(\d{1,2})\s*(?:/|-|\.|\s+nam\s+|\s+)\s*(\d{4}|\d{2})(?![\d/])"),
     lambda g: ("month", int(g[0]), _y(g[1]))),
    ("month_year_bare", re.compile(r"(?<![\d/.\-])(\d{1,2})[/\-](\d{4})(?![\d])"), lambda g: ("month", int(g[0]), int(g[1]))),
    ("dm", re.compile(r"(?<![\d/.])(\d{1,2})[/.\-](\d{1,2})(?![\d/.])"), lambda g: ("daymonth", int(g[0]), int(g[1]))),
    ("quarter", re.compile(r"(?<![a-z])(?:quy|qui|q)\s*(iv|i{1,3}|[1-4])(?![\d/a-z])"), lambda g: ("quarter", _q(g[0]), None)),
    ("month", re.compile(r"(?<![a-z])(?:thang|thg|th|t)\s*(\d{1,2})(?![\d/])"), lambda g: ("month", int(g[0]), None)),
    ("year", re.compile(r"(?<![a-z])nam\s+(\d{4}|\d{2})(?![\d/])"), lambda g: ("year", _y(g[0]))),
    ("year_bare", re.compile(r"(?<![\d.,])((?:19|20)\d{2})(?![\d.,])"), lambda g: ("year", int(g[0]))),
    ("million", re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:trieu|tr|cu)(?![a-z])"), lambda g: ("n", _n(g[0]) * 1e6)),
    ("billion", re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:ty|ti|toi)(?![a-z])"), lambda g: ("n", _n(g[0]) * 1e9)),
    ("k_half", re.compile(r"(\d+)k(\d)(?![\d])"), lambda g: ("n", float(g[0]) * 1000 + float(g[1]) * 100)),
    ("thousand", re.compile(r"(\d+)\s*(?:k|nghin|ngan)(?![a-z\d])"), lambda g: ("n", float(g[0]) * 1000)),
    ("money_dots", re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{3})+)(?![\d])"), lambda g: ("n", _n(g[0]))),
    ("number", re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)?)(?![\d])"), lambda g: ("n", _n(g[0]))),
]


def normalise(text: str) -> str:
    s = vn.strip_all(vn.nfc(text)).lower()
    s = VNI_WORD.sub(" ", s)
    return s


def values(text: str) -> Counter:
    s = normalise(text)
    out: Counter = Counter()
    for _, rx, fn in PATTERNS:
        def sub(m):
            out[fn(m.groups())] += 1
            return " " * len(m.group(0))
        s = rx.sub(sub, s)
    return out


def check(clean: str, noisy: str, edits: list[dict]) -> list[str]:
    """Problems of a variant (empty list = passes)."""
    problems = []
    if vn.nfc(noisy).strip() == vn.nfc(clean).strip():
        problems.append("unchanged")
    vc, vn_ = values(clean), values(noisy)
    if vc != vn_:
        problems.append(f"values {dict(vc - vn_)} -> {dict(vn_ - vc)}")
    for e in edits:
        src = vn.nfc(str(e.get("from", ""))).lower()
        if src in L.NEGATION and e["op"] not in ("abbrev_teencode", "telex_residue", "vni_residue",
                                                  "drop_some_diacritics", "strip_diacritics", "casing"):
            problems.append(f"negation touched by {e['op']}")
        if e["op"] == "telegraphic" and src in L.NEGATION | L.CRITICAL:
            problems.append(f"telegraphic dropped '{src}'")
    if not noisy.strip():
        problems.append("empty")
    return problems
