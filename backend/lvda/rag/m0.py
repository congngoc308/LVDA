"""M0 Chuẩn hóa, phân tích câu hỏi và giải tham chiếu (v2, mục 2).

  M0.1 Chuẩn hóa kép NFC / ASCII (cùng độ dài để vị trí khớp trên hai luồng trùng nhau), chuẩn hóa số tiền.
  M0.2 Aho-Corasick quét cả hai luồng, lọc Greedy Longest-Span không chồng lấn, kiểm ranh giới từ.
  M0.3 Vietnamese Temporal PCFG: cây ngữ pháp Grain + Offset + ToDate + Compare, neo theo anchor_now của database.
  M0.4 Value spotter: luật hình thức (số, tiền, email, SĐT → cờ PII) + n-gram 1–4 âm tiết qua MinHash LSH.
  M0.5 Giải tham chiếu: dùng câu tự đủ nghĩa của bộ nhớ hội thoại (lvda.rag.memory) nếu có; dự phòng là Slot-Delta (0 LLM)
       hoặc Standalone Rewriter (LLM-nhanh) trên turn_memory.
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from pydantic import BaseModel

from lvda.agent.nlu import BR_STATES, DIMENSIONS, parse_threshold
from lvda.rag.gateway import GatewayUnavailable, get_gateway, wrap_data
from lvda.rag.index import Lexicon, lexicon, minhash

STOPWORDS = set("cua o tai trong cho va la co bao nhieu nhung cac the thi sao nao duoc voi theo mot tung moi khong di xem "
                "hay giup toi minh ban hoi bang nam thang quy tuan ngay gi".split())


# ------------------------------------------------------------------ M0.1
def _money(m: re.Match) -> str:
    num = float(m.group(1).replace(",", "."))
    unit = m.group(2)
    mult = {"k": 1e3, "nghin": 1e3, "nghìn": 1e3, "tr": 1e6, "trieu": 1e6, "triệu": 1e6, "ty": 1e9, "tỷ": 1e9, "tỉ": 1e9}[unit]
    return str(int(num * mult))


def normalize(question: str) -> tuple[str, str]:
    """(question_norm có dấu NFC, question_ascii không dấu) có cùng độ dài ký tự."""
    s = unicodedata.normalize("NFC", question)
    s = "".join(ch for ch in s if unicodedata.category(ch)[0] != "C" or ch in "\n\t")
    s = re.sub(r"(\d+(?:[.,]\d+)?)\s*(k|nghìn|nghin|tr|triệu|trieu|tỷ|tỉ|ty)\b", _money, s, flags=re.I)
    s = re.sub(r"([,;:!?()])", r" \1 ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # mã viết hoa ("SP", "RJ", "DT") thường là giá trị trong dữ liệu (mã bang, mã kho), không phải từ viết tắt khi chat:
    # chỉ mở rộng khi người dùng không gõ toàn chữ hoa
    s = SLANG_RE_CI.sub(lambda m: m.group(0) if len(m.group(0)) > 1 and m.group(0).isupper() else SLANG[m.group(0).lower()], s)
    s = s.lower()
    ascii_ = "".join(_ascii_char(c) for c in s)
    return s, ascii_


# viết tắt khi chat; chỉ thay cả từ đứng riêng (số tiền “10k” đã đổi ở trên nên “k” còn lại là “không”)
SLANG = {"j": "gì", "k": "không", "ko": "không", "hok": "không", "hông": "không", "khum": "không",
         "dc": "được", "đc": "được", "bn": "bao nhiêu", "bnh": "bao nhiêu", "ntn": "như thế nào", "sp": "sản phẩm",
         "vs": "với", "nhiu": "nhiêu", "mn": "mọi người", "ng": "người", "nhìu": "nhiều", "dt": "doanh thu"}
SLANG_RE = re.compile(r"(?<![\w.])(" + "|".join(sorted(map(re.escape, SLANG), key=len, reverse=True)) + r")(?![\w.])")
SLANG_RE_CI = re.compile(SLANG_RE.pattern, re.I)


def _ascii_char(c: str) -> str:
    if c in "đĐ":
        return "d"
    base = unicodedata.normalize("NFD", c)[0]
    return base if len(base) == 1 else c


# ------------------------------------------------------------------ M0.2
@dataclass
class Span:
    start: int
    end: int
    text: str
    hits: list[dict[str, Any]]


def scan(lx: Lexicon, norm: str, ascii_: str) -> list[Span]:
    found: list[Span] = []
    for stream in (norm, ascii_):
        for end, (form, hits) in lx.automaton.iter(stream):
            start = end - len(form) + 1
            before = stream[start - 1] if start > 0 else " "
            after = stream[end + 1] if end + 1 < len(stream) else " "
            if before.isalnum() or after.isalnum():
                continue
            found.append(Span(start, end + 1, norm[start:end + 1], hits))
    # Greedy Longest-Span: dài trước, không chồng lấn
    found.sort(key=lambda s: (-(s.end - s.start), s.start))
    taken: list[Span] = []
    for s in found:
        if all(s.end <= t.start or s.start >= t.end for t in taken):
            taken.append(s)
    return sorted(taken, key=lambda s: s.start)


# ------------------------------------------------------------------ M0.3 Temporal PCFG
GRAIN = {"ngay": "day", "tuan": "week", "thang": "month", "quy": "quarter", "nam": "year"}
GRAIN_VI = {"day": "ngày", "week": "tuần", "month": "tháng", "quarter": "quý", "year": "năm"}


def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, min(d.day, calendar.monthrange(d.year + y, m + 1)[1]))


def _period(grain: str, anchor: date, offset: int) -> tuple[date, date]:
    """Kỳ lịch chứa anchor, dịch `offset` kỳ."""
    if grain == "day":
        s = anchor + timedelta(days=offset)
        return s, s + timedelta(days=1)
    if grain == "week":
        s = anchor - timedelta(days=anchor.weekday()) + timedelta(weeks=offset)
        return s, s + timedelta(days=7)
    if grain == "month":
        s = _add_months(date(anchor.year, anchor.month, 1), offset)
        return s, _add_months(s, 1)
    if grain == "quarter":
        s = _add_months(date(anchor.year, (anchor.month - 1) // 3 * 3 + 1, 1), 3 * offset)
        return s, _add_months(s, 3)
    s = date(anchor.year + offset, 1, 1)
    return s, date(s.year + 1, 1, 1)


def _label(grain: str, s: date, e: date, kind: str) -> str:
    if kind == "rolling":
        return f"{(e - s).days} ngày tới {(e - timedelta(days=1)).strftime('%d/%m/%Y')}"
    if kind == "todate":
        return f"từ {s.strftime('%d/%m/%Y')} đến {(e - timedelta(days=1)).strftime('%d/%m/%Y')}"
    if grain == "month":
        return f"tháng {s.month}/{s.year}"
    if grain == "quarter":
        return f"quý {(s.month - 1) // 3 + 1}/{s.year}"
    if grain == "year":
        return f"năm {s.year}"
    if grain == "week":
        return f"tuần từ {s.strftime('%d/%m/%Y')}"
    if grain == "range":
        return f"từ {s.strftime('%d/%m/%Y')} đến {(e - timedelta(days=1)).strftime('%d/%m/%Y')}"
    return s.strftime("%d/%m/%Y")


def _span(grain: str, s: date, e: date, kind: str = "calendar") -> dict[str, Any]:
    return {"kind": grain if grain != "range" else "range", "grain": grain, "start": s.isoformat(), "end": e.isoformat(),
            "label": _label(grain, s, e, kind), "window": kind}


# Luật sinh (có trọng số): mỗi luật là (regex trên bản không dấu, hàm dựng, trọng số). Parser chọn cây có tổng trọng số
# cao nhất trong các phân tích không chồng lấn — đủ cho ngữ pháp thời gian hữu hạn của tiếng Việt.
NUM = r"(\d{1,2})"
S = r"\s*"
YEAR = r"(\d{4})"
RULES: list[tuple[str, str, float]] = [
    (rf"tu {NUM}/{NUM}/{YEAR} den {NUM}/{NUM}/{YEAR}", "abs_range", 1.0),
    # “từ đầu 2024 tới nay”, “từ tháng 3/2024 đến nay”, “từ 2024 đến 2025”, “từ quý 2/2024 đến hết 2025”
    (rf"tu (?:dau )?(?:nam |thang |quy )?(?:{NUM}{S}(?:/|-|nam){S})?{YEAR} (?:den|toi|cho den)(?: het)? "
     rf"(?:nay|hien tai|bay gio|(?:nam |thang |quy )?(?:{NUM}{S}(?:/|-|nam){S})?{YEAR})", "open_range", 1.0),
    (rf"tu thang {NUM} (?:den|toi|-) thang {NUM}(?:{S}(?:/|-|nam){S}{YEAR})?", "month_range", 1.0),
    (rf"thang {NUM}\s*(?:/|-|nam)\s*{YEAR}", "month_year", 0.95),
    (rf"(?:ngay )?{NUM}/{NUM}/{YEAR}", "day_abs", 0.92),
    (rf"quy {NUM}\s*(?:/|-|nam)\s*{YEAR}", "quarter_year", 0.95),
    (rf"(?:nua dau|6 thang dau) nam {YEAR}", "h1", 0.9),
    (rf"(?:nua cuoi|6 thang cuoi) nam {YEAR}", "h2", 0.9),
    (rf"nam {YEAR}", "year", 0.9),
    (rf"(?<![\d/]){NUM}/{YEAR}", "month_year", 0.8),
    (r"dau (thang|quy|nam) (?:den nay|toi nay|den hien tai)", "todate", 0.9),
    (r"(\d{1,3}) (ngay|tuan|thang) (?:qua|gan nhat|gan day|vua qua|truoc)", "rolling", 0.9),
    (r"(ngay|tuan|thang|quy|nam) truoc nua", "offset2", 0.9),
    (r"nam kia", "year_offset2", 0.9),
    (r"hom kia", "day_offset2", 0.9),
    (r"(ngay|tuan|thang|quy|nam) (nay|hien tai)", "offset0", 0.85),
    (r"(ngay|tuan|thang|quy|nam) (truoc|roi|vua roi|ngoai)", "offset1", 0.85),
    (r"hom nay", "today", 0.85),
    (r"hom qua", "yesterday", 0.85),
    (rf"thang {NUM}(?!\d)", "month_only", 0.6),
    (rf"quy {NUM}(?!\d)", "quarter_only", 0.6),
]
COMPARE_RULES = [
    (r"(?:so voi )?cung ky(?: nam (?:truoc|ngoai))?", "yoy"),
    (r"so voi (?:ky|thang|quy|nam|tuan) (?:truoc|lien truoc)", "pop"),
    (r"so voi (?:ky )?lien truoc", "pop"),
]
VAGUE = r"\b(gan day|dao nay|moi day|thoi gian qua|hoi truoc)\b"
# hỏi mức thay đổi: cần kỳ liền trước để so, kể cả khi câu không nói "so với tháng trước"
CHANGE_RE = re.compile(r"\b(tang|giam) (bao nhieu|bn|may|them bao nhieu|di bao nhieu|hay giam|hay tang|nhieu khong|it khong)\b"
                       r"|\b(thay doi|chenh lech|bien dong|tang truong|suy giam) (bao nhieu|the nao|ra sao|nhu the nao|nhu nao|ntn)\b"
                       r"|\b(tang|giam) (so voi|bao nhieu phan tram|may phan tram|bao nhieu %)"
                       r"|\b(growth|change|increase|decrease|delta)\b")


def parse_time(ascii_: str, anchor: date) -> dict[str, Any]:
    """Trả {main, compare, grain, ambiguous, spans}."""
    parses: list[tuple[int, int, float, dict[str, Any]]] = []
    for pattern, rule, w in RULES:
        for m in re.finditer(rf"(?<![a-z]){pattern}", ascii_):
            node = _build(rule, m, anchor)
            if node:
                parses.append((m.start(), m.end(), w * (m.end() - m.start()), node))
    parses.sort(key=lambda p: -p[2])
    chosen: list[tuple[int, int, float, dict[str, Any]]] = []
    for p in parses:
        if all(p[1] <= c[0] or p[0] >= c[1] for c in chosen):
            chosen.append(p)
    chosen.sort(key=lambda p: p[0])
    out: dict[str, Any] = {"main": None, "compare": None, "grain": None, "ambiguous": False, "spans": []}
    if chosen:
        main = chosen[0][3]
        out.update(main=main, grain=main["grain"], spans=[(c[0], c[1]) for c in chosen])
        if len(chosen) >= 2:
            (_, e1, _, a1), (s2, _, _, a2) = chosen[0], chosen[1]
            if a1["grain"] == a2["grain"] and a1["grain"] in ("year", "quarter", "month") and a1["start"] != a2["start"] \
                    and re.fullmatch(r"\s*(va|voi|so voi|,|va so voi)\s*", ascii_[e1:s2]):
                # “năm 2024 và năm 2025”: hai kỳ cùng loại đặt cạnh nhau → kỳ sau là kỳ chính, kỳ trước là kỳ so sánh
                late, early = (a2, a1) if a2["start"] > a1["start"] else (a1, a2)
                out.update(main=late, compare={**early, "compare_kind": "pair"})
                return out
    for pattern, kind in COMPARE_RULES:
        m = re.search(pattern, ascii_)
        if m:
            out["spans"].append((m.start(), m.end()))
            if out["main"]:
                out["compare"] = _shift(out["main"], kind)
            break
    if out["main"] is None and re.search(VAGUE, ascii_):
        out["ambiguous"] = True
    return out


def _point(txt: str, end: bool) -> date | None:
    """Một mốc trong khoảng: năm, tháng/năm, quý/năm. end=True: ngày ngay sau mốc (mốc được tính trọn)."""
    m = re.search(r"(thang|quy)?\s*(?:(\d{1,2})\s*(?:/|-|nam)\s*)?(\d{4})", txt)
    if not m:
        return None
    unit, n, y = m.group(1), m.group(2), int(m.group(3))
    if n and unit == "quy" and 1 <= int(n) <= 4:
        s = date(y, (int(n) - 1) * 3 + 1, 1)
        return _add_months(s, 3) if end else s
    if n and 1 <= int(n) <= 12:
        s = date(y, int(n), 1)
        return _add_months(s, 1) if end else s
    return date(y + 1, 1, 1) if end else date(y, 1, 1)


def _open_range(txt: str, anchor: date) -> dict[str, Any] | None:
    left, right = re.split(r" (?:den|toi|cho den)(?: het)? ", txt, maxsplit=1)
    s = _point(left, end=False)
    if s is None:
        return None
    if re.fullmatch(r"(nay|hien tai|bay gio)", right.strip()):
        e = anchor + timedelta(days=1)
        sp = _span("range", s, e, "todate")
        sp["label"] = f"từ {s.month}/{s.year} đến nay" if s.month != 1 else f"từ đầu {s.year} đến nay"
        return sp
    e = _point(right, end=True)
    return _span("range", s, e) if e and e > s else None


def _build(rule: str, m: re.Match, anchor: date) -> dict[str, Any] | None:
    g = m.groups()
    try:
        if rule == "abs_range":
            s = date(int(g[2]), int(g[1]), int(g[0]))
            e = date(int(g[5]), int(g[4]), int(g[3])) + timedelta(days=1)
            return _span("range", s, e) if e > s else None
        if rule == "open_range":
            return _open_range(m.group(0), anchor)
        if rule == "day_abs":
            d = date(int(g[2]), int(g[1]), int(g[0]))
            return _span("day", d, d + timedelta(days=1))
        if rule == "month_year":
            mo, y = int(g[0]), int(g[1])
            return _span("month", *_period("month", date(y, mo, 1), 0)) if 1 <= mo <= 12 else None
        if rule == "quarter_year":
            q, y = int(g[0]), int(g[1])
            return _span("quarter", *_period("quarter", date(y, (q - 1) * 3 + 1, 1), 0)) if 1 <= q <= 4 else None
        if rule in ("h1", "h2"):
            y = int(g[0])
            s = date(y, 1 if rule == "h1" else 7, 1)
            sp = _span("range", s, _add_months(s, 6))
            sp["label"] = f"{'nửa đầu' if rule == 'h1' else 'nửa cuối'} năm {y}"
            return sp
        if rule == "year":
            return _span("year", *_period("year", date(int(g[0]), 1, 1), 0))
        if rule == "todate":
            grain = GRAIN[g[0]]
            s, _ = _period(grain, anchor, 0)
            return _span(grain, s, anchor + timedelta(days=1), "todate") | {"todate": grain, "rel": {"kind": "todate", "grain": grain}}
        if rule == "rolling":
            n, grain = int(g[0]), GRAIN[g[1]]
            days = n if grain == "day" else n * 7 if grain == "week" else None
            e = anchor + timedelta(days=1)
            s = e - timedelta(days=days) if days else _add_months(e, -n)
            return _span(grain, s, e, "rolling") | {"rel": {"kind": "rolling", "n": n, "grain": grain}}
        if rule == "month_range":
            a, b = int(g[0]), int(g[1])
            y = int(g[2]) if g[2] else (anchor.year if b <= anchor.month else anchor.year - 1)
            if not (1 <= a <= b <= 12):
                return None
            sp = _span("range", date(y, a, 1), _add_months(date(y, b, 1), 1))
            sp["label"] = f"tháng {a}–{b}/{y}"
            if not g[2]:
                sp["inferred_year"] = True
            return sp
        if rule == "offset2":
            grain = GRAIN[g[0]]
            return _span(grain, *_period(grain, anchor, -2)) | _rel(grain, -2)
        if rule == "year_offset2":
            return _span("year", *_period("year", anchor, -2)) | _rel("year", -2)
        if rule == "day_offset2":
            return _span("day", *_period("day", anchor, -2)) | _rel("day", -2)
        if rule in ("offset0", "offset1"):
            grain = GRAIN[g[0]]
            off = 0 if rule == "offset0" else -1
            return _span(grain, *_period(grain, anchor, off)) | _rel(grain, off)
        if rule == "today":
            return _span("day", *_period("day", anchor, 0)) | _rel("day", 0)
        if rule == "yesterday":
            return _span("day", *_period("day", anchor, -1)) | _rel("day", -1)
        if rule == "month_only":
            mo = int(g[0])
            if not 1 <= mo <= 12:
                return None
            y = anchor.year if mo <= anchor.month else anchor.year - 1  # tháng chưa tới trong năm neo → năm trước
            sp = _span("month", *_period("month", date(y, mo, 1), 0))
            sp["inferred_year"] = True
            return sp
        if rule == "quarter_only":
            q = int(g[0])
            if not 1 <= q <= 4:
                return None
            y = anchor.year if (q - 1) * 3 + 1 <= anchor.month else anchor.year - 1
            sp = _span("quarter", *_period("quarter", date(y, (q - 1) * 3 + 1, 1), 0))
            sp["inferred_year"] = True
            return sp
    except ValueError:
        return None
    return None


def _rel(grain: str, offset: int) -> dict[str, Any]:
    """Dấu kỳ tương đối (tính từ mốc “hôm nay”): bước sau tính lại được kỳ khi mốc đổi theo bảng nguồn."""
    return {"rel": {"kind": "offset", "grain": grain, "offset": offset}}


def reanchor(sp: dict[str, Any], anchor: date) -> dict[str, Any] | None:
    """Tính lại kỳ tương đối theo mốc mới; kỳ không có dấu tương đối thì None."""
    rel = sp.get("rel") or {}
    k, g = rel.get("kind"), rel.get("grain")
    if k == "offset" and g:
        out = _span(g, *_period(g, anchor, int(rel.get("offset") or 0)))
    elif k == "rolling" and g and rel.get("n"):
        n = int(rel["n"])
        e = anchor + timedelta(days=1)
        days = n if g == "day" else n * 7 if g == "week" else None
        out = _span(g, e - timedelta(days=days) if days else _add_months(e, -n * (3 if g == "quarter" else 12 if g == "year" else 1)),
                    e, "rolling")
    elif k == "todate" and g:
        s, _ = _period(g, anchor, 0)
        out = _span(g, s, anchor + timedelta(days=1), "todate") | {"todate": g}
    elif k == "last_n" and g and rel.get("n"):
        n = int(rel["n"])
        start, _ = _period(g, anchor, -(n - 1))
        _, end = _period(g, anchor, 0)
        out = _span("range", start, end) | {"split": g}
        out["label"] = sp.get("label") or out["label"]
    elif k == "each_pair" and g:
        out = _span(g, *_period(g, anchor, int(rel.get("offset") or 0)))
        if sp.get("compare_kind"):
            out["compare_kind"] = sp["compare_kind"]
    else:
        return None
    return {**out, "rel": rel}


def _shift(main: dict[str, Any], kind: str) -> dict[str, Any]:
    s, e = date.fromisoformat(main["start"]), date.fromisoformat(main["end"])
    calendar_ = main.get("window", "calendar") == "calendar" and main["grain"] in ("day", "week", "month", "quarter", "year")
    if kind == "yoy":
        cs = _add_months(s, -12)
        ce = _add_months(e, -12) if e.day == 1 or not calendar_ else e - timedelta(days=365)
    elif calendar_:
        cs, ce = _period(main["grain"], s, -1)  # kỳ lịch liền trước (tháng 5 → tháng 4), không lùi theo số ngày
    else:
        cs, ce = s - (e - s), s
    sp = _span(main["grain"], cs, ce, main.get("window", "calendar"))
    sp["compare_kind"] = kind
    return sp


# ------------------------------------------------------------------ M0.4
PII_RE = [(re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "email"), (re.compile(r"(?<!\d)(?:\+?84|0)\d{9,10}(?!\d)"), "phone"),
          (re.compile(r"\b[0-9a-f]{32}\b"), "id")]


def spot_values(lx: Lexicon, question: str, ascii_: str, covered: list[tuple[int, int]]) -> list[dict[str, Any]]:
    mentions: list[dict[str, Any]] = []
    for rx, kind in PII_RE:
        for m in rx.finditer(question):
            mentions.append({"span": m.group(0), "kind": kind, "pii": True, "source": "regex"})
    # n-gram 1–4 âm tiết trên phần chưa được span khác chiếm, bỏ stopword đầu/cuối
    masked = list(ascii_)
    for s, e in covered:
        for i in range(s, min(e, len(masked))):
            masked[i] = " "
    words = re.findall(r"[a-z0-9]+", "".join(masked))
    seen: set[str] = set()
    for n in (4, 3, 2, 1):
        for i in range(len(words) - n + 1):
            gram = words[i:i + n]
            if gram[0] in STOPWORDS or gram[-1] in STOPWORDS:
                continue
            text = " ".join(gram)
            if len(text) < 4 or text in seen or any(text in s for s in seen):
                continue
            for key in lx.lsh.query(minhash(text)):
                jac = len(_tri(text) & _tri(key)) / max(len(_tri(text) | _tri(key)), 1)
                if jac >= 0.55:
                    seen.add(text)
                    for hit in lx.values.get(key, []):
                        mentions.append({"span": text, "kind": "value", "pii": False, "source": "lsh", "score": round(jac, 2),
                                         "column": hit["column"], "value": hit["value"]})
    return mentions


def _tri(s: str) -> set[str]:
    s = f" {s} "
    return {s[i:i + 3] for i in range(len(s) - 2)}


# ------------------------------------------------------------------ M0.5
SWAP = re.compile(r"\b(thi sao|the nao|thi the nao|ra sao|thi bao nhieu)\b|^(theo|vay|the|con|tinh theo|xep theo)\b"
                  r"|\b(bang|danh muc|thang|nhom|loai|kenh|nguoi ban|khach|ky|nam) (do|nay|tren|vua roi)\b")
FOLLOWUP_START = re.compile(r"^(con|the con|vay con|nhu tren|tuong tu|cung (?:cau|cai) (?:do|tren)|chia (?:nho )?theo|loc them|"
                            r"chi (?:tinh|xem|lay)|bo (?:cac|nhung)?|tru|ngoai tru|them|doi sang|chuyen sang|nhung)\b")
COMPLEX = re.compile(r"\b(bo (?:cac|nhung|di)|ngoai tru|tru (?:cac|nhung)|khong tinh|chi xem nhom|loai bo|thay vi)\b")


class _Rewrite(BaseModel):
    question: str
    missing_subject: bool = False


def resolve_followup(st: dict[str, Any], memory: dict[str, Any] | None, standalone: str | None = None) -> dict[str, Any]:
    """Trả {mode: none|standalone|slot_delta|complex, rewritten, slots, flags}.

    standalone: câu bộ nhớ hội thoại (lvda.rag.memory) đã viết lại đầy đủ ý. Đó là chỗ viết lại duy nhất khi có LLM, nên dùng
    nguyên câu đó, không ghép slot hay viết lại lần nữa. Các nhánh dưới chỉ là dự phòng khi bước đó không gọi LLM."""
    if standalone and standalone.strip():
        return {"mode": "standalone", "rewritten": standalone.strip(), "flags": [], "inherit": {}}
    # “quay lại câu đầu, theo số đơn thì sao”: cụm nhắc số lượt đã được bộ nhớ hội thoại dùng để chọn lượt; bỏ đi để phần còn
    # lại được xét như một câu hỏi tiếp bình thường
    a = re.sub(r"^\W*(?:quay lai|tro lai|ve lai|ve)?\s*(?:cau|luot)(?: hoi)? (?:dau tien|dau|cuoi|truoc|tren|vua roi|thu \d+|so \d+|\d+)"
               r"\s*[,:.]?\s*", "", st["question_ascii"]).strip() or st["question_ascii"]
    hits = st["lexicon_hits"]
    has_metric = any(h["type"] == "metric" for h in hits)
    has_slot = bool(st["time_ctx"].get("main") or any(h["type"] in ("dimension", "value") for h in hits) or st["value_mentions"])
    from lvda.rag import cues

    rel = cues.get(st["question_raw"], "relation")  # JEV đọc câu với lượt trước; không chắc thì dùng luật từ nối
    starts = rel in ("refine", "about_result", "correct") if rel else bool(FOLLOWUP_START.match(a))
    if not memory or not memory.get("metric_id") and not memory.get("question"):
        # graph không nối lượt nào: bộ nhớ hội thoại (LLM/JEV) đã quyết đây là câu tự đủ nghĩa, hoặc đã viết lại câu đầy đủ ý
        # (standalone). Không hỏi lại “chưa rõ nối tiếp câu nào”: trước đây luật chữ đầu câu (“còn bao nhiêu hàng tồn kho” ở
        # câu đầu tiên) và JEV đọc câu đã viết lại kèm lượt trước (“… trong năm 2020” là hỏi tiếp) đều bật hỏi lại sai
        return {"mode": "none", "rewritten": st["question_norm"], "flags": []}
    # đổi chỉ số, giữ phần còn lại của lượt trước: “theo số đơn thì sao”, “vậy bang đó tỉ lệ hủy bao nhiêu”
    swap = has_metric and not st["time_ctx"].get("main") and len(a.split()) <= 9 and \
        (rel == "refine" if rel else bool(SWAP.search(a))) and \
        bool(memory.get("time") or memory.get("dimension") or memory.get("filters"))
    if has_metric and not starts and not swap:
        return {"mode": "none", "rewritten": st["question_norm"], "flags": []}
    if not (starts or swap or (has_slot and not has_metric)):
        return {"mode": "none", "rewritten": st["question_norm"], "flags": []}
    exclude = cues.flag(st["question_raw"], "exclude")
    if (exclude if exclude is not None else COMPLEX.search(a)) or (starts and not has_slot and not has_metric):
        from lvda import ablate

        gw = get_gateway()
        if gw.available("fast") and not ablate.on("followup_rewrite_llm"):
            prev = {k: memory.get(k) for k in ("question", "metric_name", "time_label", "dimension_label", "filters")}
            try:
                r = gw.chat_json("fast", "rewrite_followup",
                                 "Viết lại câu hỏi nối tiếp thành MỘT câu hỏi tiếng Việt độc lập, đầy đủ chủ thể, giữ nguyên "
                                 "mọi kỳ/bộ lọc của lượt trước trừ khi câu mới thay đổi. Nếu không thể biết chủ thể thì "
                                 f"missing_subject=true.\nLượt trước: {wrap_data(prev)}\nCâu mới: {wrap_data(st['question_raw'])}",
                                 _Rewrite, max_tokens=200)
                return {"mode": "complex", "rewritten": r.data.question.strip(), "flags": ["followup_ambiguous"] if r.data.missing_subject else [],
                        "llm": {"provider": r.provider, "tokens": r.tokens_in + r.tokens_out, "ms": r.ms, "cost_usd": r.cost_usd}}
            except GatewayUnavailable:
                pass
    # Slot-Delta: kế thừa chỉ số / thực thể của lượt trước, ghi đè slot mới
    new_metric = next((h for h in hits if h["type"] == "metric"), None) if swap else None
    parts = [new_metric["span"] if new_metric else memory.get("metric_name") or memory.get("question", "")]
    top = memory.get("top") or {}
    if top.get("n"):  # “top 5 danh mục …” rồi “theo số đơn thì sao”: vẫn là top 5
        parts.insert(0, f"top {top['n']}")
    tm = st["time_ctx"].get("main")
    parts.append(tm["label"] if tm else memory.get("time_label") or "")
    dim = next((h["id"] for h in hits if h["type"] == "dimension"), None) or memory.get("dimension")
    if dim:
        parts.append("theo " + DIMENSIONS[dim]["label"].lower())
    vals = [{"value": v["value"], "columns": v["columns"], "span": v["span"]} for v in st["value_mentions"] if not v["pii"]]         or memory.get("filters", [])
    for v in {x["value"]: x for x in vals}.values():
        parts.append(f"ở {v['value']}")
    return {"mode": "slot_delta", "rewritten": " ".join(p for p in parts if p).strip(), "flags": [],
            "inherit": {"metric_id": new_metric["id"] if new_metric else memory.get("metric_id"), "dimension": None if dim == memory.get("dimension") and
                        any(h["type"] == "dimension" for h in hits) else dim, "time": tm or memory.get("time"),
                        "filters": vals}}


# ------------------------------------------------------------------ M0.8 câu chuẩn tắc (khóa M1)
def canonical(lx: Lexicon, text: str, anchor: date) -> str:
    """Thay cụm thuật ngữ bằng mã (<metric:gmv>, <dimension:…>, <value:SP>) và kỳ bằng khoảng ngày tuyệt đối, bỏ hư từ.
    Hai cách hỏi khác chữ nhưng cùng yêu cầu ra cùng một chuỗi → trúng tầng chính xác của cache."""
    norm, ascii_ = normalize(text)
    tc = parse_time(ascii_, anchor)
    reps: list[tuple[int, int, str]] = []
    if tc["main"]:
        s0, e0 = tc["spans"][0]
        reps.append((s0, e0, f"<t:{tc['main']['start']}..{tc['main']['end']}>"))
        for s1, e1 in tc["spans"][1:]:
            reps.append((s1, e1, f"<cmp:{(tc['compare'] or {}).get('start')}>"))
    for sp in scan(lx, norm, ascii_):
        h = next((x for x in sp.hits if x["type"] in ("metric", "dimension", "value", "compare", "agg", "entity")), None)
        if h:
            reps.append((sp.start, sp.end, f"<{h['type']}:{h.get('id') or h.get('value')}>"))
    reps.sort(key=lambda r: (-(r[1] - r[0]), r[0]))
    taken: list[tuple[int, int, str]] = []
    for r in reps:
        if all(r[1] <= t[0] or r[0] >= t[1] for t in taken):
            taken.append(r)
    out, last = [], 0
    for a, b, tok in sorted(taken):
        out.append(ascii_[last:a])
        out.append(f" {tok} ")
        last = b
    out.append(ascii_[last:])
    words = [w for w in "".join(out).split() if w.startswith("<") or (w not in STOPWORDS and w.isalnum() and w not in ("thi", "sao", "voi"))]
    return " ".join(words)


# ------------------------------------------------------------------ điểm vào
def anchor_now(database_id: int) -> date:
    """Mốc neo: ngày dữ liệu mới nhất của warehouse (dữ liệu mẫu dừng ở 2018), không phải đồng hồ hệ thống."""
    from lvda.profile import data_range

    r = data_range(database_id)
    return r["end"] if r else date.today()


def analyze(database_id: int, question: str, memory: dict[str, Any] | None, standalone: str | None = None) -> dict[str, Any]:
    norm, ascii_ = normalize(question)
    lx = lexicon(database_id)
    spans = scan(lx, norm, ascii_)
    anchor = anchor_now(database_id)
    tctx = parse_time(ascii_, anchor)
    covered = [(s.start, s.end) for s in spans] + tctx["spans"]
    lexicon_hits: list[dict[str, Any]] = []
    seen_hits: set[tuple] = set()
    for s in spans:
        types = {h["type"] for h in s.hits}
        for h in s.hits:
            if h["type"] == "value" and len(h["value"]) == 2 and h["value"].isupper():
                # mã bang 2 chữ: chỉ nhận khi có ngữ cảnh địa lý hoặc người dùng gõ hoa
                ctx = ascii_[max(0, s.start - 8):s.start]
                if not (re.search(r"\b(o|tai|bang|tinh|vung)\s*$", ctx) or question[s.start:s.end].isupper()
                        or s.text.upper() in BR_STATES and len(types) == 1 and s.text.isupper()):
                    continue
            sig = (s.start, h["type"], h.get("id"), h.get("column"), h.get("value"))
            if sig in seen_hits:
                continue
            seen_hits.add(sig)
            lexicon_hits.append({**h, "span": s.text, "start": s.start, "end": s.end})
    raw_mentions = spot_values(lx, question, ascii_, covered)
    raw_mentions += [{"span": h["span"], "kind": "value", "pii": False, "source": "aho-corasick", "column": h["column"],
                      "value": h["value"], "score": 1.0} for h in lexicon_hits if h["type"] == "value"]
    # gộp theo (cụm từ, giá trị): một mention có thể thuộc nhiều cột ứng viên, M8 chọn cột
    value_mentions: list[dict[str, Any]] = []
    for v in raw_mentions:
        if v["pii"]:
            value_mentions.append(v)
            continue
        cur = next((x for x in value_mentions if not x["pii"] and x["span"] == v["span"] and x["value"] == v["value"]), None)
        if cur is None:
            value_mentions.append({**{k: v[k] for k in ("span", "kind", "pii", "source", "value", "score")}, "columns": [v["column"]]})
        elif v["column"] not in cur["columns"]:
            cur["columns"].append(v["column"])
    st: dict[str, Any] = {"question_raw": question, "question_norm": norm, "question_ascii": ascii_,
                          "lexicon_hits": lexicon_hits, "time_ctx": {**tctx, "anchor": anchor.isoformat()},
                          "value_mentions": value_mentions, "threshold": parse_threshold(ascii_)}
    fu = resolve_followup(st, memory, standalone)
    flags = list(fu.get("flags", []))
    from lvda.rag import cues

    rel_time = cues.flag(question, "relative") if tctx["main"] is None else None
    # “dạo này”, “thời gian qua”: mốc tính từ hiện tại mà không nói bao lâu. JEV đọc; không chắc thì luật từ mơ hồ
    if rel_time if rel_time is not None else tctx["ambiguous"]:
        flags.append("time_ambiguous")
    if any(v["pii"] for v in value_mentions):
        flags.append("pii_candidate")
    if fu["mode"] != "none" and fu["rewritten"]:
        # câu nối tiếp: các bước sau làm việc trên câu đã viết lại (đủ chỉ số, kỳ, bộ lọc của lượt trước + slot mới)
        sub = analyze(database_id, fu["rewritten"], None)
        st.update({k: sub[k] for k in ("lexicon_hits", "time_ctx", "value_mentions", "threshold")})
        st["question_ascii"] = sub["question_ascii"]
        flags = [f for f in flags if f != "time_ambiguous"] + [f for f in sub["flags"] if f not in flags]
    st.update(rewritten_question=fu["rewritten"], followup=fu, flags=flags, canonical=canonical(lx, fu["rewritten"], anchor))
    return st
