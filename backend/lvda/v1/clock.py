"""The clock of the V1 engine: what "today" is, what data each database has, and how a structured period spec becomes
dates.

- `today()` is the only source of the current date in V1. `LVDA_TODAY=YYYY-MM-DD` overrides it (evaluation runs pin
  the date the datasets were written against).
- Relative periods ("tháng trước", "năm nay", "30 ngày qua") are anchored at `today()`, not at the last data date
  (owner decision 1): when the warehouse has no data for them the engine asks back, saying what range exists.
- A period spec is the structured output of the understanding call (kind, grain, year, month, …: the fields of
  `lvda.rag.timeparse.TimeIR`). The model never computes dates; this module does, with the Vietnamese calendar for
  events (lvda.rag.calendar_vn).
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from typing import Any

from lvda.rag import calendar_vn as cal
from lvda.rag.m0 import _add_months, _period, _span
from lvda.v1.schema import period_kind

GRAINS = ("day", "week", "month", "quarter", "year")


def today() -> date:
    raw = (os.getenv("LVDA_TODAY") or "").strip()
    if raw:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            pass
    return date.today()


def data_range(database_id: int) -> dict[str, date] | None:
    """{"start", "end"} (both inclusive) of the warehouse's business data, or None when it has no time column."""
    from lvda.profile import data_range as dr

    r = dr(database_id)
    return {"start": r["start"], "end": r["end"]} if r else None


def range_text(r: dict[str, date] | None) -> str:
    if not r:
        return "không rõ"
    return f"{r['start'].strftime('%d/%m/%Y')} đến {r['end'].strftime('%d/%m/%Y')}"


# ------------------------------------------------------------------ spans
def span(grain: str, s: date, e: date, label: str | None = None, window: str = "calendar") -> dict[str, Any]:
    sp = _span(grain if grain in GRAINS else "range", s, e, window)
    if label:
        sp["label"] = label
    return sp


def bounds(sp: dict[str, Any]) -> tuple[date, date]:
    return date.fromisoformat(str(sp["start"])[:10]), date.fromisoformat(str(sp["end"])[:10])


def overlaps(sp: dict[str, Any], r: dict[str, date] | None) -> bool:
    if not r:
        return True
    s, e = bounds(sp)
    return s <= r["end"] and e > r["start"]


def covers(sp: dict[str, Any], r: dict[str, date] | None) -> bool:
    if not r:
        return True
    s, e = bounds(sp)
    return s >= r["start"] and e <= r["end"] + timedelta(days=1)


def _point(v: Any, end: bool) -> date | None:
    """'2017' / '2017-03' / '2017-03-05' → first (or last, end=True) day."""
    s = str(v or "").strip()
    try:
        if len(s) == 4 and s.isdigit():
            return date(int(s), 12, 31) if end else date(int(s), 1, 1)
        if len(s) == 7:
            y, m = int(s[:4]), int(s[5:7])
            first = date(y, m, 1)
            return _add_months(first, 1) - timedelta(days=1) if end else first
        if len(s) >= 10:
            return date.fromisoformat(s[:10])
    except ValueError:
        return None
    return None


def _calendar(grain: str, year: int, spec: dict[str, Any]) -> dict[str, Any] | None:
    q, m, d = spec.get("quarter"), spec.get("month"), spec.get("day")
    try:
        if m and d:
            x = date(year, int(m), int(d))
            return span("day", x, x + timedelta(days=1))
        if m:
            s = date(year, int(m), 1)
            return span("month", s, _add_months(s, 1))
        if q and 1 <= int(q) <= 4:
            s = date(year, (int(q) - 1) * 3 + 1, 1)
            return span("quarter", s, _add_months(s, 3))
        return span("year", date(year, 1, 1), date(year + 1, 1, 1))
    except (ValueError, TypeError):
        return None


def _relative(spec: dict[str, Any], anchor: date) -> dict[str, Any] | None:
    kind, grain = spec.get("kind"), spec.get("grain") or "month"
    if grain not in GRAINS:
        grain = "month"
    if kind == "relative":
        off = spec.get("offset")
        off = -1 if off is None else int(off)
        n = max(1, min(int(spec.get("n") or 1), 120))
        s, _ = _period(grain, anchor, off - (n - 1))
        _, e = _period(grain, anchor, off)
        if n == 1:
            return span(grain, s, e) | {"relative": True}
        lab = f"{n} {_unit(grain)} gần nhất (từ {s.strftime('%d/%m/%Y')} đến {(e - timedelta(days=1)).strftime('%d/%m/%Y')})"
        return span("range", s, e, lab) | {"relative": True, "split": grain}
    if kind == "rolling":
        n = max(1, min(int(spec.get("n") or 1), 3650))
        e = anchor + timedelta(days=1)
        if grain in ("day", "week"):
            s = e - timedelta(days=n * (7 if grain == "week" else 1))
        else:
            s = _add_months(e, -n * {"quarter": 3, "year": 12}.get(grain, 1))
        return span("range", s, e, f"{n} {_unit(grain)} qua (tới {anchor.strftime('%d/%m/%Y')})", "rolling") | {"relative": True}
    if kind == "to_date":
        s, _ = _period(grain, anchor, int(spec.get("offset") or 0))
        return span("range", s, anchor + timedelta(days=1), f"từ {s.strftime('%d/%m/%Y')} đến {anchor.strftime('%d/%m/%Y')}",
                    "todate") | {"relative": True}
    return None


def _unit(grain: str) -> str:
    return {"day": "ngày", "week": "tuần", "month": "tháng", "quarter": "quý", "year": "năm"}.get(grain, "kỳ")


def _years(r: dict[str, date] | None, now: date) -> list[int]:
    lo = r["start"].year if r else now.year - 3
    hi = r["end"].year if r else now.year
    return list(range(hi, lo - 1, -1))


def resolve(spec: dict[str, Any] | None, database_id: int, now: date | None = None) -> dict[str, Any]:
    """One period spec → {"period": span | None, "all": bool, "ask": {...} | None, "why": str | None}.

    ask: the spec cannot be resolved to one period that has data: {"reason": no_data | ambiguous | unknown_calendar |
    incomplete, "options": [span…], "asked": span | None}. Code never guesses a missing year when the data has several."""
    now = now or today()
    r = data_range(database_id)
    spec = dict(spec or {})
    kind = period_kind(spec)
    if kind == "none":
        return {"period": None, "all": False}
    if kind == "all":
        return {"period": None, "all": True}
    if spec.get("unknown"):
        return {"period": None, "ask": {"reason": "unknown_calendar", "options": [], "name": str(spec["unknown"])[:60]}}
    sp: dict[str, Any] | None = None
    if kind in ("relative", "rolling", "to_date"):
        sp = _relative(spec, now)
    elif kind == "range":
        s = _point(spec.get("start"), False) or (r["start"] if r else None)
        end_raw = str(spec.get("end") or "").lower()
        e = now if end_raw in ("", "now", "today", "nay") else _point(spec.get("end"), True)
        if s is None or e is None or e < s:
            return {"period": None, "ask": {"reason": "incomplete", "options": []}}
        sp = span("range", s, e + timedelta(days=1))
        if r and e > r["end"] and s <= r["end"]:
            # "từ 2017 đến nay": the data stops earlier, so the open end is the last data day (no data is lost)
            sp = span("range", s, r["end"] + timedelta(days=1)) | {"clipped": True}
    elif kind == "absolute":
        y = spec.get("year")
        if y:
            sp = _calendar("", int(y), spec)
        elif spec.get("month") or spec.get("quarter"):
            cands = [c for yy in _years(r, now) if (c := _calendar("", yy, spec)) and overlaps(c, r)]
            if len(cands) == 1:
                sp = cands[0] | {"inferred_year": True}
            elif cands:
                return {"period": None, "ask": {"reason": "ambiguous", "options": cands[:3]}}
            else:
                return {"period": None, "ask": {"reason": "no_data", "options": latest_options(r, spec.get("grain") or "month")}}
        else:
            return {"period": None, "ask": {"reason": "incomplete", "options": []}}
    elif kind == "event":
        ev = cal.events(database_id).get(str(spec.get("event") or ""))
        if not ev:
            return {"period": None, "ask": {"reason": "unknown_calendar", "options": [], "name": str(spec.get("event") or "")}}
        scope = spec.get("scope")

        def at(yy: int) -> dict[str, Any] | None:
            o = cal.occurrence(ev, yy, scope)
            if not o:
                return None
            s, e = o
            g = "month" if scope == "month" else "range"
            return span(g, s, e, cal.label(ev, s, e, scope, yy)) | {"event": spec.get("event")}

        if spec.get("year"):
            sp = at(int(spec["year"]))
        else:
            cands = [c for yy in _years(r, now) if (c := at(yy)) and overlaps(c, r)]
            if len(cands) == 1:
                sp = cands[0] | {"inferred_year": True}
            elif cands:
                return {"period": None, "ask": {"reason": "ambiguous", "options": cands[:3], "name": ev["name"]}}
            else:
                return {"period": None, "ask": {"reason": "no_data", "options": [], "name": ev["name"]}}
    if sp is None:
        return {"period": None, "ask": {"reason": "incomplete", "options": []}}
    if not overlaps(sp, r):
        opts = []
        if sp.get("relative") and r:
            alt = _relative(spec, r["end"])  # the same phrase counted from the last data day
            if alt and overlaps(alt, r):
                opts.append(alt | {"note": "tính từ ngày dữ liệu mới nhất"})
        opts += latest_options(r, sp.get("grain") if sp.get("grain") in GRAINS else spec.get("grain") or "month")
        return {"period": None, "ask": {"reason": "no_data", "asked": sp, "options": dedup(opts)[:3]}}
    return {"period": sp, "all": False}


def latest_options(r: dict[str, date] | None, grain: str) -> list[dict[str, Any]]:
    """Periods that do have data, to offer when the asked one has none: the latest period of the same grain that holds
    data (and the one before it when the latest is partial)."""
    if not r:
        return []
    g = grain if grain in ("month", "quarter", "year") else "month"
    s, e = _period(g, r["end"], 0)
    out = [span(g, s, e) | {"note": "kỳ gần nhất có dữ liệu"}]
    if e > r["end"] + timedelta(days=1):
        ps, pe = _period(g, r["end"], -1)
        if pe > r["start"]:
            out.append(span(g, ps, pe) | {"note": "kỳ đầy đủ gần nhất"})
    return out


def dedup(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen, out = set(), []
    for sp in spans:
        k = (sp.get("start"), sp.get("end"))
        if k not in seen:
            seen.add(k)
            out.append(sp)
    return out


def union(spans: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Smallest span holding every period (the frame's "time" for the harness and for the ad-hoc prompt)."""
    if not spans:
        return None
    if len(spans) == 1:
        return spans[0]
    s = min(bounds(x)[0] for x in spans)
    e = max(bounds(x)[1] for x in spans)
    return span("range", s, e, " và ".join(x["label"] for x in spans))
