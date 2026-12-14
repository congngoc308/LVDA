"""Phép tính trên bảng kết quả vừa trả (0 LLM, 0 SQL): lọc theo ngưỡng, nhóm cao/thấp nhất, kỳ tăng/giảm mạnh nhất,
tra một nhóm, tỷ trọng một nhóm.

Câu hỏi tiếp kiểu “bang nào trên 10%”, “tháng nào tăng mạnh nhất”, “SP thì sao” hỏi về chính bảng vừa có. Tính bằng code
trên các dòng đã có thì nhanh, không lệch với bảng người dùng đang nhìn, và mọi con số đều truy được về một ô của bảng.
Kết quả kế thừa phán quyết của lượt trước (tính từ số Xanh vẫn là Xanh), kèm ghi chú “tính từ kết quả vừa có”.

Chỉ áp dụng khi bảng trước có đúng 2 cột (chiều, số đo) và câu hỏi không đổi chỉ số hay kỳ; còn lại đi pipeline thường.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from lvda.rag.turn import _ascii

NUM = r"(\d+(?:[.,]\d+)?)"
ABOVE = r"(?:tren|hon|lon hon|cao hon|nhieu hon|vuot|qua|>=?|it nhat|toi thieu|tu)"
BELOW = r"(?:duoi|nho hon|thap hon|it hon|khong qua|<=?|toi da)"
THRESH = re.compile(rf"\b(?P<dir>{ABOVE}|{BELOW})\s*(?:muc\s*)?{NUM}\s*(?P<pct>%|phan tram)?")
WHICH = re.compile(r"\b(nao|nhung|cac|co bao nhieu|bao nhieu (?:bang|nhom|thang|danh muc|loai))\b")
CHANGE_EXT = re.compile(r"\b(tang|giam)\b(?:\s+\w+){0,2}\s+(?:manh|nhieu|cao|lon|sau)?\s*nhat\b")
EXTREME = re.compile(r"\b(cao|thap|lon|nho|nhieu|it|tot|kem|nhanh|cham)\s*nhat\b")
SHARE = re.compile(r"\b(chiem|ty trong|ti trong)\b")
LOOKUP_ASK = re.compile(r"\b(thi sao|the nao|bao nhieu|co \w+(?: \w+)? (?:khong|ko)|ra sao|so voi|cao hon|thap hon|nhieu hon|it hon|"
                        r"o muc nao|dung thu may|xep thu|hang may|chiem)\b|\?$")
LOW_WORDS = re.compile(r"\b(thap|nho|it|kem|cham)\s*nhat\b")


def _prev_table(prev: dict[str, Any] | None) -> dict[str, Any] | None:
    if not prev or prev.get("status") != "answered":
        return None
    # lượt trước cũng là phép tính trên bảng (đã lọc còn vài dòng): tra tiếp trên bảng gốc, không phải bảng đã lọc
    res = (prev.get("interpretation") or {}).get("base_table") or prev.get("result") or {}
    rows, cols = res.get("rows") or [], res.get("columns") or []
    if len(cols) != 2 or len(rows) < 2:
        return None
    if not all(isinstance(r[1], (int, float)) or r[1] is None for r in rows):
        return None
    meta = {c.get("key"): c for c in ((prev.get("answer") or {}).get("columns") or [])}
    m = meta.get(cols[1]) or {}
    d = meta.get(cols[0]) or {}
    return {"rows": rows, "cols": cols, "fmt": m.get("format") or "number", "unit": m.get("unit") or "",
            "measure": m.get("label") or cols[1], "dim": (d.get("label") or cols[0]).lower(),
            "is_time": bool(re.search(r"month|date|thang|ngay|year|nam|quarter|quy|week|tuan|period", cols[0], re.I))}


def _changes_scope(database_id: int, question: str, prev: dict[str, Any]) -> bool:
    """Câu hỏi nêu chỉ số khác hoặc kỳ khác lượt trước: không còn là câu hỏi về bảng vừa có."""
    from lvda.rag import m0

    a = m0.analyze(database_id, question, None)
    pm = prev.get("metric_id")
    if any(h["type"] == "metric" and h["id"] != pm for h in a["lexicon_hits"]):
        return True
    tm = (a.get("time_ctx") or {}).get("main")
    it = prev.get("interpretation") or {}
    pt = it.get("base_time") or it.get("time") or {}
    return bool(tm and not tm.get("inferred_year") and tm.get("label") != pt.get("label"))


def _fv(t: dict[str, Any]):
    from lvda.agent.answer import format_value

    return lambda v: format_value(v, t["fmt"], t["unit"])


def _value_in_question(t: dict[str, Any], a: str) -> list[list[Any]]:
    """Các dòng mà nhãn (mã bang, loại thanh toán…) được nêu trong câu hỏi, so cả từ đứng riêng."""
    out = []
    for r in t["rows"]:
        lab = _ascii(str(r[0]).lower())
        if len(lab) >= 2 and re.search(rf"(?<![a-z0-9]){re.escape(lab)}(?![a-z0-9])", a):
            out.append(r)
    return out


def _span_of(label_value: Any) -> dict[str, Any] | None:
    """Một dòng của bảng theo tháng → kỳ tháng đó (để câu “vì sao tháng đó tăng” phân tích đúng tháng)."""
    from lvda.rag import m0

    s = str(label_value)[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return None
    d = date.fromisoformat(s)
    e = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return m0._span("month", date(d.year, d.month, 1), e)


RECON_ASK = re.compile(r"\b(khop|dung khong|lech|chenh|dashboard|bao cao|excel|file|ben kia|he thong|ghi|bao la|thay la|ra la)\b")
VI_NUM = re.compile(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d+(?:,\d+)?")


def _user_number(question: str) -> float | None:
    """Số người dùng đưa ra để đối chiếu: “5.000.000 BRL”, “5 triệu” (m0 đã đổi “5 triệu” thành 5000000)."""
    from lvda.rag import m0

    norm, _ = m0.normalize(question)
    best = None
    for tok in VI_NUM.findall(norm):
        v = float(tok.replace(".", "").replace(",", "."))
        if v >= 100 and (best is None or v > best):  # bỏ số năm/tháng nhỏ; số đối chiếu thường là số lớn nhất trong câu
            best = v
    return best


def detect_reconcile(question: str, prev: dict[str, Any] | None) -> dict[str, Any] | None:
    """“dashboard ghi 5.000.000 BRL, khớp không”: so một con số người dùng đưa với số duy nhất của lượt trước."""
    if not prev or prev.get("status") != "answered" or not prev.get("metric_id"):
        return None
    res = prev.get("result") or {}
    rows = res.get("rows") or []
    if len(rows) != 1 or len(rows[0]) != 1 or not isinstance(rows[0][0], (int, float)):
        return None
    a = _ascii(question.lower())
    x = _user_number(question)
    ask = _ask(question)
    if x is None or not (ask == "reconcile" if ask else RECON_ASK.search(a)) or re.fullmatch(r"(19|20)\d\d", str(int(x))):
        return None
    return {"op": "reconcile", "x": x, "ours": float(rows[0][0])}


def reconcile(database_id: int, op: dict[str, Any], prev: dict[str, Any]) -> dict[str, Any]:
    """Chênh bao nhiêu, rồi chạy các chỉ số chuẩn cùng đơn vị trên cùng kỳ: số người dùng gần chỉ số nào nhất thì nhiều khả
    năng dashboard đang dùng định nghĩa đó (gồm phí ship hay không, lọc trạng thái đơn khác)."""
    from lvda.agent.answer import format_value
    from lvda.metrics import get_metric, list_metrics, run_certified

    m = get_metric(database_id, prev["metric_id"]) or {}
    fmt, unit = m.get("format", "number"), m.get("unit") or ""

    def fv(v):
        return format_value(v, fmt, unit)

    x, ours = op["x"], op["ours"]
    tm = (prev.get("interpretation") or {}).get("time") or {}
    diff = x - ours
    pct = diff / abs(ours) * 100 if ours else None
    same = pct is not None and abs(pct) < 0.5
    period = f" {tm['label']}" if tm.get("label") else ""
    name = (m.get("name_vi") or "số vừa tính").lower()
    pct_s = f" ({'+' if diff >= 0 else '−'}{abs(pct):.1f}%)".replace(".", ",") if pct is not None else ""
    if same:
        text = f"Khớp: số bạn đưa ({fv(x)}) gần bằng {name}{period} ({fv(ours)})."
    else:
        text = f"Không khớp: số bạn đưa ({fv(x)}) {'cao' if diff > 0 else 'thấp'} hơn {name}{period} ({fv(ours)}) {fv(abs(diff))}{pct_s}."
    pts = []
    # biểu đồ đối chiếu: số đã tính, số người dùng đưa (đánh dấu), và các chỉ số cùng đơn vị gần nhất
    bars: list[tuple[str, float, bool]] = [(f"{m.get('name_vi') or 'Số vừa tính'} (đã kiểm)", ours, False), ("Số bạn đưa", x, True)]
    near: list[tuple[float, dict[str, Any], float]] = []
    if not same:
        from lvda.rag.replies import _additive

        for o in list_metrics(database_id):
            if o["id"] == m.get("id") or o["status"] != "certified" or o.get("format") != fmt or (o.get("unit") or "") != unit:
                continue
            if _additive(o) != _additive(m):  # tổng không so với trung bình (doanh thu không so với giá trị đơn trung bình)
                continue
            try:
                r = run_certified(database_id, o["id"], tm.get("start"), tm.get("end"))
            except Exception:  # noqa: BLE001 - chỉ số không chạy được theo kỳ này thì bỏ qua
                continue
            v = (r.get("rows") or [[None]])[0][-1]
            if isinstance(v, (int, float)):
                near.append((abs(float(v) - x), o, float(v)))
        near.sort(key=lambda z: z[0])
        bars += [(o["name_vi"], v, False) for _, o, v in near[:2]]
        for gap, o, v in near[:3]:
            pts.append(f"{o['name_vi']}{period}: {fv(v)} (lệch {fv(gap)} so với số bạn đưa)")
        # chỉ nói “gần định nghĩa khác” khi thật gần (lệch dưới 5% số người dùng đưa); xa hết thì lệch nằm ở chỗ khác
        close = [z for z in near if z[0] < abs(diff) and z[0] <= 0.05 * abs(x)]
        if close:
            o = close[0][1]
            desc = (o.get("description") or "").strip().rstrip(".")
            pts.insert(0, f"Số bạn đưa gần {o['name_vi'].lower()}: có thể dashboard đang dùng định nghĩa này"
                          + (f" ({desc[:1].lower() + desc[1:]})" if desc else ""))
        else:
            pts.insert(0, "Không chỉ số chuẩn nào gần số bạn đưa, nên chênh lệch không đến từ việc dùng định nghĩa khác. "
                          "Nên kiểm lại kỳ, bộ lọc và đơn vị trên dashboard")
        near = close
    return {"text": text, "points": pts, "based_on": prev.get("question"), "result": None, "focus_time": None,
            "near_ids": [o["id"] for _, o, _ in near[:1]],
            "chart": {"bars": bars, "title": f"{m.get('name_vi') or 'Số vừa tính'}{period}", "format": fmt, "unit": unit}}


RANK_DIFF = re.compile(r"\b(chenh|lech|khac|thay doi|doi|nhay) (?:nhau )?(?:ve )?(?:thu hang|hang|vi tri|xep hang)|"
                       r"\b(thu hang|xep hang|vi tri) (?:khac|chenh|lech|thay doi)|\bhai cach xep\b|\bhai bang xep hang\b")


def _earlier_table(database_id: int, prev: dict[str, Any]) -> dict[str, Any] | None:
    """Bảng xếp hạng của lượt trước nữa trong cùng cuộc hội thoại: cùng chiều chia, khác chỉ số (“theo doanh thu” rồi “theo số
    đơn”)."""
    from lvda import db

    it = prev.get("interpretation") or {}
    tid = it.get("thread_id")
    if not tid:
        return None
    rows = db.fetch_all("""SELECT question, status, metric_id, result, answer, interpretation FROM app.qa_runs
                           WHERE database_id = %s AND interpretation->>'thread_id' = %s AND status = 'answered'
                           ORDER BY created_at DESC LIMIT 6""", (database_id, tid))
    for r in rows:
        if r["metric_id"] and r["metric_id"] != prev.get("metric_id") and \
                (r.get("interpretation") or {}).get("dimension") == it.get("dimension"):
            t = _prev_table(r)
            if t:
                return {**t, "question": r["question"], "metric_id": r["metric_id"]}
    return None


def _full_ranks(database_id: int, prev: dict[str, Any], e: dict[str, Any]) -> dict[str, Any] | None:
    """Thứ hạng trên toàn bộ các nhóm (không chỉ trong hai bảng top N): chạy SQL chuẩn của hai chỉ số theo cùng chiều và kỳ.
    Hai bảng top 5 thì nhóm có trong bảng này mà không có trong bảng kia không so được thứ hạng; tính đủ thì so được hết."""
    from lvda.metrics import run_certified

    it = prev.get("interpretation") or {}
    dim, tm = it.get("dimension"), it.get("base_time") or it.get("time") or {}
    if not dim or not e.get("metric_id") or not prev.get("metric_id"):
        return None
    out = {}
    for key, mid in (("a", e["metric_id"]), ("b", prev["metric_id"])):
        try:
            r = run_certified(database_id, mid, tm.get("start"), tm.get("end"), dim, top=100)
        except Exception:  # noqa: BLE001 - chỉ số chưa chứng nhận hay không chia được theo chiều này: so trong hai bảng như cũ
            return None
        rows = [x for x in r.get("rows") or [] if x[-1] is not None]
        out[key] = {str(x[0]): i + 1 for i, x in enumerate(rows)}
    out["n"] = max(len(out["a"]), len(out["b"]))
    return out


def _ask(question: str) -> str | None:
    """Câu hỏi muốn biết gì (JEV đủ chắc); None thì dùng luật từ khóa làm dự phòng."""
    from lvda.rag import cues

    return cues.get(question, "ask")


def compares_rankings(question: str) -> bool:
    """So thứ hạng giữa hai cách xếp đã trả ở các lượt trước. JEV hoặc luật nhận ra đều được: phép này chỉ chạy khi có đủ hai
    bảng xếp hạng, nên nhận nhầm không hại."""
    return _ask(question) == "rank_diff" or bool(RANK_DIFF.search(_ascii(question.lower())))


def detect(database_id: int, question: str, prev: dict[str, Any] | None) -> dict[str, Any] | None:
    from lvda.rag import cues

    rec = detect_reconcile(question, prev)
    if rec:
        return rec
    ask = _ask(question)
    if prev and compares_rankings(question):
        t, e = _prev_table(prev), _earlier_table(database_id, prev)
        if t and e:
            return {"op": "rank_diff", "t": t, "e": e, "full": _full_ranks(database_id, prev, e)}
    if cues.get(question, "relation") == "new":
        return None  # JEV chắc là câu hỏi mới: chạy truy vấn mới, không tính trên bảng vừa trả
    t = _prev_table(prev)
    if not t:
        return None
    a = _ascii(question.lower()).strip()
    if len(a.split()) > 18 or _changes_scope(database_id, question, prev):
        return None
    # ý câu hỏi lấy từ JEV khi đủ chắc; con số ngưỡng vẫn tách bằng luật (tách số, không phải hiểu nghĩa)
    if (m := THRESH.search(a)) and (ask == "threshold" if ask else (WHICH.search(a) or len(a.split()) <= 6)):
        x = float(m.group(2).replace(",", "."))
        if t["fmt"] == "percent" and (m.group("pct") or x > 1):
            x /= 100
        above = re.match(BELOW, m.group("dir")) is None
        return {"op": "filter", "t": t, "x": x, "above": above, "raw": m.group(0)}
    if t["is_time"]:
        if ask in ("change_top", "change_bottom"):
            return {"op": "change", "t": t, "up": ask == "change_top"}
        if ask is None and CHANGE_EXT.search(a):
            return {"op": "change", "t": t, "up": CHANGE_EXT.search(a).group(1) == "tang"}
    hits = _value_in_question(t, a)
    if hits and (ask == "share" if ask else SHARE.search(a)) and t["fmt"] in ("currency", "integer", "number"):
        return {"op": "share", "t": t, "rows": hits}  # tỷ trọng chỉ có nghĩa với số cộng được
    if hits and (ask in ("lookup", "value", "change") if ask else (LOOKUP_ASK.search(a) or len(a.split()) <= 4)):
        return {"op": "lookup", "t": t, "rows": hits, "compare": bool(re.search(r"\b(hon|so voi)\b", a))}
    if not hits and (ask in ("top", "bottom") if ask else (WHICH.search(a) and EXTREME.search(a))):
        return {"op": "extreme", "t": t, "low": ask == "bottom" if ask else bool(LOW_WORDS.search(a))}
    return None


def run(op: dict[str, Any], prev: dict[str, Any]) -> dict[str, Any]:
    """Câu trả lời {text, points, result, focus_time}. Mọi số lấy từ bảng của lượt trước."""
    from lvda.agent.answer import _label

    t = op["t"]
    fv = _fv(t)
    rows = [r for r in t["rows"] if r[1] is not None]
    base_q = prev.get("question") or ""
    it = prev.get("interpretation") or {}
    period = (it.get("base_time") or it.get("time") or {}).get("label")
    scope = f"{t['measure'].lower()}{' ' + period if period else ''}"
    out: dict[str, Any] = {"points": [], "result": None, "focus_time": None, "numbers": []}
    if op["op"] == "filter":
        x, above = op["x"], op["above"]
        keep = [r for r in rows if (r[1] > x if above else r[1] < x)]
        word = "trên" if above else "dưới"
        if not keep:
            out["text"] = f"Không có {t['dim']} nào có {scope} {word} {fv(x)}."
            out["numbers"] = re.findall(r"\d+", fv(x))
        else:
            out["text"] = f"Có {len(keep)}/{len(rows)} {t['dim']} có {scope} {word} {fv(x)}."
            out["points"] = [f"{_label(r[0])}: {fv(r[1])}" for r in keep[:10]]
            if len(keep) > 10:
                out["points"].append(f"và {len(keep) - 10} {t['dim']} khác (xem bảng)")
            out["numbers"] = re.findall(r"\d+", fv(x)) + [str(len(keep)), str(len(rows)), str(len(keep) - 10)]
        out["result"] = {"columns": t["cols"], "rows": keep}
        out["chart"] = {"highlight": [r[0] for r in keep], "threshold": x, "sort_desc": not t["is_time"]}
    elif op["op"] == "change":
        seq = rows
        diffs = [(seq[i][0], seq[i][1] - seq[i - 1][1], seq[i - 1], seq[i]) for i in range(1, len(seq))]
        if not diffs:
            out["text"] = "Bảng vừa có chỉ có một kỳ nên chưa so được mức tăng giảm."
        else:
            best = max(diffs, key=lambda d: d[1]) if op["up"] else min(diffs, key=lambda d: d[1])
            word = "tăng" if best[1] >= 0 else "giảm"
            pct = (best[1] / abs(best[2][1]) * 100) if best[2][1] else None
            pct_s = f" ({'+' if best[1] >= 0 else '−'}{abs(pct):.1f}%)".replace(".", ",") if pct is not None else ""
            want = "tăng" if op["up"] else "giảm"
            if (best[1] >= 0) != op["up"]:
                out["text"] = f"Không có {t['dim']} nào {want} so với kỳ liền trước trong bảng {scope}."
            else:
                out["text"] = (f"{_label(best[0])} {word} mạnh nhất: {fv(best[2][1])} → {fv(best[3][1])}, "
                               f"{word} {fv(abs(best[1]))}{pct_s} so với {_label(best[2][0])}.")
                out["focus_time"] = _span_of(best[0])
                out["chart"] = {"highlight": [best[2][0], best[0]]}
            ranked = sorted(diffs, key=lambda d: d[1], reverse=op["up"])[:3]
            out["points"] = [f"{_label(d[2][0])} → {_label(d[0])}: {'+' if d[1] >= 0 else '−'}{fv(abs(d[1]))}" for d in ranked]
            out["result"] = {"columns": [t["cols"][0], t["cols"][1] + "_change"], "rows": [[d[0], d[1]] for d in diffs]}
            out["delta_values"] = [abs(d[1]) for d in diffs] + ([pct] if pct is not None else [])
    elif op["op"] in ("lookup", "share"):
        ranked = sorted(rows, key=lambda r: r[1], reverse=True)
        pts = []
        for r in op["rows"]:
            if r[1] is None:
                pts.append(f"{_label(r[0])}: không có số liệu")
                continue
            rank = ranked.index(r) + 1
            line = f"{_label(r[0])}: {fv(r[1])}, đứng thứ {rank}/{len(ranked)}"
            if op["op"] == "share":
                total = sum(x[1] for x in rows)
                share = r[1] / total * 100 if total else 0
                share_s = f"{share:.1f}".replace(".", ",")
                line = f"{_label(r[0])}: {fv(r[1])}, chiếm {share_s}% của tổng {fv(total)}"
                out.setdefault("delta_values", []).extend([share, total])
            pts.append(line)
            out["numbers"] += [str(rank), str(len(ranked))]
        top, bottom = ranked[0], ranked[-1]
        if op["op"] == "lookup" and len(op["rows"]) == 1 and op["rows"][0][1] is not None:
            # so với thứ hạng và hai đầu của bảng, không so với trung bình cộng (trung bình của các tỷ lệ không có nghĩa)
            r = op["rows"][0]
            rank = ranked.index(r) + 1
            out["text"] = (f"{_label(r[0])}: {scope} là {fv(r[1])}, đứng thứ {rank}/{len(ranked)} {t['dim']} "
                           f"(cao nhất {_label(top[0])} {fv(top[1])}, thấp nhất {_label(bottom[0])} {fv(bottom[1])}).")
            pts = []
        elif op["op"] == "share" and len(op["rows"]) == 1 and op["rows"][0][1] is not None:
            # một nhóm: câu chính là chính tỷ trọng đó, không để câu dẫn cụt “Doanh thu gộp theo bang:” và số nằm ở dòng dưới
            r, total = op["rows"][0], sum(x[1] for x in rows)
            share_s = f"{(r[1] / total * 100 if total else 0):.1f}".replace(".", ",")
            out["text"], pts = f"{_label(r[0])} chiếm {share_s}% {scope}: {fv(r[1])} trên tổng {fv(total)}.", []
        else:
            out["text"] = f"{scope[:1].upper() + scope[1:]} theo {t['dim']}:"
        out["points"] = pts
        out["result"] = {"columns": t["cols"], "rows": op["rows"]}
        out["chart"] = {"highlight": [r[0] for r in op["rows"]], "sort_desc": not t["is_time"]}
    elif op["op"] == "rank_diff":
        e = op["e"]

        def ranks(tab):
            rs = sorted([r for r in tab["rows"] if r[1] is not None], key=lambda r: r[1], reverse=True)
            return {str(r[0]): i + 1 for i, r in enumerate(rs)}

        ra, rb = ranks(e), ranks(t)  # e: cách xếp trước (ví dụ theo doanh thu), t: cách xếp vừa có (theo số đơn)
        name_a, name_b = e["measure"].lower(), t["measure"].lower()
        full = op.get("full")
        if full:
            # thứ hạng trên toàn bộ các nhóm: mọi nhóm có mặt ở một trong hai bảng đều so được, không còn “chỉ có ở bảng kia”
            keys = list(dict.fromkeys([*ra, *rb]))
            ra = {k: full["a"][k] for k in keys if k in full["a"]}
            rb = {k: full["b"][k] for k in keys if k in full["b"]}
            out["assumptions"] = [f"Thứ hạng tính trên toàn bộ {full['n']} {t['dim']} bằng SQL chuẩn của hai chỉ số, "
                                  "không chỉ trong hai bảng top vừa có"]
            out["evidence"] = [f"Hạng theo {name_a}: " + ", ".join(f"{_label(k)} {v}" for k, v in sorted(full["a"].items(), key=lambda x: x[1])[:15]),
                               f"Hạng theo {name_b}: " + ", ".join(f"{_label(k)} {v}" for k, v in sorted(full["b"].items(), key=lambda x: x[1])[:15])]
        both = [k for k in ra if k in rb]
        only_a = [k for k in ra if k not in rb]
        only_b = [k for k in rb if k not in ra]
        if both:
            moved = sorted(both, key=lambda k: abs(ra[k] - rb[k]), reverse=True)
            k = moved[0]
            if ra[k] == rb[k]:
                out["text"] = f"Các {t['dim']} có mặt ở cả hai bảng giữ nguyên thứ hạng theo {name_a} và theo {name_b}."
            else:
                out["text"] = (f"{_label(k)} chênh thứ hạng nhiều nhất: hạng {ra[k]} theo {name_a}, hạng {rb[k]} theo {name_b} "
                               f"(lệch {abs(ra[k] - rb[k])} bậc).")
            out["points"] = [f"{_label(x)}: hạng {ra[x]} theo {name_a}, hạng {rb[x]} theo {name_b}" for x in moved[:5]]
            # biểu đồ dốc: mỗi nhóm một đường nối hạng theo cách xếp này sang hạng theo cách xếp kia
            out["chart"] = {"slope": {"items": [{"label": _label(x), "a": ra[x], "b": rb[x]} for x in moved[:8]],
                                      "a_name": f"Theo {name_a}", "b_name": f"Theo {name_b}",
                                      "title": f"Thứ hạng {t['dim']}: theo {name_a} và theo {name_b}", "highlight": [_label(k)]}}
        else:
            out["text"] = f"Hai bảng không có {t['dim']} nào chung để so thứ hạng."
        if only_a:
            out["points"].append(f"Chỉ có trong bảng theo {name_a}: {', '.join(_label(x) for x in only_a[:5])}")
        if only_b:
            out["points"].append(f"Chỉ có trong bảng theo {name_b}: {', '.join(_label(x) for x in only_b[:5])}")
        out["result"] = None
        base_q = f"{e['question']} / {base_q}"
    elif op["op"] == "extreme":
        ranked = sorted(rows, key=lambda r: r[1], reverse=not op["low"])
        r = ranked[0]
        word = "thấp nhất" if op["low"] else "cao nhất"
        out["text"] = f"{_label(r[0])} {word} với {fv(r[1])} ({scope})."
        out["points"] = [f"{i + 1}. {_label(x[0])}: {fv(x[1])}" for i, x in enumerate(ranked[:3])]
        out["result"] = {"columns": t["cols"], "rows": ranked[:10]}
        out["numbers"] += ["1", "2", "3"]
        out["chart"] = {"highlight": [r[0]], "sort_desc": not t["is_time"]}
    out["based_on"] = base_q
    return out
