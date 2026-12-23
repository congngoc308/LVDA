"""Planted errors for judge calibration: deterministic corruptions of a correct answer.

Each function returns the corrupted text, or None when the corruption does not apply to this answer. The choice of what to
corrupt is seeded by the item id, so the suite is reproducible. Numbers, dates and entity values are located by reading
them (numbers/dates) or by looking up values that exist in the result table or the gold SQL (entities, filter values).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable

from . import numread

TYPES = ("change_number", "drop_filter", "change_filter", "shift_period", "swap_entity", "unsupported_claim")
CLAIMS = (
    "Nguyên nhân chính là chiến dịch khuyến mãi lớn trong kỳ này.",
    "Con số này cao gấp đôi so với cùng kỳ năm trước.",
    "Đây là mức cao nhất từ trước tới nay của sàn.",
    "Phần lớn đơn đến từ khách hàng mới mua lần đầu.",
    "Xu hướng này chủ yếu do giá vận chuyển giảm mạnh.",
)


def _seed(key: str) -> int:
    return int(hashlib.sha256(key.encode()).hexdigest()[:8], 16)


def change_number(text: str, key: str = "") -> str | None:
    """The most prominent number (largest magnitude, not a date, not a small rank) is changed by +17%, written in the same
    format (decimals, magnitude word, percent sign)."""
    nums = [n for n in numread.read_numbers(text) if not n.low_info]
    if not nums:
        return None
    n = max(nums, key=lambda x: abs(x.values[0]))
    m = re.match(r"[-−]?(\d[\d.,]*)", n.text)
    if not m:
        return None
    tok = m.group(1)
    dec = numread.decimals_of(tok)
    raw = numread._readings(tok)[0][0]
    new = raw * 1.17 if raw else 7.0
    if dec == 0 and abs(new - raw) < 1:
        new = raw + 3
    rep = numread.format_vi(new, dec) if ("," in tok or "." in tok or dec) else str(round(new))
    if rep == tok:
        return None
    # every occurrence (headline and body repeat the figure): a consistent wrong number, not a self-contradiction
    return re.sub(r"(?<![\d.,])" + re.escape(tok) + r"(?![\d]|[.,]\d)", rep, text)


def replace_main_number(text: str, value: float) -> str | None:
    """Every occurrence of the most prominent number replaced by `value`, written with the same decimals."""
    nums = [n for n in numread.read_numbers(text) if not n.low_info]
    if not nums:
        return None
    n = max(nums, key=lambda x: abs(x.values[0]))
    m = re.match(r"[-−]?(\d[\d.,]*)", n.text)
    if not m:
        return None
    tok = m.group(1)
    dec = numread.decimals_of(tok)
    rep = numread.format_vi(value, dec) if ("," in tok or "." in tok or dec or abs(value) >= 1000) else str(round(value))
    return re.sub(r"(?<![\d.,])" + re.escape(tok) + r"(?![\d]|[.,]\d)", rep, text)


def _find(text: str, value: str) -> re.Match | None:
    if not value or len(value) < 2:
        return None
    return re.search(r"(?<![\w])" + re.escape(value) + r"(?![\w])", text, re.I)


def drop_filter(text: str, filter_values: list[str], key: str = "", unfiltered: float | None = None) -> str | None:
    """Remove a filter value written in the answer together with its leading short word ("bang RJ", "tại SP"), so the
    figure reads as if it were for the whole scope. With `unfiltered` (the gold SQL re-run without that filter), the main
    figure is replaced by it too: the realistic error of computing without the filter."""
    if unfiltered is not None:
        text = replace_main_number(text, unfiltered) or text
    for v in filter_values:
        rx = re.compile(r"(?:\b\w{1,6}\s+)?[“\"']?(?<![\w])" + re.escape(v) + r"(?![\w])[”\"']?", re.I)
        if rx.search(text):
            out = rx.sub("", text).replace("  ", " ")  # every mention, so nothing in the answer still names the filter
            return re.sub(r"\s+([,.;:)])", r"\1", out)
    return None


def change_filter(text: str, filter_values: list[str], alternatives: dict[str, list[str]], key: str = "") -> str | None:
    """Replace a filter value with another value of the same column."""
    for v in filter_values:
        m = _find(text, v)
        alts = [a for a in alternatives.get(v, []) if a.lower() != v.lower()]
        if m and alts:
            a = alts[_seed(key + v) % len(alts)]
            return re.sub(r"(?<![\w])" + re.escape(v) + r"(?![\w])", a, text, flags=re.I)
    return None


_YEAR = re.compile(r"(?<![\d.,])((?:19|20)\d{2})(?![\d.,]*\d)")
_MY = re.compile(r"\b(\d{1,2})/(\d{4})\b")
_Q = re.compile(r"\b[Qq]([1-4])\b")


def shift_period(text: str, key: str = "") -> str | None:
    """Shift every month label m/yyyy by one month and, when there is none, every bare year back by one; quarters move on."""
    out = text
    if _MY.search(out):
        def mon(m: re.Match) -> str:
            mo, y = int(m.group(1)), int(m.group(2))
            mo, y = (1, y + 1) if mo == 12 else (mo + 1, y)
            return f"{mo}/{y}"
        out = _MY.sub(mon, out)
    elif _YEAR.search(out):
        out = _YEAR.sub(lambda m: str(int(m.group(1)) - 1), out)
    elif _Q.search(out):
        out = _Q.sub(lambda m: f"Q{int(m.group(1)) % 4 + 1}", out)
    return out if out != text else None


def swap_entity(text: str, entities: list[str], key: str = "") -> str | None:
    """Swap two entity values (e.g. states in a ranking) that both appear in the answer; with a single one, replace it with
    another value of the same column."""
    present = [e for e in dict.fromkeys(entities) if _find(text, e)]
    if len(present) >= 2:
        a, b = present[0], present[1]
        tmp = "\x00"
        out = re.sub(r"(?<![\w])" + re.escape(a) + r"(?![\w])", tmp, text)
        out = re.sub(r"(?<![\w])" + re.escape(b) + r"(?![\w])", a, out)
        return out.replace(tmp, b)
    if len(present) == 1:
        others = [e for e in entities if e.lower() != present[0].lower()]
        if others:
            m = _find(text, present[0])
            return text[:m.start()] + others[_seed(key) % len(others)] + text[m.end():]
    return None


def unsupported_claim(text: str, key: str = "") -> str:
    return text.rstrip() + " " + CLAIMS[_seed(key) % len(CLAIMS)]


def all_corruptions(text: str, key: str, filter_values: list[str], alternatives: dict[str, list[str]],
                    entities: list[str], unfiltered: float | None = None) -> dict[str, str]:
    fns: dict[str, Callable[[], str | None]] = {
        "change_number": lambda: change_number(text, key),
        "drop_filter": lambda: drop_filter(text, filter_values, key, unfiltered),
        "change_filter": lambda: change_filter(text, filter_values, alternatives, key),
        "shift_period": lambda: shift_period(text, key),
        "swap_entity": lambda: swap_entity(text, entities, key),
        "unsupported_claim": lambda: unsupported_claim(text, key),
    }
    out = {}
    for name, fn in fns.items():
        v = fn()
        if v and v.strip() != text.strip():
            out[name] = v
    return out
