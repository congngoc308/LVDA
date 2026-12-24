"""Answer text for compiled metrics. Every number comes from the result rows or from one fixed operation on them
(difference, relative change, share, rank); the numeric guard (lvda.rag.execute.numeric_guard) checks the text.

Plain single-period answers and the dimensions the app's composer knows go through `lvda.agent.answer.compose`
unchanged; this module covers what frames add: several periods, other time grains, the customer city, a threshold, the
n-th group, a group's share and rank.
"""

from __future__ import annotations

import re
from typing import Any

from lvda.agent.answer import _label, compose, format_value
from lvda.agent.nlu import DIMENSIONS
from lvda.v1.catalog_view import METRIC_DIMS, TIME_LABEL


def key_label(v: Any, grain: str | None) -> str:
    s = str(v)
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    q = re.fullmatch(r"(\d{4})-Q([1-4])", s)
    if q:
        return f"quý {q.group(2)}/{q.group(1)}"
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if grain == "day":
            return f"{d:02d}/{mo:02d}/{y}"
        if grain == "week":
            return f"tuần từ {d:02d}/{mo:02d}/{y}"
        if grain == "quarter":
            return f"quý {(mo - 1) // 3 + 1}/{y}"
        if grain == "year":
            return f"năm {y}"
        return f"tháng {mo}/{y}"
    return _label(v)


def dim_label(dim: str | None) -> str:
    if not dim:
        return ""
    if dim in TIME_LABEL:
        return TIME_LABEL[dim].lower()
    if dim in METRIC_DIMS:
        return METRIC_DIMS[dim][0].split(" (", 1)[0].lower()
    return str(dim)


def _pct(a: float, b: float) -> str | None:
    if not b:
        return None
    return f"{(a - b) / abs(b) * 100:+.1f}".replace(".", ",").replace("-", "−") + "%"


def answer(metric: dict[str, Any], frame: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """→ {text, headline, points, columns, numbers (derived numbers the guard must accept)}."""
    fmt, unit, name = metric.get("format", "number"), metric.get("unit") or "", metric["name_vi"]
    fv = lambda v: format_value(v, fmt, unit)  # noqa: E731
    rows, cols = result.get("rows") or [], result.get("columns") or []
    periods = frame.get("periods") or []
    dim, shape = frame.get("dim"), frame.get("shape")
    when = (" " + periods[0]["label"]) if len(periods) == 1 else ("" if periods else " (toàn bộ dữ liệu)")
    columns = [{"key": c, "label": (DIMENSIONS.get(c) or {}).get("label") or dim_label(c).capitalize() or name,
                "kind": "dimension" if j < len(cols) - 1 and c not in ("share", "rank_position", "group_count") else "measure",
                "format": None, "unit": None} for j, c in enumerate(cols)]
    for c in columns:
        if c["key"] == metric["id"] or c["key"] == cols[-1] and c["kind"] == "measure":
            c.update(label=name, format=fmt, unit=unit)
    if not rows or all(r[cols.index(metric["id"]) if metric["id"] in cols else -1] is None for r in rows):
        return {"text": f"Không có dữ liệu cho {name.lower()}{when}.", "headline": None, "columns": columns, "empty": True}
    mi = cols.index(metric["id"]) if metric["id"] in cols else len(cols) - 1
    numbers: list[str] = []
    grain_key = frame.get("_grain_key")
    # several periods (with or without another dimension)
    if len(periods) > 1 and grain_key in cols:
        gi = cols.index(grain_key)
        other = [j for j in range(len(cols)) if j not in (gi, mi)]
        g = grain_key if grain_key in TIME_LABEL else None
        # the group key is the start date of each period: name it by its own label (quý 2/2018, Tết 2018), not as a month
        by_start = {str(p.get("start"))[:10]: p["label"] for p in periods if p.get("label")}

        def plab(v: Any) -> str:
            return by_start.get(str(v)[:10]) or key_label(v, g)

        if not other:
            seq = sorted(rows, key=lambda r: str(r[gi]))
            parts = [f"{plab(r[gi])}: {fv(r[mi])}" for r in seq]
            text = f"{name}: " + "; ".join(parts) + "."
            if len(seq) == 2 and seq[0][mi] is not None and seq[1][mi] is not None:
                a, b = float(seq[0][mi]), float(seq[1][mi])
                d = b - a
                word = "tăng" if d >= 0 else "giảm"
                pc = _pct(b, a)
                later = plab(seq[1][gi])
                text += f" {later[:1].upper() + later[1:]} so với {plab(seq[0][gi])}: {word} {fv(abs(d))}" + (f" ({pc})" if pc else "") + "."
                numbers += [fv(abs(d)).split(" ")[0].rstrip("%"), (pc or "").strip("+−%")]
            return {"text": text, "headline": fv(seq[-1][mi]), "columns": columns, "numbers": numbers}
        oi = other[0]
        if cols[oi] in TIME_LABEL:  # a series inside each period: "năm 2017: tháng 1/2017 …; năm 2018: …"
            per: dict[Any, list] = {}
            for r in rows:
                per.setdefault(r[gi], []).append(r)
            parts = [f"{plab(k)}: " + ", ".join(f"{key_label(r[oi], cols[oi])} {fv(r[mi])}" for r in sorted(rs, key=lambda r: str(r[oi])))
                     for k, rs in sorted(per.items(), key=lambda kv: str(kv[0]))]
            return {"text": f"{name} theo {dim_label(cols[oi])}: " + "; ".join(parts) + ".", "headline": None, "columns": columns}
        groups: dict[Any, list] = {}
        for r in rows:
            groups.setdefault(r[oi], []).append(r)
        parts = []
        for k, rs in groups.items():
            rs = sorted(rs, key=lambda r: str(r[gi]))
            parts.append(f"{_label(k)}: " + ", ".join(f"{plab(r[gi])} {fv(r[mi])}" for r in rs))
        return {"text": f"{name} theo {dim_label(cols[oi])}: " + "; ".join(parts) + ".", "headline": None, "columns": columns}
    if not dim:
        out = compose(metric, {"time": periods[0] if len(periods) == 1 else None, "dimension": None}, result)
        return out
    di = cols.index(dim) if dim in cols else 0
    if shape in ("share", "rank_of") and "share" in cols:
        si, ri, ni = cols.index("share"), cols.index("rank_position"), cols.index("group_count")
        parts = []
        for r in rows[:5]:
            share = f"{float(r[si]) * 100:.1f}".replace(".", ",") + "%" if r[si] is not None else None
            additive = fmt in ("currency", "integer")
            bit = f"{_label(r[di])}: {fv(r[mi])}"
            if additive and share and shape == "share":
                bit += f", chiếm {share} tổng {name.lower()}"
            bit += f", đứng thứ {r[ri]}/{r[ni]}"
            parts.append(bit)
            numbers += [share.rstrip("%") if share else "", str(r[ri]), str(r[ni])]
        return {"text": f"{name}{when} theo {dim_label(dim)}: " + "; ".join(parts) + ".", "headline": None, "columns": columns,
                "numbers": [n for n in numbers if n]}
    g = dim if dim in TIME_LABEL else None
    lab = lambda v: key_label(v, g) if g else _label(v)  # noqa: E731
    if frame.get("threshold"):
        t = frame["threshold"]
        tv = f"{t.get('value'):g}" + ("%" if t.get("pct") else "")
        lst = ", ".join(f"{lab(r[di])} ({fv(r[mi])})" for r in rows[:15])
        return {"text": f"{name}{when}: {len(rows)} {dim_label(dim)} có {name.lower()} {t.get('op')} {tv}: {lst}.",
                "headline": str(len(rows)), "columns": columns, "numbers": [str(len(rows)), f"{t.get('value'):g}"]}
    if frame.get("offset") and frame.get("limit") == 1 and rows:
        n = int(frame["offset"]) + 1
        word = "thấp" if frame.get("sort") == "asc" else "cao"
        return {"text": f"Đứng thứ {n} theo {name.lower()} ({word} xuống){when}: {lab(rows[0][di])} với {fv(rows[0][mi])}.",
                "headline": fv(rows[0][mi]), "columns": columns, "numbers": [str(n)]}
    if frame.get("limit") == 1 and rows:
        word = "thấp nhất" if frame.get("sort") == "asc" else "cao nhất"
        return {"text": f"{dim_label(dim).capitalize()} có {name.lower()} {word}{when}: {lab(rows[0][di])} với {fv(rows[0][mi])}.",
                "headline": fv(rows[0][mi]), "headline_note": f"{word}, {lab(rows[0][di])}", "columns": columns}
    if dim in DIMENSIONS and len(periods) <= 1:
        top = {"n": frame.get("limit") or 30, "order": frame.get("sort") or "desc"} if dim != "month" else None
        out = compose(metric, {"time": periods[0] if periods else None, "dimension": dim, "top": top}, result)
        return out
    valid = [r for r in rows if r[mi] is not None]
    if g:  # a time series (day, week, quarter, year)
        peak = max(valid, key=lambda r: r[mi])
        low = min(valid, key=lambda r: r[mi])
        text = (f"{name} theo {dim_label(dim)}{when}: {len(rows)} kỳ, từ {lab(rows[0][di])} đến {lab(rows[-1][di])}; cao nhất "
                f"{lab(peak[di])} với {fv(peak[mi])}, thấp nhất {lab(low[di])} với {fv(low[mi])}.")
        pts = [f"{lab(r[di])}: {fv(r[mi])}" for r in rows[:12]]
        return {"text": text, "headline": fv(peak[mi]), "columns": columns, "points": pts, "numbers": [str(len(rows))]}
    word = "thấp nhất" if frame.get("sort") == "asc" else "cao nhất"
    text = (f"{name} theo {dim_label(dim)}{when}: {word} là {lab(valid[0][di])} với {fv(valid[0][mi])}, trong {len(rows)} "
            f"{dim_label(dim).split(' của ')[0]}.")
    pts = [f"{lab(r[di])}: {fv(r[mi])}" for r in valid[:10]]
    return {"text": text, "headline": fv(valid[0][mi]), "columns": columns, "points": pts, "numbers": [str(len(rows))]}
