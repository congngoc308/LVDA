"""Hiểu mốc thời gian: âm lịch, dịp trong năm, hỏi lại khi thiếu năm, luật Q03, câu hỏi "A hay B"."""

from datetime import date

import pytest

from lvda import eval_time
from lvda.rag import calendar_vn as cal
from lvda.rag import m0, timeparse


@pytest.mark.parametrize("year,day", [(2018, "2018-02-16"), (2020, "2020-01-25"), (2023, "2023-01-22"), (2024, "2024-02-10"),
                                      (2025, "2025-01-29"), (2026, "2026-02-17"), (2027, "2027-02-06")])
def test_tet_dates(year, day):
    assert cal.tet(year).isoformat() == day


def test_lunar_mid_autumn_and_hung_kings():
    assert cal.lunar_to_solar(15, 8, 2025) == date(2025, 10, 6)
    assert cal.lunar_to_solar(10, 3, 2025) == date(2025, 4, 7)


@pytest.mark.parametrize("cat", ["rule", "calendar", "ask", "none"])
def test_eval_without_model(cat):
    """Mọi câu luật + lịch phải tự làm được (không gọi mô hình)."""
    wrong = [(q, want, eval_time.evaluate(q, calendar=True, models=False))
             for q, want, c in eval_time.CASES if c == cat]
    wrong = [w for w in wrong if w[1] != w[2]]
    assert not wrong


def test_missing_year_asks_with_clickable_suggestions():
    q = "có bao nhiêu khách hàng trong tháng tết"
    _, a = m0.normalize(q)
    info = timeparse.understand_time(None, q, a, None, eval_time.ANCHOR, None, data=eval_time.DATA, models=False, memory=False)
    assert info["ask"] and not info.get("main")
    out = timeparse.ask_back(q, info)
    assert "năm nào" in out["text"]
    # gợi ý viết kỳ rõ ràng: bấm vào thì luật M0 đọc được ngay, không phải hỏi lại lần nữa
    first = out["suggestions"][0]
    assert first.startswith("có bao nhiêu khách hàng trong tháng 2/2026")
    main = m0.parse_time(m0.normalize(first)[1], eval_time.ANCHOR)["main"]
    assert (main["start"], main["end"]) == ("2026-02-01", "2026-03-01")
    again = timeparse.understand_time(None, first, m0.normalize(first)[1], main, eval_time.ANCHOR, None, data=eval_time.DATA,
                                      models=False, memory=False)
    assert again is None


def test_single_year_in_data_is_used_without_asking():
    q = "doanh thu tháng tết"
    _, a = m0.normalize(q)
    data = {"start": date(2025, 6, 1), "end": eval_time.ANCHOR}
    info = timeparse.understand_time(None, q, a, None, eval_time.ANCHOR, None, data=data, models=False, memory=False)
    assert info["main"]["start"] == "2026-02-01" and info["main"]["inferred_year"]


def test_jev_gate_without_model_asks():
    """JEV nói câu có kỳ mà không đọc được kỳ (không có mô hình): hỏi lại, không chạy trên toàn bộ dữ liệu."""
    reading = {"fields": {"time": {"value": "one_period", "p": 0.95, "ranked": []}}}
    q = "doanh thu đợt flash sale"
    _, a = m0.normalize(q)
    info = timeparse.understand_time(None, q, a, None, eval_time.ANCHOR, reading, data=eval_time.DATA, models=False, memory=False)
    assert info and not info.get("main") and info["unsure"]
    assert "kỳ nào" in timeparse.ask_back(q, info)["text"]


def test_custom_calendar_event(monkeypatch):
    own = {"peak": {"name": "Mùa cao điểm", "aliases": ["mua cao diem", "peak season"], "rule": {"type": "months", "months": [11, 12]},
                    "default": "month", "custom": True}}
    monkeypatch.setattr(cal, "events", lambda database_id: {**cal.BUILTIN, **own})
    q = "doanh thu mùa cao điểm 2025"
    _, a = m0.normalize(q)
    info = timeparse.understand_time(7, q, a, None, eval_time.ANCHOR, None, data=eval_time.DATA, models=False, memory=False)
    assert (info["main"]["start"], info["main"]["end"]) == ("2025-11-01", "2026-01-01")


def test_q03_flags_missing_time_filter():
    from lvda.rag.generate import question_checks

    tm = {"label": "tháng 2/2026", "start": "2026-02-01", "end": "2026-03-01"}
    f = question_checks("co bao nhieu khach hang", "SELECT COUNT(DISTINCT t1.id) AS n FROM src_42.crm_dim_customer AS t1", [],
                        None, cat=None, time_main=tm, people=True)
    q03 = [x for x in f if x["rule"] == "Q03"]
    assert q03 and q03[0]["severity"] == "high" and "bảng giao dịch" in q03[0]["message_vi"]
    ok = question_checks("co bao nhieu khach hang", "SELECT COUNT(DISTINCT o.customer_id) FROM s.orders o "
                         "WHERE o.ordered_at >= '2026-02-01' AND o.ordered_at < '2026-03-01'", [], None, time_main=tm)
    assert not [x for x in ok if x["rule"] == "Q03"]


def test_counts_people():
    from lvda.rag.generate import counts_people

    assert counts_people({"question_ascii": "co bao nhieu khach hang trong thang tet"})
    assert not counts_people({"question_ascii": "khach hang nao mua nhieu nhat"})


def test_clean_assumptions_drops_prompt_echo():
    from lvda.rag.generate import _clean_assumptions

    out = _clean_assumptions(["Tính tổng số lượng khách hàng theo yêu cầu trả MỘT con số tổng không GROUP BY.",
                              "Dùng cột ordered_at làm ngày đặt hàng."], "Trả một con số tổng (một dòng), không nhóm")
    assert out == ["Dùng cột ordered_at làm ngày đặt hàng."]


def test_either_question_answers_directly(monkeypatch):
    from lvda.rag import replies

    assert replies.either("đây là tổng khách hàng trong tết hay tổng khách hàng") == ("tổng khách hàng trong tết", "tổng khách hàng")
    assert replies.either("tại sao giảm") is None
    monkeypatch.setattr(replies, "explain_facts", lambda d, p: {
        "question": p["question"], "sql": "SELECT COUNT(DISTINCT t1.id) FROM s.crm_dim_customer t1", "measures": [], "where": [],
        "group_by": [], "tables": [], "assumptions": [], "period": "toàn bộ dữ liệu", "time_filtered": False, "lineage": []})
    ans, _ = replies.explain(1, "đây là tổng khách hàng trong tết hay tổng khách hàng",
                             {"question": "có bao nhiêu khách hàng trong tháng tết"})
    assert ans["text"].startswith("Đây là tổng khách hàng.")
    assert "không lọc theo thời gian" in ans["text"]
    assert ans["suggestions"] == ["Tổng khách hàng trong tết"]


def test_generic_tet_is_not_lunar_new_year_without_model():
    """"tết đoan ngọ" có trong lịch → Đoan Ngọ; "tết lào" không có → hỏi lại, không đoán Tết Nguyên đán."""
    for q, name in [("tết đoan ngọ có bao nhiêu đơn được bán", "Tết Đoan Ngọ")]:
        _, a = m0.normalize(q)
        info = timeparse.understand_time(None, q, a, None, eval_time.ANCHOR, None, data=eval_time.DATA, models=False, memory=False)
        assert info["ask"]["name"] == name
        sug = timeparse.ask_back(q, info)["suggestions"][0]
        assert sug == "có bao nhiêu đơn được bán ngày 19/06/2026 (Tết Đoan Ngọ 2026)"
    q = "doanh thu tết lào 2025"
    _, a = m0.normalize(q)
    info = timeparse.understand_time(None, q, a, None, eval_time.ANCHOR, None, data=eval_time.DATA, models=False, memory=False)
    assert not info.get("main") and info["unsure"] and info["phrase"] == "tết lào"


def test_unknown_lunar_event_from_model(monkeypatch):
    """Mô hình chỉ nói tên + ngày âm của dịp chưa có trong lịch; ngày dương do code tính."""
    ir = timeparse.TimeIR(kind="event", unknown_event="Tết Hàn thực", lunar_month=3, lunar_day=3, year=2025, confidence=0.9,
                          phrase="tết hàn thực")
    out = timeparse.resolve(ir, eval_time.ANCHOR, None, eval_time.DATA)
    assert out["main"]["start"] == "2025-03-31"


def test_correction_replaces_event_phrase():
    from lvda.rag.turn import correction

    assert correction("tôi hỏi tết đoan ngọ mà", {"question": "tết có bao nhiêu đơn được bán"}) ==         "tết đoan ngọ có bao nhiêu đơn được bán"
    # cụm không phải tên dịp: vẫn ghép như cũ (thay tiền tố sẽ để sót chữ cũ)
    assert correction("không phải, doanh thu gộp", {"question": "doanh thu thuần năm 2018"}) == "doanh thu thuần năm 2018, doanh thu gộp"


def test_calendar_question_answered_from_calendar(monkeypatch):
    from lvda.rag import replies

    monkeypatch.setattr("lvda.rag.m0.anchor_now", lambda d: eval_time.ANCHOR)
    monkeypatch.setattr(cal, "events", lambda database_id: dict(cal.BUILTIN))
    ans = replies.calendar_question(1, "trung thu có bao nhiêu ngày")
    assert ans["text"].startswith("Tết Trung thu là ngày 15/8 âm lịch.")
    assert ans["suggestions"] == ["Doanh thu Tết Trung thu 2026", "Số đơn Tết Trung thu 2026"]
    assert replies.calendar_question(1, "trung thu có bao nhiêu đơn") is None  # câu số liệu: đi pipeline


def test_absolute_year_learned_only_when_written():
    """“trong năm” đọc thành năm 2026 (tính từ hôm nay) không được học thành năm cố định: sang kho dữ liệu 2018 vẫn ra 2026."""
    assert not timeparse._year_in_phrase({"kind": "absolute", "year": 2026}, "trong nam")
    assert timeparse._year_in_phrase({"kind": "absolute", "year": 2026}, "nam 2026")
    assert timeparse._year_in_phrase({"kind": "relative", "grain": "year", "offset": -1}, "nam qua")
    assert timeparse._year_in_phrase({"kind": "absolute", "month": 7}, "thang bay")
