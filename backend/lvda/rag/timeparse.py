"""Hiểu mốc thời gian khi luật M0 không bắt được: chia việc cho đúng người.

  1. Luật M0 (m0.parse_time): cách nói quen ("tháng 7/2018", "quý 2", "tháng vừa rồi"), 0 chi phí.
  2. Dịp trong năm (calendar_vn.detect): Tết, Trung thu, Black Friday, lịch nghiệp vụ database tự khai báo.
  3. Cổng: phiếu hiểu JEV nói câu có thời gian (hoặc không có JEV mà câu có chữ gợi thời gian) nhưng 1–2 chưa ra kỳ
     → câu lạ (gõ sai, tiếng Anh, từ chuyên ngành):
       a. cụm đã học (app.time_phrases): lần trước mô hình đã dịch cụm này → dùng lại, 0 gọi mô hình;
       b. LLM dịch câu chữ sang dạng có cấu trúc (TimeIR), KHÔNG tự tính ngày;
       c. không có LLM: JEV chọn trong các danh sách đóng (loại kỳ, năm, tháng, dịp) rồi ghép lại.
  4. resolve(): code tính ngày từ TimeIR bằng lịch (âm lịch, dịp, mốc dữ liệu). Thiếu năm của dịp mà dữ liệu có nhiều
     năm → hỏi lại kèm gợi ý; mô hình không chắc → hỏi lại.

Gợi ý hỏi lại viết kỳ ở dạng luật đọc được ("tháng 2/2026", "từ 15/02/2026 đến 21/02/2026") nên bấm vào là chạy ngay.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel

from lvda import ablate
from lvda.rag import calendar_vn as cal

log = logging.getLogger("lvda.rag.timeparse")

Kind = Literal["none", "absolute", "relative", "rolling", "to_date", "event", "range"]
Grain = Literal["day", "week", "month", "quarter", "year"]


class TimeIR(BaseModel):
    kind: Kind = "none"
    phrase: str = ""
    grain: Grain | None = None
    year: int | None = None
    month: int | None = None
    quarter: int | None = None
    day: int | None = None
    offset: int | None = None
    n: int | None = None
    event: str | None = None
    scope: Literal["day", "holiday", "month"] | None = None
    start: str | None = None
    end: str | None = None
    unknown_event: str | None = None  # dịp không có trong danh sách: tên dịp
    lunar_month: int | None = None  # ngày âm của dịp đó (nếu là dịp âm lịch), code tự đổi ra ngày dương
    lunar_day: int | None = None
    confidence: float = 0.0


# chữ gợi thời gian: chỉ dùng khi không có JEV để quyết có gọi mô hình không (có JEV thì JEV quyết). Không có "mua"
# (mua/mùa) và "le" (bán lẻ/lễ): bỏ dấu là trùng chữ thường gặp
HINT = re.compile(r"\b(thang|thag|thng|nam|quy|tuan|ngay|hom|tet|dip|ytd|mtd|qtd|wtd|last|month|year|quarter|week|"
                  r"today|yesterday|ago|since|holiday|season|q[1-4]|h[12]|(?:19|20)\d\d)\b|\d{1,2}/\d")
TIME_VALUES = {"one_period", "each_of_last_n", "window_total", "to_date"}


def needs_model(ascii_: str, reading: dict[str, Any] | None) -> bool:
    """Luật chưa ra kỳ: có nên nhờ mô hình đọc mốc thời gian không."""
    f = ((reading or {}).get("fields") or {}).get("time")
    if f:
        if f["value"] in TIME_VALUES and f["p"] >= 0.6:
            return True
        if f["value"] == "none" and f["p"] >= 0.8:
            return False
    return bool(HINT.search(ascii_))


PARTIAL = re.compile(r"\b(thang|thg|quy|ngay|tuan|nua)\b(?:\s+\w+){1,3}\s+nam\s+(?:19|20)\d\d")


def _partial(ascii_: str, rule_main: dict[str, Any]) -> bool:
    """Luật chỉ bắt được "năm 2025" trong "tháng bảy năm 2025" / "quý hai năm 2025": còn phần kỳ luật không đọc được."""
    # “theo tháng và kênh bán năm 2025”: “theo tháng” là cách chia, không phải một tháng luật chưa đọc được
    return rule_main.get("grain") == "year" and bool(PARTIAL.search(SPLIT_TIME.sub(" ", ascii_)))


def jev_says_time(reading: dict[str, Any] | None, min_p: float = 0.8) -> bool:
    f = ((reading or {}).get("fields") or {}).get("time")
    return bool(f and f["value"] in TIME_VALUES and f["p"] >= min_p)


# ------------------------------------------------------------------ tính ngày từ TimeIR
def _span(grain: str, s: date, e: date, kind: str = "calendar", lbl: str | None = None) -> dict[str, Any]:
    from lvda.rag.m0 import _span as m0span

    sp = m0span(grain, s, e, kind)
    if lbl:
        sp["label"] = lbl
    return sp


def _fmt(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def _explicit(sp: dict[str, Any]) -> str:
    """Kỳ viết theo cách luật M0 đọc được, để gợi ý hỏi lại bấm vào là chạy."""
    s, e = date.fromisoformat(sp["start"]), date.fromisoformat(sp["end"])
    last = e - timedelta(days=1)
    if sp["grain"] == "month" and s.day == 1 and e == _add_months(s, 1):
        return f"tháng {s.month}/{s.year}"
    if sp["grain"] == "year" and s == date(s.year, 1, 1) and e == date(s.year + 1, 1, 1):
        return f"năm {s.year}"
    if s == last:
        return f"ngày {_fmt(s)}"
    return f"từ {_fmt(s)} đến {_fmt(last)}"


def _add_months(d: date, n: int) -> date:
    from lvda.rag.m0 import _add_months as am

    return am(d, n)


def _years(data: dict[str, Any] | None, anchor: date) -> list[int]:
    lo = data["start"].year if data else anchor.year - 3
    return list(range(anchor.year, lo - 1, -1))


def resolve(ir: TimeIR, anchor: date, database_id: int | None, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """→ {main: span | None, ask: {options: [span…]} | None, why}. Không đoán khi thiếu thông tin quan trọng."""
    from lvda.rag.m0 import _period

    k = ir.kind
    try:
        if k == "none":
            return {"main": None}
        if k == "relative" and ir.grain:
            off = ir.offset if ir.offset is not None else -1
            return {"main": _span(ir.grain, *_period(ir.grain, anchor, off)) | {"rel": {"kind": "offset", "grain": ir.grain, "offset": off}}}
        if k == "rolling" and ir.grain and ir.n:
            n = max(1, min(ir.n, 3650))
            e = anchor + timedelta(days=1)
            s = e - timedelta(days=n if ir.grain == "day" else n * 7) if ir.grain in ("day", "week") else _add_months(
                e, -n * (3 if ir.grain == "quarter" else 12 if ir.grain == "year" else 1))
            return {"main": _span(ir.grain, s, e, "rolling") | {"rel": {"kind": "rolling", "grain": ir.grain, "n": n}}}
        if k == "to_date" and ir.grain:
            s, _ = _period(ir.grain, anchor, 0)
            return {"main": _span(ir.grain, s, anchor + timedelta(days=1), "todate") | {"todate": ir.grain,
                                                                                       "rel": {"kind": "todate", "grain": ir.grain}}}
        if k == "range" and ir.start and ir.end:
            s, e = date.fromisoformat(ir.start), date.fromisoformat(ir.end) + timedelta(days=1)
            return {"main": _span("range", s, e)} if e > s else {"main": None, "why": "khoảng ngày ngược"}
        if k == "absolute":
            return _absolute(ir, anchor)
        if k == "event" and (ir.event or ir.unknown_event):
            return _event(ir, anchor, database_id, data)
    except (ValueError, TypeError, OverflowError):
        return {"main": None, "why": "ngày không hợp lệ"}
    return {"main": None, "why": "thiếu thông tin"}


def _absolute(ir: TimeIR, anchor: date) -> dict[str, Any]:
    from lvda.rag.m0 import _period

    y = ir.year
    if ir.month and ir.day:
        d = date(y or anchor.year, ir.month, ir.day)
        if y is None and d > anchor:
            d = date(anchor.year - 1, ir.month, ir.day)
        sp = _span("day", d, d + timedelta(days=1))
    elif ir.month:
        if not 1 <= ir.month <= 12:
            return {"main": None, "why": "tháng không hợp lệ"}
        yy = y or (anchor.year if ir.month <= anchor.month else anchor.year - 1)
        sp = _span("month", *_period("month", date(yy, ir.month, 1), 0))
    elif ir.quarter:
        if not 1 <= ir.quarter <= 4:
            return {"main": None, "why": "quý không hợp lệ"}
        m = (ir.quarter - 1) * 3 + 1
        yy = y or (anchor.year if m <= anchor.month else anchor.year - 1)
        sp = _span("quarter", *_period("quarter", date(yy, m, 1), 0))
    elif y:
        sp = _span("year", date(y, 1, 1), date(y + 1, 1, 1))
    else:
        return {"main": None, "why": "thiếu kỳ"}
    if y is None:
        sp["inferred_year"] = True
    return {"main": sp}


def _adhoc(ir: TimeIR) -> dict[str, Any] | None:
    """Dịp chưa có trong lịch mà mô hình biết ngày âm/dương cố định của nó ("Tết Hàn thực" là 3/3 âm): dựng luật tạm, ngày
    cụ thể vẫn do code tính."""
    name = (ir.unknown_event or "").strip()
    if not name:
        return None
    if ir.lunar_month and ir.lunar_day and 1 <= ir.lunar_month <= 12 and 1 <= ir.lunar_day <= 30:
        return {"name": name, "rule": {"type": "lunar", "month": ir.lunar_month, "day": ir.lunar_day, "days": 1}, "default": "day"}
    if ir.month and ir.day and 1 <= ir.month <= 12 and 1 <= ir.day <= 31:
        return {"name": name, "rule": {"type": "solar", "month": ir.month, "day": ir.day, "days": 1}, "default": "day"}
    return None


def _event(ir: TimeIR, anchor: date, database_id: int | None, data: dict[str, Any] | None) -> dict[str, Any]:
    evs = cal.events(database_id)
    ev = evs.get(ir.event or "") or _adhoc(ir)
    if not ev:
        name = ir.unknown_event or ir.event or ir.phrase
        return {"main": None, "unknown_event": name, "why": f"chưa có lịch của {name}"}

    def at(y: int) -> dict[str, Any] | None:
        r = cal.occurrence(ev, y, ir.scope)
        if not r:
            return None
        s, e = r
        grain = "month" if (ir.scope == "month" and ev["rule"]["type"] not in ("ranges", "months", "fiscal_year")) else "range"
        return _span(grain, s, e, lbl=cal.label(ev, s, e, ir.scope, y)) | {"event": ir.event or ev["name"]}

    if ir.year:
        sp = at(ir.year)
        return {"main": sp} if sp else {"main": None, "why": f"không có {ev['name']} năm {ir.year} trong lịch"}
    lo = data["start"] if data else None
    opts = []
    for y in _years(data, anchor):
        sp = at(y)
        if not sp or date.fromisoformat(sp["start"]) > anchor:
            continue
        if lo and date.fromisoformat(sp["end"]) <= lo:
            continue
        opts.append(sp)
    if opts and ir.offset == 0:
        return {"main": opts[0] | {"latest": True}}  # "tết này", "tết vừa rồi": lần gần nhất đã diễn ra
    if len(opts) == 1:
        return {"main": opts[0] | {"inferred_year": True}}
    if not opts:
        return {"main": None, "why": f"dữ liệu không có {ev['name']} nào"}
    return {"main": None, "ask": {"options": opts[:3], "name": ev["name"]}}


# ------------------------------------------------------------------ đọc dịp bằng luật (không gọi mô hình)
def event_ir(ascii_: str, rule_main: dict[str, Any] | None, database_id: int | None) -> TimeIR | None:
    """Câu nhắc tới một dịp: "tháng Tết", "Tết 2025", "Black Friday năm ngoái". Năm lấy từ luật M0 nếu luật chỉ bắt được
    cả năm ("Tết năm 2025" → luật đọc "năm 2025"); luật đã bắt kỳ hẹp hơn (tháng 2/2026) thì giữ kỳ của luật."""
    hit = cal.detect(ascii_, cal.events(database_id))
    if not hit:
        return None
    key, s, e = hit
    text = re.sub(r"[/\-.]", " ", ascii_)
    # luật đã bắt kỳ hẹp hơn → giữ kỳ của luật; trừ khi chính tên dịp chứa chữ luật đọc thành tháng ("rằm tháng 7 năm
    # 2025": luật đọc "tháng 7 năm 2025")
    if rule_main and rule_main.get("grain") != "year" and \
            not (rule_main.get("grain") == "month" and re.search(r"thang|\d", text[s:e])):
        return None
    sure = 1.0
    if text[s:e] in GENERIC and not AFTER_OK.match(text[e:]):
        # "tết đoan ngọ", "lễ hội X": chữ chung ("tết", "lễ") đi với tên khác chưa có trong lịch → không tự cho là Tết
        # Nguyên đán; để mô hình đọc, cụm hiển thị gồm cả tên phía sau
        for _ in range(3):  # tên dịp: tối đa 3 chữ sau "tết", dừng ở chữ thuộc phần còn lại của câu
            m = re.match(r"\s+[a-z0-9]+", text[e:])
            if not m or AFTER_OK.match(text[e:]):
                break
            e += m.end()
        sure = 0.5
    year = None
    latest = None
    if rule_main:
        m = re.search(r"\bnam\s+((?:19|20)\d\d)\b", text)
        year = int(m.group(1)) if rule_main.get("grain") == "month" and m else date.fromisoformat(rule_main["start"]).year
    else:
        m = re.match(r"\s*(?:nam\s*)?((?:19|20)\d\d)\b", text[e:])
        if m:
            year = int(m.group(1))
        elif (latest := re.match(r"\s*(nay|vua roi|vua qua|gan nhat|gan day|roi|truoc)\b", text[e:])):
            e += latest.end()  # "tết này", "tết vừa rồi": lần gần nhất đã diễn ra
    scope = cal.scope_before(ascii_, s)
    if scope:  # cụm hiển thị gồm cả chữ chỉ phạm vi: "tháng tết"
        m = re.search(r"(thang|ky nghi|nghi|dip|mua|dot|ca dip|trong dip|ngay|mung|hom)\s*$", ascii_[:s])
        s = m.start() if m else s
    return TimeIR(kind="event", event=key, year=year, scope=scope, phrase=ascii_[s:e], confidence=sure,
                  offset=0 if latest else None)


GENERIC = {"tet", "le", "ram", "ngay le", "dip le"}
# chữ đứng sau "tết"/"lễ" mà không phải tên dịp: năm, kỳ tương đối, phần còn lại của câu hỏi số liệu
AFTER_OK = re.compile(r"^\s*($|[?,!;:()]|(?:19|20)\d\d|(?:nam|nay|vua|roi|truoc|ngoai|qua|toi|sap|co|thi|la|ban|mua|doanh|so|"
                      r"bao|don|khach|va|vs|cua|o|tai|nhu|duoc|dc|tang|giam|hang|trong|den|tu|nhe|nha|a|ha|vay)\b)")


# ------------------------------------------------------------------ cụm đã học
_learned: dict[str, Any] = {"at": 0.0, "rows": []}


def _phrases() -> list[dict[str, Any]]:
    if ablate.on("learning"):
        return []
    if time.monotonic() - _learned["at"] < 30:
        return _learned["rows"]
    try:
        from lvda import db

        rows = db.fetch_all("SELECT phrase, ir, database_id FROM app.time_phrases ORDER BY length(phrase) DESC LIMIT 5000")
    except Exception:  # noqa: BLE001 - chưa có bảng
        rows = []
    _learned.update(at=time.monotonic(), rows=rows)
    return rows


def _year_in_phrase(ir: dict[str, Any] | TimeIR, phrase: str) -> bool:
    """Kỳ tuyệt đối chỉ được học khi năm của nó nằm ngay trong cụm chữ. “trong năm” mà mô hình đọc thành năm 2026 (tính từ
    hôm nay) là kỳ suy ra từ mốc lúc đó: học lại thành “năm 2026” cố định thì sang kho khác (dữ liệu dừng 2018) vẫn ra 2026."""
    d = ir.model_dump() if isinstance(ir, TimeIR) else ir
    y = d.get("year")
    return d.get("kind") != "absolute" or y is None or str(y) in phrase or f"{y % 100:02d}" in re.findall(r"\d+", phrase)


def learned(ascii_: str, database_id: int | None) -> TimeIR | None:
    for r in _phrases():
        if r["database_id"] not in (None, database_id) or not _year_in_phrase(r["ir"], r["phrase"]):
            continue
        if re.search(rf"(?<![\w]){re.escape(r['phrase'])}(?![\w])", ascii_):
            return TimeIR(**{**r["ir"], "confidence": 1.0})
    return None


def learn(ir: TimeIR, ascii_: str, database_id: int | None, request_id: str | None, source: str) -> None:
    """Lưu cụm chữ → TimeIR khi mô hình chắc và cụm có thật trong câu. Cụm nói về dịp riêng của database thì chỉ dùng cho
    database đó; còn lại dùng chung (cách nói thời gian không phụ thuộc dữ liệu)."""
    if ablate.on("learning"):
        return
    phrase = cal.ascii_of(ir.phrase)
    if ir.kind == "none" or ir.confidence < 0.8 or len(phrase) < 3 or not re.search(rf"(?<![\w]){re.escape(phrase)}(?![\w])",
                                                                                      cal.ascii_of(ascii_)):
        return
    if phrase in {"nam", "thang", "quy", "tuan", "ngay"} or not _year_in_phrase(ir, phrase):
        return
    custom = bool(ir.event and cal.events(database_id).get(ir.event, {}).get("custom"))
    try:
        from lvda import db

        db.execute("""INSERT INTO app.time_phrases (phrase, ir, database_id, source, request_id) VALUES (%s, %s, %s, %s, %s)
                      ON CONFLICT DO NOTHING""",
                   (phrase, db.jsonb(ir.model_dump(exclude={"confidence", "phrase"})), database_id if custom else None, source,
                    request_id))
        _learned["at"] = 0.0
    except Exception:  # noqa: BLE001 - học thêm chỉ là tối ưu
        log.exception("time_phrases")


def forget(request_id: str) -> int:
    """Người dùng chê câu trả lời: bỏ các cụm đã học từ lượt đó."""
    from lvda import db

    try:
        r = db.execute("WITH d AS (DELETE FROM app.time_phrases WHERE request_id = %s RETURNING 1) SELECT count(*) AS n FROM d",
                       (request_id,))
    except Exception:  # noqa: BLE001
        return 0
    _learned["at"] = 0.0
    return int((r or {}).get("n") or 0)


# ------------------------------------------------------------------ mô hình
PROMPT = """Đọc câu hỏi số liệu và trích phần nói về THỜI GIAN thành JSON. Không tự tính ngày của dịp lễ: chỉ ghi khóa dịp
và năm (nếu câu có ghi), code sẽ tự tính theo lịch.
kind:
- none: câu không nói tới thời gian.
- absolute: kỳ lịch có số cụ thể (tháng 3, quý 2 năm 2024, năm 2023, ngày 5/3/2025). Câu không ghi năm thì year = null.
- relative: kỳ tính từ hôm nay, grain + offset (0 = kỳ này, -1 = kỳ trước: "tháng trước", "năm ngoái", "tuần rồi",
  "hôm qua" là day -1, "this quarter" là quarter 0).
- rolling: N ngày/tuần/tháng gần nhất gộp thành một khoảng (n + grain).
- to_date: từ đầu tuần/tháng/quý/năm tới nay (MTD, QTD, YTD, lũy kế từ đầu năm), grain.
- event: một dịp trong <events> (event = khóa). scope: month nếu nói "tháng <dịp>", holiday nếu nói "dịp/kỳ nghỉ/mùa <dịp>",
  day nếu nói "ngày/mùng <dịp>", null nếu không rõ. year nếu câu có ghi. Chữ "tết" đi với tên khác ("tết Đoan Ngọ",
  "tết Hàn thực") là dịp đó, KHÔNG phải Tết Nguyên đán. Dịp không có trong <events>: event = null, unknown_event = tên dịp,
  và nếu dịp đó có ngày âm lịch cố định thì ghi lunar_month, lunar_day (ngày dương cố định thì ghi month, day).
- range: khoảng ngày cụ thể: start, end dạng YYYY-MM-DD (end là ngày cuối, tính cả).
phrase: đoạn chữ NGUYÊN VĂN trong câu nói về thời gian (giữ nguyên lỗi gõ nếu có).
confidence: 0–1, độ chắc của cách hiểu. Câu có chữ thời gian nhưng không hiểu được thì kind = none, confidence thấp.
Hôm nay (ngày dữ liệu mới nhất) là {anchor}.
<events>
{events}
</events>
Câu hỏi: {question}"""


def llm_parse(question: str, anchor: date, database_id: int | None) -> tuple[TimeIR | None, dict[str, Any]]:
    from lvda.rag.gateway import GatewayUnavailable, get_gateway, wrap_data

    gw = get_gateway()
    if not gw.available("fast") or ablate.on("time_llm"):
        return None, {}
    evs = "\n".join(f"{k}: {v['name']}" for k, v in cal.events(database_id).items())
    try:
        r = gw.chat_json("fast", "parse_time", PROMPT.format(anchor=anchor.isoformat(), events=evs, question=wrap_data(question)),
                         TimeIR, max_tokens=250)
    except GatewayUnavailable:
        return None, {}
    return r.data, {"provider": r.provider, "model": r.model, "tokens": r.tokens_in + r.tokens_out, "cost_usd": r.cost_usd,
                    "ms": r.ms}


JEV_KIND = {"relative": "kỳ tính từ hôm nay: tháng trước, năm ngoái, tuần này, hôm qua",
            "absolute": "tháng/quý/năm/ngày có số cụ thể: tháng 3, quý 2 năm 2024, năm 2023",
            "rolling": "N ngày/tuần/tháng gần nhất gộp lại: 30 ngày qua, 3 tháng gần đây",
            "to_date": "từ đầu tháng/quý/năm tới nay (MTD, YTD)",
            "event": "một dịp lễ, Tết, ngày sale, mùa trong năm",
            "none": "không nói tới thời gian hoặc không rõ"}
JEV_GRAIN = {"day": "ngày", "week": "tuần", "month": "tháng", "quarter": "quý", "year": "năm"}
JEV_OFFSET = {"0": "kỳ hiện tại (tháng này, năm nay)", "-1": "kỳ liền trước (tháng trước, năm ngoái, hôm qua)",
              "-2": "hai kỳ trước (tháng trước nữa, năm kia)"}
JEV_N = {str(n): f"{n}" for n in (2, 3, 6, 7, 12, 14, 30, 60, 90, 180, 365)}
JEV_SCOPE = {"month": "cả tháng có dịp đó", "holiday": "cả dịp, kỳ nghỉ", "day": "đúng ngày đó", "__none__": "không rõ"}


def jev_parse(question: str, anchor: date, database_id: int | None, data: dict[str, Any] | None) -> tuple[TimeIR | None, dict[str, Any]]:
    """Không có LLM: JEV không trích chữ tự do nhưng chọn được trong danh sách đóng → hỏi song song loại kỳ, đơn vị, năm,
    tháng, dịp… trong MỘT lần gọi rồi ghép lại."""
    from lvda.rag import decision
    from lvda.rag.understand import NONE, _q

    if not decision.jev_available():
        return None, {}
    years = {str(y): f"năm {y}" for y in _years(data, anchor)}
    evs = cal.events(database_id)
    qs = {"kind": _q("choice", "Câu hỏi nói về thời gian theo cách nào?", JEV_KIND),
          "grain": _q("choice", "Kỳ thời gian tính theo đơn vị nào?", JEV_GRAIN),
          "offset": _q("choice", "Nếu là kỳ tính từ hôm nay thì là kỳ nào?", JEV_OFFSET),
          "n": _q("choice", "Nếu là N kỳ gần nhất thì N bằng mấy?", JEV_N),
          "year": _q("choice", "Câu hỏi ghi rõ năm nào? Không ghi năm thì chọn không có.", years | {NONE: "câu không ghi năm"}),
          "month": _q("choice", "Câu hỏi ghi rõ tháng mấy? Không ghi thì chọn không có.",
                      {str(m): f"tháng {m}" for m in range(1, 13)} | {NONE: "không ghi tháng"}),
          "event": _q("choice", "Câu hỏi nói tới dịp nào trong năm? Không có thì chọn không có.",
                      {k: v["name"] for k, v in list(evs.items())[:250]} | {NONE: "không nói tới dịp nào"}),
          "scope": _q("choice", "Nếu nói tới một dịp thì tính khoảng nào?", JEV_SCOPE)}
    r = decision.jev_ask(question, qs)
    if not r:
        return None, {}
    a = r["answers"]

    def v(name: str, p: float = 0.6) -> str | None:
        x = a.get(name)
        return x["value"] if x and x["p"] >= p and x["value"] != NONE else None

    kind = v("kind")
    used = [a[n]["p"] for n in ("kind",) if n in a]
    ir = TimeIR(kind=kind or "none")  # type: ignore[arg-type]
    if kind in ("relative", "rolling", "to_date"):
        ir.grain = v("grain")  # type: ignore[assignment]
        used.append((a.get("grain") or {}).get("p", 0))
        if kind == "relative":
            ir.offset = int(v("offset") or -1)
        if kind == "rolling":
            ir.n = int(v("n") or 0) or None
    elif kind == "absolute":
        ir.year = int(v("year")) if v("year") else None
        ir.month = int(v("month")) if v("month") else None
        if not ir.month:
            ir.grain = v("grain")  # type: ignore[assignment]
    elif kind == "event":
        ir.event = v("event")
        ir.year = int(v("year")) if v("year") else None
        ir.scope = v("scope")  # type: ignore[assignment]
        used.append((a.get("event") or {}).get("p", 0))
    ir.confidence = min(used) if used else 0.0
    return ir, {"provider": "jev", "tokens": r["tokens"], "cost_usd": r["cost_usd"], "ms": r["ms"]}


# ------------------------------------------------------------------ điểm vào cho M0
SPLIT_TIME = re.compile(r"\b(?:qua|theo|tung|moi|cac|hang|qua tung|theo tung|qua cac|theo cac)\s+(?:tung\s+|cac\s+)?"
                        r"(?:ngay|tuan|thang|quy|nam|ky)\b")
TIME_WORD = re.compile(r"\b(ngay|tuan|thang|quy|nam|hom|tet|dip|mua|gan day|dao nay|vua roi|truoc|nay|qua|ky)\b|\d{4}")


def understand_time(database_id: int | None, question: str, ascii_: str, rule_main: dict[str, Any] | None, anchor: date,
                    reading: dict[str, Any] | None, request_id: str | None = None, *, data: dict[str, Any] | None = None,
                    models: bool = True, memory: bool = True, prefer: str | None = None) -> dict[str, Any] | None:
    """Trả None khi luật M0 đã đủ; không thì {main?, ask?, source, phrase, usage, why}.
    models=False: không gọi LLM/JEV; memory=False: không đọc/ghi cụm đã học (bộ đo dùng hai cờ này)."""
    if data is None and database_id is not None:
        from lvda.profile import data_range

        data = data_range(database_id)
    ir = None
    if prefer:
        # câu sửa ý ("tôi hỏi tết đoan ngọ mà"): chữ người dùng vừa nhấn mạnh thắng cách hiểu cũ trong câu đã ghép
        from lvda.rag.m0 import normalize as _n

        pa = _n(prefer)[1]
        ir = event_ir(pa, None, database_id)
        if ir is not None:
            question, ascii_ = prefer, pa
    if ir is None:
        ir = event_ir(ascii_, rule_main, database_id)
    if ir is not None:
        from lvda.rag.m0 import normalize

        norm, a2 = normalize(question)
        i = a2.find(ir.phrase)
        if i >= 0:
            ir.phrase = norm[i:i + len(ir.phrase)]  # cụm có dấu để hiện cho người đọc
    source = "calendar"
    usage: dict[str, Any] = {}
    if ir is not None and ir.confidence < 1.0:
        # dịp đọc theo chữ chung ("tết đoan ngọ"): hỏi mô hình; không có mô hình thì hỏi lại người dùng, không đoán Tết
        unsure_phrase = ir.phrase
        got, usage = (llm_parse(question, anchor, database_id) if models else (None, {}))
        if got is not None and got.kind != "none" and got.confidence >= 0.6:
            ir, source = got, "llm"
        else:
            return {"main": None, "source": "calendar", "usage": usage, "phrase": unsure_phrase, "unsure": True,
                    "why": "chữ chung đi với tên dịp chưa có trong lịch"}
    if ir is None:
        if (rule_main and not _partial(ascii_, rule_main)) or (not rule_main and not needs_model(ascii_, reading)):
            return None
        if not rule_main and SPLIT_TIME.search(ascii_) and not TIME_WORD.search(SPLIT_TIME.sub(" ", ascii_)):
            # “qua từng quý”, “theo tháng”, “mỗi năm” mà không nêu kỳ nào: đó là cách CHIA theo thời gian trên toàn bộ dữ liệu,
            # không phải một mốc chưa rõ; không hỏi lại, không gọi mô hình
            return None
        ir, source = (learned(ascii_, database_id) if memory else None), "learned"
        if ir is None and models:
            ir, usage = llm_parse(question, anchor, database_id)
            source = "llm"
            if ir is None:
                ir, usage = jev_parse(question, anchor, database_id, data)
                source = "jev"
        if ir is None:
            return {"main": None, "source": "none", "why": "không có mô hình để đọc mốc thời gian",
                    "unsure": jev_says_time(reading)}
    if ir.kind == "none" or ir.confidence < 0.6:
        # mô hình chắc là câu không có thời gian (JEV báo nhầm) thì chạy tiếp như câu không có kỳ; còn lại hỏi lại
        sure_none = ir.kind == "none" and ir.confidence >= 0.7 and not ir.phrase
        return {"main": None, "source": source, "usage": usage, "phrase": ir.phrase,
                "unsure": not sure_none and (bool(ir.phrase) or jev_says_time(reading)), "why": "mô hình không chắc"}
    out = resolve(ir, anchor, database_id, data)
    if out.get("unknown_event"):
        return {**out, "source": source, "usage": usage, "phrase": ir.phrase or out["unknown_event"], "unsure": True}
    if out.get("main") and source in ("llm", "jev") and memory:
        learn(ir, ascii_, database_id, request_id, source)
    return {**out, "source": source, "usage": usage, "phrase": ir.phrase, "ir": ir.model_dump(exclude_none=True)}


def ask_back(question: str, info: dict[str, Any]) -> dict[str, Any]:
    """Câu hỏi lại + gợi ý bấm được: thay CẢ cụm thời gian bằng kỳ viết rõ (luật đọc được). Cụm đứng đầu câu thì đưa kỳ
    xuống cuối cho câu đọc tự nhiên."""
    from lvda.rag.m0 import normalize

    q = question.strip().rstrip(" ?.")
    phrase = (info.get("phrase") or "").strip()
    ask = info.get("ask")
    if ask:
        def sub(sp: dict[str, Any]) -> str:
            exp_ = f"{_explicit(sp)} ({ask['name']} {date.fromisoformat(sp['start']).year})"
            norm, a = normalize(q)
            pa = cal.ascii_of(phrase)
            i = a.find(pa) if pa else -1
            if i < 0:
                return f"{q} {exp_}"
            j = i
            if cal.scope_before(a, i):
                m = re.search(r"(thang|ky nghi|nghi|dip|mua|dot|ngay|mung|hom)\s*$", a[:i])
                j = m.start() if m else i
            head, tail = norm[:j].rstrip(), norm[i + len(pa):].strip()
            if not head:
                return f"{tail} {exp_}".strip()
            return f"{head} {exp_} {tail}".strip()

        opts = ask["options"]
        years = ", ".join(str(date.fromisoformat(sp["start"]).year) for sp in opts)
        return {"text": f"Dữ liệu có {ask['name']} của nhiều năm ({years}). Bạn muốn xem năm nào?",
                "suggestions": [sub(sp) for sp in opts]}
    if info.get("unknown_event"):
        return {"text": f"Mình chưa có ngày của “{info['unknown_event']}” trong lịch. Bạn ghi rõ khoảng ngày giúp mình (ví dụ "
                        "từ 01/06/2025 đến 03/06/2025), hoặc nhờ engineer thêm dịp này vào Lịch nghiệp vụ trong Cài đặt.",
                "suggestions": []}
    what = f"“{phrase}”" if phrase else "mốc thời gian"
    return {"text": f"Mình chưa hiểu {what} trong câu này là kỳ nào. Bạn ghi rõ kỳ giúp mình, ví dụ tháng, quý hoặc khoảng ngày.",
            "suggestions": []}
