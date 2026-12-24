"""Answer-level EX: table match, top-k derivation and computed values, each grounded in executed tables and the text."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness.answer_ex import Text, answer_ex  # noqa: E402

SERIES = {"columns": ["month", "n"], "rows": [[f"2017-{m:02d}-01", v] for m, v in zip(range(1, 13), [183, 300, 420, 400, 450, 420,
                                                                                                  430, 470, 500, 520, 615, 434], strict=True)]}


def test_table_match_includes_the_comparison_table():
    gold = {"columns": ["gmv"], "rows": [[36183.78]]}
    vis = [("result", {"columns": ["gmv"], "rows": [[120936.67]]}), ("compare_table", {"columns": ["gmv"], "rows": [[36183.78]]})]
    r = answer_ex([gold], vis, [], "", None)
    assert r["match"] and r["rule"] == "table"


def test_argmax_of_a_full_series_when_the_text_states_it():
    gold = {"columns": ["month", "order_count"], "rows": [["2017-11-01", 615]]}
    ok = answer_ex([gold], [("result", SERIES)], [], "12 tháng; cao nhất 11/2017 với 615.", {"top_k": 1})
    assert ok["match"] and ok["rule"] == "top_k" and not ok["table_match"]
    silent = answer_ex([gold], [("result", SERIES)], [], "Số đơn theo tháng năm 2017: 12 tháng.", {"top_k": 1})
    assert not silent["match"]


def test_difference_between_a_result_and_its_comparison_query():
    gold = {"columns": ["increase"], "rows": [[243]]}
    res = ("result", {"columns": ["order_count"], "rows": [[1966]]})
    cmp_ = ("exec:1", {"columns": ["order_count"], "rows": [[1723]]})
    text = "Số đơn hàng năm 2018: 1.966. So với năm 2017 (1.723): tăng 243 (+14,1%)."
    assert answer_ex([gold], [res], [cmp_], text, None)["rule"] == "computed"
    assert not answer_ex([gold], [res], [], text, None)["match"]  # 1723 was never executed


def test_stacked_periods_need_labels_in_the_text():
    gold = {"columns": ["quarter", "gmv"], "rows": [["2018-01-01", 280256.31], ["2018-04-01", 362537.65]]}
    res = ("result", {"columns": ["gmv"], "rows": [[362537.65]]})
    cmp_ = ("compare_table", {"columns": ["gmv"], "rows": [[280256.31]]})
    ok = "Doanh thu gộp quý 2/2018: 362.537,65 BRL. So với quý 1/2018 (280.256,31 BRL): tăng 82.281,34 BRL."
    assert answer_ex([gold], [res, cmp_], [], ok, None)["match"]
    assert not answer_ex([gold], [res, cmp_], [], "362.537,65 BRL và 280.256,31 BRL.", None)["match"]


def test_a_value_listed_in_a_longer_table_is_not_a_selection():
    gold = {"columns": ["order_count"], "rows": [[508]]}
    rank = {"columns": ["category", "n"], "rows": [["bed_bath_table", 541], ["office_furniture", 508], ["watches_gifts", 414]]}
    text = "cao nhất là bed_bath_table với 541. Đứng đầu: bed_bath_table 541, office_furniture 508"
    assert not answer_ex([gold], [("result", rank)], [], text, None)["match"]


def test_share_of_total():
    gold = {"columns": ["share"], "rows": [[593125.65 / 818835.63]]}
    base = {"columns": ["payment_type", "total"], "rows": [["credit_card", 593125.65], ["boleto", 200000.0], ["voucher", 25709.98]]}
    assert answer_ex([gold], [("base_table", base)], [], "credit_card chiếm 72,4% tổng tiền thanh toán", None)["match"]


def test_text_reading_of_dates_and_percent():
    t = Text("Tháng 11/2017 tăng 13,6%, quý 2/2018 và năm 2017")
    assert t.states("2017-11-01") and t.states(0.136) and t.states("2018-04-01") and t.states(2017)
    assert not t.states("2017-12-01")
