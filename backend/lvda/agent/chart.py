"""Biểu đồ cho câu trả lời: LLM chọn mẫu biểu đồ theo câu hỏi, code kiểm và dựng spec từ đúng các dòng đã chạy.

Ba phần:
1. Hồ sơ dữ liệu (code): vai trò từng cột (thời gian, nhóm, số đo), số giá trị khác nhau, số đo có cộng được không, đơn vị.
2. Chọn mẫu: LLM đọc câu hỏi, hồ sơ dữ liệu và thư viện mẫu, trả {mẫu, cột nào lên trục nào}. Mỗi mẫu tự khai báo nó cần gì
   (`needs`); spec LLM đề xuất phải qua đúng các yêu cầu đó, không qua thì dùng mẫu mặc định hợp lệ (mẫu xếp hạng cao nhất mà dữ
   liệu đáp ứng). Thêm loại biểu đồ = thêm một mẫu vào thư viện, không thêm nhánh rẽ.
3. Dựng spec: số liệu lấy thẳng từ bảng kết quả, LLM không đụng vào số. Phần đánh dấu (nhóm vừa tra, ngưỡng, tháng tăng mạnh
   nhất) đến từ câu trả lời, không từ LLM.

Luật chung mọi mẫu: không hai trục y; tỷ trọng và chồng cột chỉ cho số cộng được; kết quả Đỏ không vẽ; quá nhiều nhóm thì giữ
nhóm lớn nhất và gộp phần còn lại thành “Khác” (chỉ khi cộng được).

Spec gửi cho giao diện: {kind, title, subtitle, note, x, y, series, highlight, threshold, …dữ liệu riêng của mẫu}.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from lvda.agent.answer import _label, format_value

log = logging.getLogger("lvda.chart")

MAX_CATS = 15
MIN_LINE = 6  # dưới 6 kỳ (4 quý, 3 năm) đường gần như không cho thấy xu hướng: dùng cột
MAX_HBARS = 25
MAX_SERIES = 5
MAX_POINTS = 400
ADDITIVE_FMT = ("currency", "integer", "number")  # “number”: tổng tiền ra số lẻ (doanh thu 1.234,56) vẫn cộng được

TIME_KEY = re.compile(r"(month|date|day|week|quarter|year|period|thang|ngay|tuan|quy|_at)$|^(month|year|date|ky|thang|nam)", re.I)
YEAR_KEY = re.compile(r"(^|_)(year|nam)$", re.I)
ID_KEY = re.compile(r"(^id$|_id$|_code$|zip|prefix)", re.I)
DATE_VAL = re.compile(r"^\d{4}-\d{2}(-\d{2})?([T ]|$)|^\d{4}-Q[1-4]$")  # cả quý “2024-Q1”
HEX = re.compile(r"^[0-9a-f]{16,}$|^[0-9a-f]{8}-[0-9a-f]{4}-", re.I)
RATE_KEY = re.compile(r"(rate|ratio|pct|percent|share|proportion|fraction|avg|mean|average|ty_le|ti_le|trung_binh|score|diem|price|unit_|don_gia|gia_)", re.I)


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _disp(v: Any) -> str:
    if isinstance(v, float) and v.is_integer():
        v = int(v)  # năm, tháng lưu dạng số thực (2024.0): hiện “2024”
    elif isinstance(v, str) and re.fullmatch(r"\d+\.0", v):
        v = v[:-2]  # khóa nhóm đã chuyển thành chuỗi (“2024.0”)
    s = _label(v)
    return f"{s[:8]}…" if HEX.match(s) else s


# ================================================================== 1. hồ sơ dữ liệu
@dataclass
class Field_:
    key: str
    label: str
    role: str  # time | category | measure
    card: int
    fmt: str | None = None
    unit: str = ""
    additive: bool = False
    negative: bool = False


@dataclass
class Profile:
    fields: list[Field_]
    rows: list[list[Any]]

    def of(self, role: str) -> list[Field_]:
        return [f for f in self.fields if f.role == role]

    def get(self, key: str | None) -> Field_ | None:
        return next((f for f in self.fields if f.key == key), None)

    def idx(self, key: str) -> int:
        return [f.key for f in self.fields].index(key)

    def describe(self) -> list[dict[str, Any]]:
        return [{"cột": f.key, "nhãn": f.label, "vai trò": {"time": "thời gian", "category": "nhóm", "measure": "số đo"}[f.role],
                 "số giá trị khác nhau": f.card, **({"cộng được": f.additive, "đơn vị": f.unit or f.fmt} if f.role == "measure" else {})}
                for f in self.fields]


def _role(key: str, values: list[Any], given: dict[str, Any]) -> str:
    vals = [v for v in values if v is not None]
    if vals and all(isinstance(v, str) and DATE_VAL.match(v) for v in vals):
        return "time"
    if vals and all(_num(v) for v in vals):
        if YEAR_KEY.search(key) and all(1900 <= v <= 2100 and float(v).is_integer() for v in vals):
            return "time"
        if ID_KEY.search(key) or given.get("kind") == "dimension":
            return "category"
        return "measure"
    if TIME_KEY.search(key) and vals and all(isinstance(v, str) and re.match(r"^\d{4}", v) for v in vals):
        return "time"
    return "category"


def profile(table: dict[str, Any], columns_meta: list[dict[str, Any]] | None) -> Profile:
    from lvda.rag.execute import _col_words, _fmt_for

    cols, rows = table.get("columns") or [], table.get("rows") or []
    given = {c.get("key"): c for c in (columns_meta or [])}
    out = []
    for j, key in enumerate(cols):
        vals = [r[j] for r in rows]
        g = given.get(key) or {}
        role = _role(str(key), vals, g)
        fmt = g.get("format") or (_fmt_for(key, vals) if role == "measure" else None)
        label = g.get("label") or _col_words(key)
        nums = [v for v in vals if _num(v)]
        additive = role == "measure" and fmt in ADDITIVE_FMT and not RATE_KEY.search(str(key)) and not RATE_KEY.search(label or "")
        out.append(Field_(key=str(key), label=label[:1].upper() + label[1:], role=role, card=len({str(v) for v in vals}),
                          fmt=fmt, unit=g.get("unit") or "", additive=additive, negative=any(v < 0 for v in nums)))
    return Profile(out, rows)


# ================================================================== 2. thư viện mẫu
Enc = dict[str, Any]  # {"x": key, "y": [keys], "color": key|None}


@dataclass
class Template:
    name: str
    describe: str
    rank: int  # thứ tự ưu tiên khi không có LLM (nhỏ = ưu tiên)
    needs: Callable[[Profile, Enc], str | None]
    auto: Callable[[Profile], Enc | None]
    build: Callable[[Profile, Enc, dict[str, Any]], dict[str, Any] | None]


def _same_unit(fs: list[Field_]) -> bool:
    return len({(f.fmt, f.unit) for f in fs}) == 1


def _fields(p: Profile, enc: Enc) -> tuple[Field_ | None, list[Field_], Field_ | None]:
    return p.get(enc.get("x")), [f for f in (p.get(k) for k in enc.get("y") or []) if f], p.get(enc.get("color"))


def _req(p: Profile, enc: Enc, *, x_roles: tuple[str, ...] | None, y_min: int = 1, y_max: int = 1,
         color: bool | None = False, x_card: tuple[int, int] = (2, 10_000)) -> str | None:
    x, ys, c = _fields(p, enc)
    if x_roles is not None and (x is None or x.role not in x_roles):
        return f"trục x phải là {'/'.join(x_roles)}"
    if x is not None and not (x_card[0] <= x.card <= x_card[1]):
        return f"trục x cần {x_card[0]}–{x_card[1]} giá trị"
    if not (y_min <= len(ys) <= y_max) or any(f.role != "measure" for f in ys):
        return f"cần {y_min}–{y_max} cột số đo"
    if len(ys) > 1 and not _same_unit(ys):
        return "các số đo phải cùng đơn vị (không dùng hai trục y)"
    if color is False and enc.get("color"):
        return "mẫu này không chia màu theo nhóm"
    if color is True and (c is None or c.role == "measure"):
        return "cần một cột nhóm để chia màu"
    return None


def _first(p: Profile, role: str, exclude: tuple[str, ...] = ()) -> Field_ | None:
    return next((f for f in p.fields if f.role == role and f.key not in exclude), None)


def _main_measure(p: Profile) -> Field_ | None:
    ms = p.of("measure")
    return ms[-1] if ms else None  # câu trả lời đọc cột số cuối: biểu đồ vẽ đúng cột đó


def _sorted_time(p: Profile, xi: int) -> list[list[Any]]:
    return sorted(p.rows, key=lambda r: str(r[xi]))


def _series_by_color(p: Profile, x: Field_, y: Field_, c: Field_, order_x: list[str]) -> tuple[list[dict[str, Any]], str | None]:
    """Chuỗi theo nhóm màu: giữ MAX_SERIES−1 nhóm lớn nhất, phần còn lại gộp “Khác” khi cộng được."""
    xi, yi, ci = p.idx(x.key), p.idx(y.key), p.idx(c.key)
    totals: dict[str, float] = {}
    for r in p.rows:
        if _num(r[yi]):
            totals[str(r[ci])] = totals.get(str(r[ci]), 0) + abs(r[yi])
    cats = sorted(totals, key=lambda k: -totals[k])
    keep = cats[:MAX_SERIES - 1] if len(cats) > MAX_SERIES else cats
    pos = {k: i for i, k in enumerate(order_x)}
    series = []
    for k in keep:
        vals: list[float | None] = [None] * len(order_x)
        for r in p.rows:
            if str(r[ci]) == k and str(r[xi]) in pos:
                vals[pos[str(r[xi])]] = r[yi]
        series.append({"name": _disp(k), "values": vals})
    note = None
    rest = cats[len(keep):]
    if rest:
        if y.additive:
            vals = [0.0] * len(order_x)
            for r in p.rows:
                if str(r[ci]) in rest and str(r[xi]) in pos and _num(r[yi]):
                    vals[pos[str(r[xi])]] += r[yi]
            series.append({"name": f"Khác ({len(rest)} nhóm)", "values": vals, "role": "other"})
        else:
            note = f"{len(keep)} nhóm lớn nhất trong {len(cats)}, đủ ở bảng"
    return series, note


def _axis_y(fs: list[Field_]) -> dict[str, Any]:
    f = fs[0]
    return {"label": f.label if len(fs) == 1 else "", "format": f.fmt, "unit": f.unit}


def _hl_index(labels: list[Any], want: list[Any] | None) -> list[int]:
    if not want:
        return []
    w = {str(x) for x in want} | {_disp(x) for x in want}
    return [i for i, lab in enumerate(labels) if str(lab) in w or _disp(lab) in w]


# ---------------------------------------------------------------- các mẫu
def _b_line(p: Profile, enc: Enc, ann: dict[str, Any], area: bool = False, stacked: bool = False) -> dict[str, Any] | None:
    x, ys, c = _fields(p, enc)
    xi = p.idx(x.key)
    rows = _sorted_time(p, xi) if x.role == "time" else p.rows
    order = list(dict.fromkeys(str(r[xi]) for r in rows))
    if len(order) > MAX_POINTS:
        return None
    note = None
    if c:
        series, note = _series_by_color(Profile(p.fields, rows), x, ys[0], c, order)
    else:
        series = []
        for y in ys:
            yi = p.idx(y.key)
            by = {str(r[xi]): r[yi] for r in rows}
            series.append({"name": y.label, "values": [by.get(k) for k in order]})
    hl = _hl_index(order, ann.get("highlight"))
    if not hl and len(series) == 1 and not area:
        vals = series[0]["values"]
        idx = [i for i, v in enumerate(vals) if v is not None]
        if idx:  # câu trả lời nêu kỳ cao nhất: đánh dấu kỳ đó
            hl = [max(idx, key=lambda i: vals[i])]
    return {"kind": "stacked_area" if stacked else ("area" if area else "line"),
            "x": {"label": x.label, "kind": x.role, "values": [_disp(k) for k in order]},
            "y": _axis_y(ys if not c else [ys[0]]), "series": series, "highlight": hl, "note": note}


def _b_bars(p: Profile, enc: Enc, ann: dict[str, Any], mode: str) -> dict[str, Any] | None:
    """mode: bar (cột đứng) | hbar (cột ngang, xếp hạng) | grouped | stacked | stacked_100."""
    x, ys, c = _fields(p, enc)
    xi = p.idx(x.key)
    rows = _sorted_time(p, xi) if x.role == "time" else p.rows
    if mode == "hbar" and not c and len(ys) == 1 and ann.get("sort_desc") is not False and not ann.get("low") and x.role != "time":
        yi = p.idx(ys[0].key)
        rows = sorted(rows, key=lambda r: (r[yi] is None, -(r[yi] or 0)))
    order = list(dict.fromkeys(str(r[xi]) for r in rows))
    total = len(order)
    note = None
    want = {str(v) for v in ann.get("highlight") or []}
    # cột ngang một chuỗi đọc được tới 25 nhóm: vẽ đủ thì khỏi phải dò lại cùng danh sách ở bảng
    cap = MAX_HBARS if mode == "hbar" and not c and len(ys) == 1 else MAX_CATS
    if total > cap:
        keep = order[:cap]
        missing = [k for k in order[cap:] if k in want]
        if missing:  # nhóm câu trả lời nói tới nằm ngoài các nhóm đầu: vẫn phải có trên biểu đồ
            keep = order[:cap - min(len(missing), 5)] + missing[:5]
        order = keep
        note = f"{len(order)} nhóm lớn nhất trong {total}, đủ ở bảng"
    if c:
        series, n2 = _series_by_color(Profile(p.fields, rows), x, ys[0], c, order)
        note = note or n2
    else:
        series = []
        for y in ys:
            yi = p.idx(y.key)
            by = {str(r[xi]): r[yi] for r in rows}
            series.append({"name": y.label, "values": [by.get(k) for k in order]})
    hl = _hl_index(order, ann.get("highlight"))
    if not hl and len(series) == 1 and not ann.get("threshold"):
        vals = series[0]["values"]
        idx = [i for i, v in enumerate(vals) if v is not None]
        if idx:
            # đánh dấu mọi nhóm đồng hạng (câu trả lời nói “Hà Nội và Bắc Ninh cùng cao nhất”), tối đa 3; quá 3 thì không
            # đánh dấu nhóm nào vì không còn nổi bật
            best = (min if ann.get("low") else max)(vals[i] for i in idx)
            tied = [i for i in idx if vals[i] == best]
            hl = tied if len(tied) <= 3 else []
    kind = {"bar": "bar", "hbar": "hbar", "grouped": "grouped_bar", "stacked": "stacked_bar", "stacked_100": "stacked_bar_100"}[mode]
    return {"kind": kind, "x": {"label": x.label, "kind": x.role, "values": [_disp(k) for k in order]},
            "y": _axis_y(ys), "series": series, "highlight": hl, "note": note}


def _b_heatmap(p: Profile, enc: Enc, ann: dict[str, Any]) -> dict[str, Any] | None:
    x, ys, c = _fields(p, enc)
    xi, yi, ci = p.idx(x.key), p.idx(ys[0].key), p.idx(c.key)
    xs = list(dict.fromkeys(str(r[xi]) for r in (_sorted_time(p, xi) if x.role == "time" else p.rows)))[:30]
    totals: dict[str, float] = {}
    for r in p.rows:
        if _num(r[yi]):
            totals[str(r[ci])] = totals.get(str(r[ci]), 0) + abs(r[yi])
    rows_ = sorted(totals, key=lambda k: -totals[k])[:20]
    grid = {(str(r[ci]), str(r[xi])): r[yi] for r in p.rows}
    return {"kind": "heatmap", "x": {"label": x.label, "kind": x.role, "values": [_disp(k) for k in xs]},
            "rows": {"label": c.label, "values": [_disp(k) for k in rows_]}, "y": _axis_y(ys),
            "matrix": [[grid.get((rk, xk)) for xk in xs] for rk in rows_], "series": [], "highlight": [],
            "note": f"{len(rows_)} {c.label.lower()} lớn nhất" if len(totals) > len(rows_) else None}


def _b_scatter(p: Profile, enc: Enc, ann: dict[str, Any]) -> dict[str, Any] | None:
    _, ys, _ = _fields(p, enc)
    a, b = ys[0], ys[1]
    lab = _first(p, "category") or _first(p, "time")
    ai, bi = p.idx(a.key), p.idx(b.key)
    li = p.idx(lab.key) if lab else None
    pts = [{"label": _disp(r[li]) if li is not None else "", "x": r[ai], "y": r[bi]} for r in p.rows if _num(r[ai]) and _num(r[bi])]
    if len(pts) < 4:
        return None
    return {"kind": "scatter", "x": {"label": a.label, "kind": "number", "format": a.fmt, "unit": a.unit},
            "y": {"label": b.label, "format": b.fmt, "unit": b.unit}, "points": pts[:500], "series": [],
            "highlight": _hl_index([q["label"] for q in pts], ann.get("highlight"))}


def _b_histogram(p: Profile, enc: Enc, ann: dict[str, Any]) -> dict[str, Any] | None:
    _, ys, _ = _fields(p, enc)
    y = ys[0]
    yi = p.idx(y.key)
    vals = sorted(float(r[yi]) for r in p.rows if _num(r[yi]))
    if len(vals) < 20:
        return None
    lo, hi = vals[0], vals[-1]
    if hi == lo:
        return None
    k = max(6, min(24, int(math.sqrt(len(vals)))))
    w = (hi - lo) / k
    counts = [0] * k
    for v in vals:
        counts[min(int((v - lo) / w), k - 1)] += 1
    bins = [{"from": lo + i * w, "to": lo + (i + 1) * w, "count": counts[i]} for i in range(k)]
    med = vals[len(vals) // 2]
    return {"kind": "histogram", "x": {"label": y.label, "kind": "number", "format": y.fmt, "unit": y.unit},
            "y": {"label": "Số dòng", "format": "integer", "unit": ""}, "bins": bins, "series": [], "highlight": [],
            "threshold": {"value": med, "label": f"Trung vị {format_value(med, y.fmt or 'number', y.unit)}", "axis": "x"}}


def _b_dumbbell(p: Profile, enc: Enc, ann: dict[str, Any]) -> dict[str, Any] | None:
    x, ys, _ = _fields(p, enc)
    xi, ai, bi = p.idx(x.key), p.idx(ys[0].key), p.idx(ys[1].key)
    rows = sorted(p.rows, key=lambda r: -(abs((r[bi] or 0) - (r[ai] or 0))))[:MAX_CATS]
    return {"kind": "dumbbell", "x": {"label": x.label, "kind": "category", "values": [_disp(r[xi]) for r in rows]},
            "y": _axis_y(ys), "series": [{"name": ys[0].label, "values": [r[ai] for r in rows]},
                                          {"name": ys[1].label, "values": [r[bi] for r in rows]}],
            "highlight": _hl_index([r[xi] for r in rows], ann.get("highlight"))}


def _auto_line(p: Profile) -> Enc | None:
    t, m = _first(p, "time"), _main_measure(p)
    if not t or not m or t.card < 3:
        return None
    c = _first(p, "category")
    return {"x": t.key, "y": [m.key], "color": c.key if c and len(p.of("category")) == 1 else None}


def _auto_cat(p: Profile) -> Enc | None:
    c, m = _first(p, "category"), _main_measure(p)
    if not c or not m or len(p.of("category")) + len(p.of("time")) != 1:
        return None
    ms = p.of("measure")
    if len(ms) == 2 and not _same_unit(ms) and len(p.rows) >= 4:
        return None  # hai số đo khác đơn vị trên cùng các nhóm: điểm phân tán cho thấy cả hai, cột ngang chỉ vẽ được một
    if len(p.rows) >= 40 and c.card == len(p.rows) and m.card > 10:
        return None  # rất nhiều dòng, mỗi dòng một đối tượng (đơn hàng): xem phân bố, không xếp hạng từng dòng
    return {"x": c.key, "y": [m.key]}


TEMPLATES: dict[str, Template] = {}


def _t(name: str, describe: str, rank: int, needs, auto, build) -> None:
    TEMPLATES[name] = Template(name, describe, rank, needs, auto, build)


_t("line", "Đường theo thời gian (từ 6 kỳ): xu hướng, biến động qua các kỳ; nhiều số đo cùng đơn vị hoặc chia màu theo nhóm (≤5 "
   "đường). Ít kỳ hơn thì dùng cột.",
   10, lambda p, e: _req(p, e, x_roles=("time",), y_max=4, color=None, x_card=(MIN_LINE, MAX_POINTS)),
   _auto_line, lambda p, e, a: _b_line(p, e, a))
_t("area", "Miền theo thời gian cho một số đo cộng được (doanh thu, số đơn): nhấn vào khối lượng tích lũy theo kỳ.",
   40, lambda p, e: _req(p, e, x_roles=("time",), x_card=(3, MAX_POINTS)) or
   (None if (_fields(p, e)[1] and _fields(p, e)[1][0].additive) else "số đo phải cộng được"),
   lambda p: None, lambda p, e, a: _b_line(p, e, a, area=True))
_t("stacked_area", "Miền chồng theo thời gian, chia màu theo nhóm: cơ cấu thay đổi theo thời gian (số đo cộng được).",
   30, lambda p, e: _req(p, e, x_roles=("time",), color=True, x_card=(3, MAX_POINTS)) or
   (None if _fields(p, e)[1][0].additive else "số đo phải cộng được"),
   lambda p: None, lambda p, e, a: _b_line(p, e, a, area=True, stacked=True))
_t("bar", "Cột đứng: so vài kỳ hoặc vài nhóm (≤12), nhất là thời gian ít điểm.",
   20, lambda p, e: _req(p, e, x_roles=("time", "category"), y_max=1, x_card=(2, 12)),
   lambda p: ({"x": _first(p, "time").key, "y": [_main_measure(p).key]}
              if _first(p, "time") and _main_measure(p) and 2 <= _first(p, "time").card < 3 and not _first(p, "category") else None),
   lambda p, e, a: _b_bars(p, e, a, "bar"))
_t("hbar", "Cột ngang xếp hạng: top N, nhóm nào cao/thấp nhất, so nhiều nhóm (nhãn dài đọc được trọn).",
   15, lambda p, e: _req(p, e, x_roles=("category",), y_max=1, x_card=(2, 10_000)),
   _auto_cat, lambda p, e, a: _b_bars(p, e, a, "hbar"))
_t("grouped_bar", "Cột nhóm: so 2–4 số đo cùng đơn vị cho mỗi nhóm, hoặc so nhóm theo 2–5 giá trị của một cột nhóm thứ hai.",
   35, lambda p, e: (_req(p, e, x_roles=("category", "time"), y_min=2, y_max=4, x_card=(2, 15))
                     if not e.get("color") else _req(p, e, x_roles=("category", "time"), color=True, x_card=(2, 15))),
   lambda p: None, lambda p, e, a: _b_bars(p, e, a, "grouped"))
_t("stacked_bar", "Cột chồng: tổng của mỗi nhóm/kỳ và phần đóng góp của từng thành phần (số đo cộng được).",
   45, lambda p, e: _req(p, e, x_roles=("category", "time"), color=True, x_card=(2, 30)) or
   (None if _fields(p, e)[1][0].additive else "số đo phải cộng được"),
   lambda p: None, lambda p, e, a: _b_bars(p, e, a, "stacked"))
_t("stacked_bar_100", "Cột chồng 100%: tỷ trọng, cơ cấu phần trăm của từng thành phần trong mỗi nhóm/kỳ (số đo cộng được).",
   50, lambda p, e: _req(p, e, x_roles=("category", "time"), color=True, x_card=(2, 30)) or
   (None if _fields(p, e)[1][0].additive else "tỷ trọng chỉ có nghĩa với số cộng được"),
   lambda p: None, lambda p, e, a: _b_bars(p, e, a, "stacked_100"))
_t("heatmap", "Bản đồ nhiệt: số đo theo hai chiều cùng lúc (bang × loại thanh toán, tháng × danh mục), tìm ô nổi bật.",
   25, lambda p, e: _req(p, e, x_roles=("category", "time"), color=True, x_card=(2, 30)),
   lambda p: ({"x": (_first(p, "time") or _first(p, "category")).key, "y": [_main_measure(p).key],
               "color": _first(p, "category", ((_first(p, "time") or _first(p, "category")).key,)).key}
              if _main_measure(p) and len(p.of("category")) + len(p.of("time")) == 2 and _first(p, "category")
              and not (_first(p, "time") and _first(p, "time").card >= 3) else None),
   lambda p, e, a: _b_heatmap(p, e, a))
_t("scatter", "Điểm phân tán: quan hệ giữa hai số đo khác nhau trên cùng các nhóm (giá trị đơn và tỉ lệ trễ theo bang).",
   55, lambda p, e: (None if len(_fields(p, e)[1]) == 2 and all(f.role == "measure" for f in _fields(p, e)[1])
                     and len(p.rows) >= 4 else "cần đúng hai số đo và ít nhất 4 dòng"),
   lambda p: ({"x": None, "y": [p.of("measure")[0].key, p.of("measure")[1].key]}
              if len(p.of("measure")) == 2 and not _same_unit(p.of("measure")) and len(p.rows) >= 4 else None),
   lambda p, e, a: _b_scatter(p, e, a))
_t("histogram", "Histogram: phân bố của một số đo trên nhiều dòng (thời gian giao thường bao lâu, giá trị đơn phân bố thế nào).",
   60, lambda p, e: (None if len(_fields(p, e)[1]) == 1 and len(p.rows) >= 20 else "cần một số đo và ít nhất 20 dòng"),
   lambda p: ({"x": None, "y": [_main_measure(p).key]}
              if _main_measure(p) and len(p.rows) >= 20 and not p.of("time") and _main_measure(p).card > 10
              and (not p.of("category") or p.of("category")[0].card == len(p.rows)) else None),
   lambda p, e, a: _b_histogram(p, e, a))
_t("dumbbell", "Dumbbell: mỗi nhóm hai giá trị cùng đơn vị (năm trước/năm nay, kế hoạch/thực tế), nhấn vào khoảng chênh.",
   38, lambda p, e: _req(p, e, x_roles=("category",), y_min=2, y_max=2, x_card=(2, 40)),
   lambda p: ({"x": _first(p, "category").key, "y": [f.key for f in p.of("measure")]}
              if _first(p, "category") and len(p.of("measure")) == 2 and _same_unit(p.of("measure")) else None),
   lambda p, e, a: _b_dumbbell(p, e, a))

# mẫu dựng từ dữ liệu riêng của câu trả lời (không từ bảng kết quả): thác nước, dốc thứ hạng, so hai kỳ, đối chiếu
SPECIAL = {
    "waterfall": "Thác nước: đi từ số kỳ trước tới số kỳ này qua mức đóng góp của từng nhóm (câu hỏi vì sao tăng/giảm).",
    "slope": "Dốc thứ hạng: thứ hạng của mỗi nhóm theo hai cách xếp.",
    "compare_bars": "Hai cột: số kỳ được hỏi và kỳ so sánh.",
    "reconcile": "Cột ngang đối chiếu: số đã kiểm và số người dùng đưa.",
}


# ================================================================== 3. chọn mẫu (LLM đề xuất, code kiểm)
class _Pick(BaseModel):
    chart: str
    x: str | None = None
    y: list[str] = Field(default_factory=list)
    color: str | None = None
    title: str = ""


PICK_PROMPT = """Bạn chọn MỘT mẫu biểu đồ giúp người đọc thấy ngay câu trả lời cho câu hỏi. Đọc câu hỏi để biết họ muốn xem gì
(xu hướng, xếp hạng, so sánh, cơ cấu/tỷ trọng, phân bố, quan hệ, hai chiều cùng lúc), rồi chọn mẫu hợp nhất trong thư viện và gán
cột (đúng tên cột trong hồ sơ) vào x, y (danh sách cột số đo), color (cột nhóm chia màu, nếu mẫu cần).
Quy tắc: mỗi mẫu có yêu cầu riêng, chọn mẫu mà dữ liệu đáp ứng; tỷ trọng chỉ dùng cho số đo cộng được; không bao giờ đặt hai số đo
khác đơn vị lên cùng trục. Câu hỏi muốn xem một tổng gồm những phần nào (“chia theo loại”, “gồm”, “cơ cấu”, “thành phần”) thì dùng
cột chồng (miền chồng khi theo thời gian, cột chồng 100% khi hỏi tỷ trọng); cột nhóm dành cho câu so sánh các nhóm với nhau
(“so với”, “năm này và năm kia”) khi ít nhóm; mỗi nhóm hai kỳ mà nhiều nhóm (trên 6) thì dumbbell, đừng bỏ một kỳ. title: tiêu đề tiếng Việt ngắn (≤ 10 từ) nói biểu đồ cho thấy gì, kèm kỳ nếu câu hỏi có,
viết bằng số (“năm 2025”, “2024 và 2025”); không chứa số liệu (doanh thu, số đơn)."""

_cache: dict[str, dict[str, Any]] = {}


def _pick_llm(question: str, p: Profile, valid: list[str]) -> dict[str, Any] | None:
    from lvda.rag.gateway import get_gateway, wrap_data

    lib = [{"mẫu": n, "dùng khi": TEMPLATES[n].describe} for n in valid]
    sample = [dict(zip([f.key for f in p.fields], r, strict=False)) for r in p.rows[:3]]
    user = (f"{PICK_PROMPT}\n\nCâu hỏi: {wrap_data(question)}\nHồ sơ dữ liệu ({len(p.rows)} dòng): {wrap_data(p.describe())}\n"
            f"Vài dòng đầu: {wrap_data(sample)}\nThư viện mẫu: {wrap_data(lib)}")
    key = hashlib.sha1(json.dumps([question, p.describe(), valid], ensure_ascii=False, default=str).encode()).hexdigest()
    if key in _cache:
        return _cache[key]
    r = get_gateway().chat_json("fast", "pick_chart", user, _Pick, max_tokens=200)
    out = r.data.model_dump()
    _cache[key] = out
    if len(_cache) > 500:
        _cache.pop(next(iter(_cache)))
    return out


def choose(question: str, p: Profile, use_llm: bool = True) -> tuple[str, Enc, str] | None:
    """(mẫu, encoding, nguồn). Mẫu nào có cách gán tự động hợp lệ thì vào danh sách; LLM chọn trong đó (có thể gán khác); không
    có LLM hoặc LLM chọn sai yêu cầu thì lấy mẫu hợp lệ có thứ hạng cao nhất."""
    autos = {n: t.auto(p) for n, t in TEMPLATES.items()}
    valid_auto = sorted([n for n, e in autos.items() if e is not None and TEMPLATES[n].needs(p, e) is None],
                        key=lambda n: TEMPLATES[n].rank)
    # mẫu không có cách gán tự động vẫn đưa LLM chọn (miền chồng, cột chồng 100%…), miễn dữ liệu có đủ loại cột nó cần
    offer = [n for n in TEMPLATES if n in valid_auto or _could(n, p)]
    from lvda import ablate

    if use_llm and len(offer) > 1 and not ablate.on("chart_llm"):
        try:
            pick = _pick_llm(question, p, offer)
        except Exception:  # noqa: BLE001 - không có LLM / LLM trả sai lược đồ: dùng mẫu mặc định
            pick = None
        if pick and pick.get("chart") in TEMPLATES:
            enc = {"x": pick.get("x"), "y": [y for y in pick.get("y") or [] if p.get(y)], "color": pick.get("color"),
                   "title": (pick.get("title") or "").strip()[:80]}
            if not enc["y"] and _main_measure(p):
                enc["y"] = [_main_measure(p).key]
            why = TEMPLATES[pick["chart"]].needs(p, enc)
            if why is None:
                return pick["chart"], enc, "llm"
            log.info("chart: LLM chọn %s nhưng %s, dùng mẫu mặc định", pick["chart"], why)
    if valid_auto:
        return valid_auto[0], autos[valid_auto[0]], "default"
    return None


def _could(name: str, p: Profile) -> bool:
    """Dữ liệu có đủ loại cột cho mẫu không (để đưa vào danh sách cho LLM chọn)."""
    nt, nc, nm = len(p.of("time")), len(p.of("category")), len(p.of("measure"))
    add = any(f.additive for f in p.of("measure"))
    return {
        "area": nt >= 1 and add, "stacked_area": nt >= 1 and nc >= 1 and add, "grouped_bar": (nc + nt >= 1 and nm >= 2) or nc + nt >= 2,
        "stacked_bar": nc + nt >= 2 and add, "stacked_bar_100": nc + nt >= 2 and add, "heatmap": nc + nt >= 2,
        "scatter": nm >= 2 and len(p.rows) >= 4, "histogram": nm >= 1 and len(p.rows) >= 20, "dumbbell": nc >= 1 and nm >= 2,
        "line": nt >= 1, "bar": nc + nt >= 1, "hbar": nc >= 1,
    }.get(name, False)


# ================================================================== điểm vào
def _special(answer: dict[str, Any], hint: dict[str, Any] | None, period: str | None) -> dict[str, Any] | None:
    cd = answer.get("chart_data") or {}
    if cd.get("waterfall"):
        w = cd["waterfall"]
        return {"kind": "waterfall", "title": w["title"], "steps": w["steps"], "y": {"label": "", "format": w["format"], "unit": w["unit"]},
                "series": [], "highlight": []}
    if cd.get("histogram"):
        # phân bố: cột dọc giữ đúng thứ tự khoảng giá trị (xếp theo độ cao thì mất hình dạng phân bố)
        h = cd["histogram"]
        return {"kind": "bar", "title": h["title"], "x": {"label": h.get("x_label") or "", "kind": "category", "values": h["labels"]},
                "y": {"label": h.get("y_label") or "", "format": "integer", "unit": ""},
                "series": [{"name": h.get("y_label") or "", "values": h["values"]}], "highlight": [h.get("peak", 0)]}
    if cd.get("composition"):
        c = cd["composition"]
        pairs = sorted(zip(c["labels"], c["values"], strict=False), key=lambda x: -x[1])
        return {"kind": "hbar", "title": c["title"], "x": {"label": "", "kind": "category", "values": [_disp(k) for k, _ in pairs[:MAX_CATS]]},
                "y": {"label": "", "format": c["format"], "unit": c["unit"]}, "series": [{"name": "", "values": [v for _, v in pairs[:MAX_CATS]]}],
                "highlight": [0], "share_of_total": sum(v for _, v in pairs)}
    if hint and hint.get("slope"):
        s = hint["slope"]
        return {"kind": "slope", "title": s["title"], "items": s["items"], "a_name": s["a_name"], "b_name": s["b_name"],
                "y": {"label": "Hạng", "format": "rank", "unit": ""}, "series": [],
                "highlight": [i for i, it in enumerate(s["items"]) if it["label"] in (s.get("highlight") or [])]}
    if hint and hint.get("bars"):
        bars = hint["bars"]
        return {"kind": "hbar", "title": hint.get("title") or "Đối chiếu", "x": {"label": "", "kind": "category", "values": [b[0] for b in bars]},
                "y": {"label": "", "format": hint.get("format"), "unit": hint.get("unit") or ""},
                "series": [{"name": "", "values": [b[1] for b in bars]}], "highlight": [i for i, b in enumerate(bars) if b[2]]}
    return None


def _compare_bars(answer: dict[str, Any], result: dict[str, Any], p: Profile, period: str | None) -> dict[str, Any] | None:
    cmp_ = answer.get("compare") or {}
    rows = result.get("rows") or []
    if len(rows) != 1 or len(rows[0]) != 1 or not p.fields:
        return None
    a, b = rows[0][0], cmp_["rows"][0][-1]
    if not (_num(a) and _num(b)):
        return None
    f = p.fields[0]
    return {"kind": "bar", "title": f"{f.label}: {period or 'kỳ được hỏi'} so với {cmp_.get('label') or 'kỳ trước'}",
            "x": {"label": "", "kind": "time", "values": [cmp_.get("label") or "Kỳ trước", period or "Kỳ được hỏi"]},
            "y": {"label": f.label, "format": f.fmt, "unit": f.unit}, "series": [{"name": f.label, "values": [b, a]}],
            "highlight": [1], "delta": {"value": a - b, "pct": (a - b) / abs(b) * 100 if b else None}}


def charts_for(run: dict[str, Any], hint: dict[str, Any] | None = None, use_llm: bool = True) -> list[dict[str, Any]]:
    """Biểu đồ cho một lượt trả lời (thường 0 hoặc 1). Lỗi ở đây không được làm hỏng câu trả lời."""
    try:
        return _charts_for(run, hint, use_llm)
    except Exception:  # noqa: BLE001
        log.exception("chart")
        return []


def _charts_for(run: dict[str, Any], hint: dict[str, Any] | None, use_llm: bool) -> list[dict[str, Any]]:
    answer = run.get("answer") or {}
    if run.get("final_verdict") == "red" or run.get("status") not in ("answered", "replied"):
        return []
    it = run.get("interpretation") or {}
    period = (it.get("base_time") or it.get("time") or {}).get("label")
    sp = _special(answer, hint, period)
    if sp:
        return [_finish(sp, period, None)]
    if run.get("status") != "answered":
        return []
    ann: dict[str, Any] = {"highlight": answer.get("focus"), "low": (it.get("top") or {}).get("order") == "asc"}
    if hint and hint.get("table"):
        table, meta = hint["table"], hint.get("columns")
        ann.update(highlight=hint.get("highlight"), threshold=hint.get("threshold"), sort_desc=hint.get("sort_desc"))
    else:
        table, meta = run.get("result") or {}, answer.get("columns")
    if not table.get("rows"):
        return []
    p = profile(table, meta)
    if (answer.get("compare") or {}).get("rows"):
        c = _compare_bars(answer, table, p, period)
        return [_finish(c, period, None)] if c else []
    if len(table["rows"]) < 2:
        return []
    picked = choose(run.get("question") or "", p, use_llm=use_llm)
    if not picked:
        return []
    name, enc, source = picked
    spec = TEMPLATES[name].build(p, enc, ann)
    if not spec:
        return []
    th = ann.get("threshold")
    if th is not None and spec["kind"] in ("hbar", "bar", "line"):
        f = p.get((enc.get("y") or [None])[0]) or _main_measure(p)
        spec["threshold"] = {"value": th, "label": f"Ngưỡng {format_value(th, (f.fmt if f else None) or 'number', f.unit if f else '')}"}
    spec["source"] = source
    return [_finish(spec, period, enc.get("title"))]


def _finish(spec: dict[str, Any], period: str | None, title: str | None) -> dict[str, Any]:
    spec.setdefault("title", title or "")
    if not spec.get("title"):
        y = (spec.get("y") or {}).get("label") or (spec.get("series") or [{}])[0].get("name") or ""
        x = (spec.get("x") or {}).get("label") or ""
        spec["title"] = f"{y} theo {x.lower()}" if y and x else (y or x)
    spec.setdefault("subtitle", period)
    for k in ("note", "threshold", "highlight"):
        spec.setdefault(k, None if k != "highlight" else [])
    spec.setdefault("series", [])
    return spec


# ================================================================== chọn mẫu bằng LLM sau khi đã trả lời
def _inputs(run: dict[str, Any], hint: dict[str, Any] | None) -> tuple[dict[str, Any], list[dict[str, Any]] | None] | None:
    """Bảng và mô tả cột mà biểu đồ dựng từ đó (bảng gốc của phép tính trên kết quả, hoặc kết quả của lượt)."""
    answer = run.get("answer") or {}
    if run.get("status") != "answered" or run.get("final_verdict") == "red" or (answer.get("compare") or {}).get("rows"):
        return None
    if answer.get("chart_data") or (hint and (hint.get("slope") or hint.get("bars"))):
        return None
    if hint and hint.get("table"):
        return hint["table"], hint.get("columns")
    return run.get("result") or {}, answer.get("columns")


def can_refine(run: dict[str, Any], hint: dict[str, Any] | None) -> bool:
    """Có từ hai mẫu hợp lệ trở lên để LLM chọn: câu trả lời trả ngay với mẫu mặc định, giao diện gọi refine sau."""
    from lvda import ablate

    if ablate.on("chart_llm"):
        return False
    inp = _inputs(run, hint)
    if not inp or len(inp[0].get("rows") or []) < 2:
        return False
    p = profile(*inp)
    autos = {n: t.auto(p) for n, t in TEMPLATES.items()}
    valid = [n for n, e in autos.items() if e is not None and TEMPLATES[n].needs(p, e) is None]
    return len([n for n in TEMPLATES if n in valid or _could(n, p)]) > 1


def slim_hint(hint: dict[str, Any] | None) -> dict[str, Any] | None:
    """Phần nhỏ của gợi ý biểu đồ cần lưu để refine dựng lại (bảng gốc đã nằm trong interpretation.base_table)."""
    if not hint:
        return None
    return {k: hint.get(k) for k in ("highlight", "threshold", "sort_desc", "columns") if hint.get(k) is not None} or None


def refine(run: dict[str, Any]) -> list[dict[str, Any]]:
    """Chọn lại biểu đồ bằng LLM cho một lượt đã lưu (gọi từ API sau khi câu trả lời đã hiện)."""
    answer = run.get("answer") or {}
    hint = answer.get("chart_hint")
    base = (run.get("interpretation") or {}).get("base_table")
    if hint is not None and base:
        hint = {**hint, "table": base}
    return charts_for(run, hint, use_llm=True)
