"""Lịch: âm lịch Việt Nam (múi giờ +7) và các dịp trong năm (lễ, Tết, ngày sale) + lịch nghiệp vụ do data engineer khai báo.

Ngày âm → dương tính bằng thuật toán thiên văn của Hồ Ngọc Đức (điểm sóc, trung khí), không tra bảng nên đúng cho mọi năm.
LLM hay nhớ sai ngày Tết từng năm, nên mô hình chỉ nói "Tết năm 2025", còn ngày cụ thể do module này tính.
"""

from __future__ import annotations

import math
import re
import time
from datetime import date, timedelta
from typing import Any

PI = math.pi
TZ = 7.0


# ------------------------------------------------------------------ âm lịch (Hồ Ngọc Đức)
def _jd(d: int, m: int, y: int) -> int:
    a = (14 - m) // 12
    yy = y + 4800 - a
    mm = m + 12 * a - 3
    jd = d + (153 * mm + 2) // 5 + 365 * yy + yy // 4 - yy // 100 + yy // 400 - 32045
    if jd < 2299161:
        jd = d + (153 * mm + 2) // 5 + 365 * yy + yy // 4 - 32083
    return jd


def _from_jd(jd: int) -> date:
    if jd > 2299160:
        a = jd + 32044
        b = (4 * a + 3) // 146097
        c = a - (b * 146097) // 4
    else:
        b, c = 0, jd + 32082
    d = (4 * c + 3) // 1461
    e = c - (1461 * d) // 4
    m = (5 * e + 2) // 153
    return date(b * 100 + d - 4800 + m // 10, m + 3 - 12 * (m // 10), e - (153 * m + 2) // 5 + 1)


def _new_moon(k: int) -> float:
    t = k / 1236.85
    t2, t3 = t * t, t * t * t
    dr = PI / 180
    jd1 = 2415020.75933 + 29.53058868 * k + 0.0001178 * t2 - 0.000000155 * t3
    jd1 += 0.00033 * math.sin((166.56 + 132.87 * t - 0.009173 * t2) * dr)
    m = 359.2242 + 29.10535608 * k - 0.0000333 * t2 - 0.00000347 * t3
    mpr = 306.0253 + 385.81691806 * k + 0.0107306 * t2 + 0.00001236 * t3
    f = 21.2964 + 390.67050646 * k - 0.0016528 * t2 - 0.00000239 * t3
    c1 = (0.1734 - 0.000393 * t) * math.sin(m * dr) + 0.0021 * math.sin(2 * dr * m)
    c1 = c1 - 0.4068 * math.sin(mpr * dr) + 0.0161 * math.sin(dr * 2 * mpr)
    c1 = c1 - 0.0004 * math.sin(dr * 3 * mpr)
    c1 = c1 + 0.0104 * math.sin(dr * 2 * f) - 0.0051 * math.sin(dr * (m + mpr))
    c1 = c1 - 0.0074 * math.sin(dr * (m - mpr)) + 0.0004 * math.sin(dr * (2 * f + m))
    c1 = c1 - 0.0004 * math.sin(dr * (2 * f - m)) - 0.0006 * math.sin(dr * (2 * f + mpr))
    c1 = c1 + 0.0010 * math.sin(dr * (2 * f - mpr)) + 0.0005 * math.sin(dr * (2 * mpr + m))
    if t < -11:
        dt = 0.001 + 0.000839 * t + 0.0002261 * t2 - 0.00000845 * t3 - 0.000000081 * t * t3
    else:
        dt = -0.000278 + 0.000265 * t + 0.000262 * t2
    return jd1 + c1 - dt


def _nm_day(k: int) -> int:
    return math.floor(_new_moon(k) + 0.5 + TZ / 24)


def _sun_long(jdn: float) -> float:
    t = (jdn - 2451545.0) / 36525
    t2 = t * t
    dr = PI / 180
    m = 357.52910 + 35999.05030 * t - 0.0001559 * t2 - 0.00000048 * t * t2
    l0 = 280.46645 + 36000.76983 * t + 0.0003032 * t2
    dl = (1.914600 - 0.004817 * t - 0.000014 * t2) * math.sin(dr * m)
    dl += (0.019993 - 0.000101 * t) * math.sin(dr * 2 * m) + 0.000290 * math.sin(dr * 3 * m)
    lon = (l0 + dl) * dr
    return lon - PI * 2 * math.floor(lon / (PI * 2))


def _sun_sector(day: int) -> int:
    return math.floor(_sun_long(day - 0.5 - TZ / 24) / PI * 6)


def _month11(y: int) -> int:
    off = _jd(31, 12, y) - 2415021
    k = math.floor(off / 29.530588853)
    nm = _nm_day(k)
    return _nm_day(k - 1) if _sun_sector(nm) >= 9 else nm


def _leap_offset(a11: int) -> int:
    k = math.floor((a11 - 2415021.076998695) / 29.530588853 + 0.5)
    i = 1
    arc = _sun_sector(_nm_day(k + i))
    while True:
        last = arc
        i += 1
        arc = _sun_sector(_nm_day(k + i))
        if not (arc != last and i < 14):
            break
    return i - 1


def lunar_to_solar(day: int, month: int, year: int, leap: bool = False) -> date | None:
    """Ngày âm (tháng không nhuận) → ngày dương theo giờ Việt Nam."""
    if month < 11:
        a11, b11 = _month11(year - 1), _month11(year)
    else:
        a11, b11 = _month11(year), _month11(year + 1)
    k = math.floor(0.5 + (a11 - 2415021.076998695) / 29.530588853)
    off = month - 11
    if off < 0:
        off += 12
    if b11 - a11 > 365:
        leap_off = _leap_offset(a11)
        leap_m = leap_off - 2
        if leap_m < 0:
            leap_m += 12
        if leap and month != leap_m:
            return None
        if leap or off >= leap_off:
            off += 1
    return _from_jd(_nm_day(k + off) + day - 1)


def tet(year: int) -> date:
    """Mùng 1 Tết Nguyên đán của năm dương `year`."""
    d = lunar_to_solar(1, 1, year)
    assert d is not None
    return d


# ------------------------------------------------------------------ các dịp trong năm
def _nth_weekday(y: int, m: int, weekday: int, n: int) -> date:
    d = date(y, m, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


SCOPE_VI = {"day": "ngày", "holiday": "dịp", "month": "tháng"}

# key → (tên, cách gọi không dấu, luật). Luật: solar(tháng, ngày, số ngày) | lunar(tháng, ngày, số ngày) |
# weekday(tháng, thứ, lần, số ngày). holiday: khoảng nghỉ/khuyến mãi quanh ngày chính (lùi trước, số ngày).
BUILTIN: dict[str, dict[str, Any]] = {
    "tet": {"name": "Tết Nguyên đán", "aliases": ["tet nguyen dan", "tet am lich", "tet am", "tet co truyen", "tet ta", "tet"],
            "rule": {"type": "lunar", "month": 1, "day": 1, "days": 3, "holiday": [-2, 7]}, "default": "holiday"},
    "tet_duong": {"name": "Tết Dương lịch", "aliases": ["tet duong lich", "tet tay", "nam moi duong lich", "new year"],
                  "rule": {"type": "solar", "month": 1, "day": 1, "days": 1}, "default": "day"},
    "valentine": {"name": "Valentine", "aliases": ["valentine", "le tinh nhan", "ngay le tinh nhan", "14 2"],
                  "rule": {"type": "solar", "month": 2, "day": 14, "days": 1}, "default": "day"},
    "phu_nu_qt": {"name": "Quốc tế Phụ nữ 8/3", "aliases": ["quoc te phu nu", "ngay 8 3", "mung 8 3", "8 thang 3", "8 3"],
                  "rule": {"type": "solar", "month": 3, "day": 8, "days": 1}, "default": "day"},
    "gio_to": {"name": "Giỗ Tổ Hùng Vương", "aliases": ["gio to hung vuong", "gio to"],
               "rule": {"type": "lunar", "month": 3, "day": 10, "days": 1}, "default": "day"},
    "le_30_4": {"name": "lễ 30/4–1/5", "aliases": ["le 30 4", "30 thang 4", "dip 30 4", "le 30 4 1 5", "nghi le 30 4",
                                                    "giai phong mien nam", "quoc te lao dong", "30 4"],
                "rule": {"type": "solar", "month": 4, "day": 30, "days": 2}, "default": "holiday"},
    "trung_thu": {"name": "Tết Trung thu", "aliases": ["tet trung thu", "trung thu", "ram thang 8"],
                  "rule": {"type": "lunar", "month": 8, "day": 15, "days": 1, "holiday": [-14, 15]}, "default": "day"},
    "quoc_khanh": {"name": "Quốc khánh 2/9", "aliases": ["quoc khanh", "le 2 9", "dip 2 9", "2 thang 9", "2 9"],
                   "rule": {"type": "solar", "month": 9, "day": 2, "days": 1, "holiday": [-1, 3]}, "default": "holiday"},
    "phu_nu_vn": {"name": "Phụ nữ Việt Nam 20/10", "aliases": ["phu nu viet nam", "ngay 20 10", "20 thang 10", "20 10"],
                  "rule": {"type": "solar", "month": 10, "day": 20, "days": 1}, "default": "day"},
    "nha_giao": {"name": "Nhà giáo Việt Nam 20/11", "aliases": ["nha giao viet nam", "ngay nha giao", "20 thang 11", "20 11"],
                 "rule": {"type": "solar", "month": 11, "day": 20, "days": 1}, "default": "day"},
    "black_friday": {"name": "Black Friday", "aliases": ["black friday", "thu sau den"],
                     "rule": {"type": "weekday", "month": 11, "weekday": 4, "n": 4, "days": 1}, "default": "day"},
    "cyber_monday": {"name": "Cyber Monday", "aliases": ["cyber monday"],
                     "rule": {"type": "weekday", "month": 11, "weekday": 4, "n": 4, "days": 1, "shift": 3}, "default": "day"},
    "sale_11_11": {"name": "ngày sale 11/11", "aliases": ["sale 11 11", "ngay 11 11", "singles day", "11 11"],
                   "rule": {"type": "solar", "month": 11, "day": 11, "days": 1}, "default": "day"},
    "sale_12_12": {"name": "ngày sale 12/12", "aliases": ["sale 12 12", "ngay 12 12", "12 12"],
                   "rule": {"type": "solar", "month": 12, "day": 12, "days": 1}, "default": "day"},
    "ram_thang_gieng": {"name": "Rằm tháng Giêng", "aliases": ["ram thang gieng", "tet nguyen tieu", "nguyen tieu", "ram thang 1"],
                        "rule": {"type": "lunar", "month": 1, "day": 15, "days": 1}, "default": "day"},
    "han_thuc": {"name": "Tết Hàn thực", "aliases": ["tet han thuc", "han thuc", "tet banh troi", "mung 3 thang 3"],
                 "rule": {"type": "lunar", "month": 3, "day": 3, "days": 1}, "default": "day"},
    "thanh_minh": {"name": "Tiết Thanh minh", "aliases": ["tiet thanh minh", "thanh minh", "le thanh minh", "tet thanh minh"],
                   "rule": {"type": "solar_term", "degree": 15, "month": 4, "days": 1}, "default": "day"},
    "doan_ngo": {"name": "Tết Đoan Ngọ", "aliases": ["tet doan ngo", "doan ngo", "tet giet sau bo", "mung 5 thang 5"],
                 "rule": {"type": "lunar", "month": 5, "day": 5, "days": 1}, "default": "day"},
    "vu_lan": {"name": "Lễ Vu Lan", "aliases": ["le vu lan", "vu lan", "ram thang 7", "ram thang bay", "tet trung nguyen"],
               "rule": {"type": "lunar", "month": 7, "day": 15, "days": 1}, "default": "day"},
    "ong_tao": {"name": "ông Công ông Táo", "aliases": ["ong cong ong tao", "ong tao", "tao quan", "23 thang chap"],
                # 23 tháng Chạp của năm âm Y rơi vào tháng 1–2 năm dương Y+1: "ông Táo 2026" là năm âm 2025
                "rule": {"type": "lunar", "month": 12, "day": 23, "days": 1, "lunar_year_shift": -1}, "default": "day"},
    "noel": {"name": "Giáng sinh", "aliases": ["giang sinh", "noel", "christmas", "le giang sinh"],
             "rule": {"type": "solar", "month": 12, "day": 24, "days": 2}, "default": "day"},
}


def _main_day(rule: dict[str, Any], year: int) -> date | None:
    t = rule["type"]
    try:
        if t == "solar":
            return date(year, rule["month"], rule["day"])
        if t == "lunar":
            return lunar_to_solar(rule["day"], rule["month"], year + rule.get("lunar_year_shift", 0))
        if t == "solar_term":
            # ngày đầu tiên kinh độ mặt trời (cuối ngày, giờ VN) vượt `degree`: Thanh minh = 15°, quanh 4–5/4
            target = math.radians(rule["degree"])
            d = date(year, rule["month"], 1) - timedelta(days=5)
            for _ in range(40):
                if abs(_sun_long(_jd(d.day, d.month, d.year) + 0.5 - TZ / 24) - target) < math.radians(1) and                         _sun_long(_jd(d.day, d.month, d.year) + 0.5 - TZ / 24) >= target:
                    return d
                d += timedelta(days=1)
            return None
        if t == "weekday":
            return _nth_weekday(year, rule["month"], rule["weekday"], rule["n"]) + timedelta(days=rule.get("shift", 0))
    except ValueError:
        return None
    return None


def occurrence(ev: dict[str, Any], year: int, scope: str | None) -> tuple[date, date] | None:
    """Khoảng [start, end) của dịp trong năm `year` theo phạm vi: day (ngày chính), holiday (cả dịp), month (tháng chứa
    ngày chính)."""
    rule = ev["rule"]
    t = rule["type"]
    if t == "months":
        ms = sorted(rule["months"])
        s = date(year, ms[0], 1)
        e = date(year + (ms[-1] == 12), ms[-1] % 12 + 1, 1)
        return s, e
    if t == "ranges":
        r = next((x for x in rule["ranges"] if date.fromisoformat(x["start"]).year == year), None)
        return (date.fromisoformat(r["start"]), date.fromisoformat(r["end"]) + timedelta(days=1)) if r else None
    if t == "fiscal_year":
        s = date(year, rule["start_month"], 1)
        return s, date(year + 1, rule["start_month"], 1)
    d = _main_day(rule, year)
    if d is None:
        return None
    scope = scope or ev.get("default", "day")
    if scope == "month":
        return date(d.year, d.month, 1), date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    if scope == "holiday" and rule.get("holiday"):
        a, n = rule["holiday"]
        return d + timedelta(days=a), d + timedelta(days=a + n)
    return d, d + timedelta(days=rule.get("days", 1))


def label(ev: dict[str, Any], s: date, e: date, scope: str | None, year: int) -> str:
    last = e - timedelta(days=1)
    span = s.strftime("%d/%m/%Y") if s == last else f"{s.strftime('%d/%m')}–{last.strftime('%d/%m/%Y')}"
    scope = scope or ev.get("default", "day")
    main = _main_day(ev["rule"], year) if ev["rule"]["type"] in ("solar", "lunar", "weekday", "solar_term") else None
    if scope == "month" and main:
        return f"tháng {s.month}/{s.year} (tháng có {ev['name']}, {main.strftime('%d/%m/%Y')})"
    return f"{ev['name']} năm {year} ({span})"


# ------------------------------------------------------------------ lịch nghiệp vụ (khai báo theo database)
_cache: dict[int, tuple[float, dict[str, dict[str, Any]]]] = {}


def events(database_id: int | None) -> dict[str, dict[str, Any]]:
    """Dịp có sẵn + dịp database tự khai báo (trùng khóa thì bản khai báo thắng)."""
    out = dict(BUILTIN)
    if database_id is None:
        return out
    hit = _cache.get(database_id)
    if hit and time.monotonic() - hit[0] < 30:
        return {**out, **hit[1]}
    own: dict[str, dict[str, Any]] = {}
    try:
        from lvda import db

        for r in db.fetch_all("SELECT key, name, aliases, rule, scope FROM app.business_calendar WHERE database_id = %s",
                              (database_id,)):
            own[r["key"]] = {"name": r["name"], "aliases": [ascii_of(a) for a in r["aliases"] or [] if a.strip()] + [ascii_of(r["name"])],
                             "rule": r["rule"], "default": r["scope"] or "holiday", "custom": True}
    except Exception:  # noqa: BLE001 - chưa có bảng: chỉ dùng dịp có sẵn
        own = {}
    _cache[database_id] = (time.monotonic(), own)
    return {**out, **own}


def clear(database_id: int) -> None:
    _cache.pop(database_id, None)


def ascii_of(s: str) -> str:
    from lvda.agent.nlu import strip_accents

    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", strip_accents(s.lower()))).strip()


def detect(ascii_: str, evs: dict[str, dict[str, Any]]) -> tuple[str, int, int] | None:
    """Dịp được nhắc trong câu (không dấu, đã bỏ dấu câu): (key, start, end) của cụm dài nhất."""
    text = re.sub(r"[/\-.]", " ", ascii_)
    best: tuple[str, int, int] | None = None
    for key, ev in evs.items():
        for a in ev["aliases"]:
            for m in re.finditer(rf"(?<![\w]){re.escape(a)}(?![\w])", text):
                if best is None or m.end() - m.start() > best[2] - best[1]:
                    best = (key, m.start(), m.end())
    return best


SCOPE_RE = [(re.compile(r"\b(thang)\s*$"), "month"), (re.compile(r"\b(ky nghi|nghi|dip|mua|dot|ca dip|trong dip)\s*$"), "holiday"),
            (re.compile(r"\b(ngay|mung|hom)\s*$"), "day")]


def scope_before(ascii_: str, start: int) -> str | None:
    """Phạm vi theo chữ đứng ngay trước tên dịp: "tháng Tết" → month, "kỳ nghỉ Tết" → holiday, "ngày Tết" → day."""
    head = re.sub(r"[/\-.]", " ", ascii_)[max(0, start - 14):start]
    for rx, sc in SCOPE_RE:
        if rx.search(head):
            return sc
    return None
