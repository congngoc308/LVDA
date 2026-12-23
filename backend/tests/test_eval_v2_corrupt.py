"""Planted-error generator for judge calibration, and the number reader it relies on."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness import corrupt, numread  # noqa: E402

ANS = "Năm 2017 bang SP có 1.234 đơn hợp lệ, chiếm 41,5% tổng số đơn; RJ đứng thứ hai với 567 đơn."


def test_read_numbers_vietnamese_formats():
    nums = {n.text: n for n in numread.read_numbers("Doanh thu 1.234.567,89 BRL, tăng 12,5%, khoảng 1,2 triệu; tháng 3/2018")}
    assert nums["1.234.567,89"].values[0] == 1234567.89
    assert nums["12,5%"].percent and nums["12,5%"].values[0] == 12.5
    assert abs(nums["1,2 triệu"].values[0] - 1.2e6) < 1e-6 and nums["1,2 triệu"].tol == 0.05e6
    assert all("2018" not in t for t in nums)  # dates are not measurements


def test_faithfulness_table_derived_echo():
    table = {"columns": ["state", "n"], "rows": [["SP", 1234], ["RJ", 567], ["MG", 1173]]}
    ev = numread.evidence_from([table], echo_texts=["top 3 bang năm 2017"])
    f = numread.faithfulness(ANS, ev)
    assert f["total"] == 3 and f["supported"] == 3 and f["derived"] == 1  # 41,5% = 1234 / 2974
    bad = numread.faithfulness("SP có 1.300 đơn", ev)
    assert bad["unsupported"] == ["1.300"]


def test_change_number_keeps_format():
    out = corrupt.change_number(ANS, "k")
    assert out and "1.444" in out and "1.234" not in out  # 1234 × 1.17


def test_shift_period_and_filters():
    assert "2016" in corrupt.shift_period(ANS) and "2017" not in corrupt.shift_period(ANS)
    assert corrupt.shift_period("Tháng 12/2017 có 5 đơn") == "Tháng 1/2018 có 5 đơn"
    dropped = corrupt.drop_filter("Số đơn của bang RJ năm 2017 là 1.234.", ["RJ"])
    assert "RJ" not in dropped and "1.234" in dropped
    changed = corrupt.change_filter("Số đơn của bang RJ là 1.234.", ["RJ"], {"RJ": ["MG", "SP"]}, "k")
    assert "RJ" not in changed and ("MG" in changed or "SP" in changed)


def test_swap_entity_and_claim_deterministic():
    sw = corrupt.swap_entity(ANS, ["SP", "RJ", "MG"])
    assert sw.index("RJ") < sw.index("SP")
    assert corrupt.unsupported_claim(ANS, "x") == corrupt.unsupported_claim(ANS, "x") != ANS


def test_all_corruptions_skip_inapplicable():
    out = corrupt.all_corruptions("Không có dữ liệu thời tiết.", "k", [], {}, [])
    assert set(out) == {"unsupported_claim"}
    full = corrupt.all_corruptions(ANS, "k", ["SP"], {"SP": ["BA"]}, ["SP", "RJ"])
    assert {"change_number", "shift_period", "swap_entity", "drop_filter", "change_filter", "unsupported_claim"} <= set(full)
