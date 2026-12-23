"""Execution-accuracy comparator of eval v2 (column-name/order agnostic, value-based alignment, tolerance, top_k)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness.compare import canon, compare_any, compare_tables, merge_parts  # noqa: E402

GOLD = {"columns": ["state", "revenue"], "rows": [["SP", 1000.0], ["RJ", 500.0], ["MG", 250.0]]}


def test_same_table_matches():
    assert compare_tables(GOLD, GOLD)["match"]


def test_column_names_and_order_ignored():
    pred = {"columns": ["doanh_thu", "bang"], "rows": [[500.0, "RJ"], [250.0, "MG"], [1000.0, "SP"]]}
    r = compare_tables(GOLD, pred)
    assert r["match"] and r["mapping"] == {"state": "bang", "revenue": "doanh_thu"}


def test_numeric_tolerance_and_ints():
    pred = {"columns": ["s", "v"], "rows": [["SP", 1002], ["RJ", 499.0], ["MG", 250.4]]}
    assert compare_tables(GOLD, pred, {"rel_tol": 0.005})["match"]
    assert not compare_tables(GOLD, pred, {"rel_tol": 0.001, "abs_tol": 0.01})["match"]


def test_wrong_value_fails_with_reason():
    pred = {"columns": ["s", "v"], "rows": [["SP", 1000.0], ["RJ", 600.0], ["MG", 250.0]]}
    r = compare_tables(GOLD, pred)
    assert not r["match"] and r["reason"] == "column_missing"


def test_values_misaligned_between_columns():
    # each column holds the right values but the pairing is wrong (entities swapped)
    pred = {"columns": ["s", "v"], "rows": [["RJ", 1000.0], ["SP", 500.0], ["MG", 250.0]]}
    r = compare_tables(GOLD, pred)
    assert not r["match"] and r["reason"] == "values" and r["row_recall"] < 1


def test_extra_columns_allowed_or_not():
    pred = {"columns": ["rank", "s", "v"], "rows": [[1, "SP", 1000.0], [2, "RJ", 500.0], [3, "MG", 250.0]]}
    assert compare_tables(GOLD, pred)["match"]
    assert compare_tables(GOLD, pred, {"allow_extra_columns": False})["reason"] == "extra_columns"


def test_extra_or_missing_rows_fail():
    pred = {"columns": ["s", "v"], "rows": [*GOLD["rows"], ["BA", 10.0]]}
    assert compare_tables(GOLD, pred)["reason"] == "row_count"


def test_order_matters():
    rev = {"columns": ["s", "v"], "rows": list(reversed(GOLD["rows"]))}
    assert compare_tables(GOLD, rev)["match"]
    r = compare_tables(GOLD, rev, {"order_matters": True})
    assert not r["match"] and r["reason"] == "order"


def test_top_k_uses_first_rows():
    pred = {"columns": ["s", "v"], "rows": [*GOLD["rows"], ["BA", 10.0], ["PR", 5.0]]}
    assert compare_tables(GOLD, pred, {"top_k": 3, "order_matters": True})["match"]
    short = {"columns": ["s", "v"], "rows": GOLD["rows"][:2]}
    assert not compare_tables(GOLD, short, {"top_k": 3})["match"]


def test_percent_scale_is_recorded():
    g = {"columns": ["m", "rate"], "rows": [["2017-01", 0.1234], ["2017-02", 0.2]]}
    p = {"columns": ["thang", "ty_le_pct"], "rows": [["2017-01-01T00:00:00", 12.34], ["2017-02-01", 20.0]]}
    r = compare_tables(g, p)
    assert r["match"] and r["scaled"] == {"rate": 100.0}


def test_date_representations():
    assert canon("2017-01-01T00:00:00+00:00") == canon("2017-01-01") == canon("2017-01") == canon("1/2017")
    assert canon("2017-01-01T10:00:00") != canon("2017-01-01")


def test_scalar_answer_inside_wider_table():
    g = {"columns": ["n"], "rows": [[42]]}
    p = {"columns": ["label", "value"], "rows": [["Số đơn", 42.0]]}
    assert compare_tables(g, p)["match"]


def test_nulls_and_empty():
    g = {"columns": ["a", "b"], "rows": [["x", None], ["y", 2.0]]}
    p = {"columns": ["b", "a"], "rows": [[2.0, "y"], [None, "x"]]}
    assert compare_tables(g, p)["match"]
    assert compare_tables({"columns": ["a"], "rows": []}, {"columns": ["z"], "rows": []})["match"]
    assert compare_tables(g, None)["reason"] == "no_result"


def test_acceptable_readings_and_parts():
    alt = {"columns": ["s", "v"], "rows": [["SP", 1.0]]}
    pred = [("result", {"columns": ["s", "v"], "rows": [["SP", 1.0]]})]
    assert compare_any([GOLD, alt], pred, None)["gold_index"] == 1
    parts = [{"columns": ["gmv"], "rows": [[10.0]]}, {"columns": ["orders"], "rows": [[3]]}]
    merged = merge_parts(parts)
    g2 = {"columns": ["orders", "gmv"], "rows": [[3, 10.0]]}
    assert compare_tables(g2, merged)["match"]


def test_null_and_unknown_group_labels():
    g = {"columns": ["category", "n"], "rows": [["unknown", 5], ["bed", 3]]}
    p = {"columns": ["category", "n"], "rows": [[None, 5], ["bed", 3]]}
    assert compare_tables(g, p)["match"]


def test_case_and_trim_of_labels():
    g = {"columns": ["source", "n"], "rows": [["ERP", 10], ["POS", 10], ["WEB", 10]]}
    p = {"columns": ["he_thong", "n"], "rows": [["erp ", 10], ["pos", 10], ["Web", 10]]}
    assert compare_tables(g, p)["match"]


def test_period_keys_quarter_and_year():
    g = {"columns": ["quarter", "v"], "rows": [["2017-01-01", 1.0], ["2017-04-01", 2.0]]}
    p = {"columns": ["q", "v"], "rows": [["2017-Q1", 1.0], ["Q2/2017", 2.0]]}
    assert compare_tables(g, p)["match"]
    gy = {"columns": ["year", "v"], "rows": [["2017-01-01T00:00:00", 1.0], ["2018-01-01", 2.0]]}
    py = {"columns": ["nam", "v"], "rows": [[2017, 1.0], [2018.0, 2.0]]}
    assert compare_tables(gy, py)["match"] and compare_tables(py, gy)["match"]


def test_booleans_as_numbers():
    g = {"columns": ["is_late", "n"], "rows": [[True, 7], [False, 93]]}
    p = {"columns": ["late", "n"], "rows": [[1, 7], [0, 93]]}
    assert compare_tables(g, p)["match"]


def test_renamed_derived_labels_are_a_diagnostic_not_a_match():
    g = {"columns": ["bucket", "n"], "rows": [["0-7", 40], ["8-14", 35], ["15+", 25]]}
    p = {"columns": ["nhom", "n"], "rows": [["dưới 1 tuần", 40], ["1-2 tuần", 35], ["trên 2 tuần", 25]]}
    r = compare_any([g], [("result", p)], None)
    assert not r["match"] and r["relabel_match"]["rename"]["dưới 1 tuần"] == "0-7"
