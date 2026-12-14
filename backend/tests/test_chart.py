"""Biểu đồ: LLM chọn mẫu, code kiểm theo yêu cầu khai báo của từng mẫu và dựng spec từ đúng các dòng đã chạy."""

import pytest

from lvda.agent import chart
from lvda.agent.chart import charts_for, choose, profile


def _run(columns, rows, answer=None, question="", **kw):
    return {"status": "answered", "final_verdict": "green", "question": question, "result": {"columns": columns, "rows": rows},
            "answer": answer or {}, "interpretation": kw.pop("interp", {}), **kw}


MONTHS = [[f"2017-{m:02d}-01", float(v)] for m, v in zip(range(1, 13), [3, 4, 4, 5, 5, 6, 6, 6, 7, 8, 12, 9], strict=True)]


@pytest.fixture(autouse=True)
def _no_cache():
    chart._cache.clear()


def test_single_number_has_no_chart():
    assert charts_for(_run(["gmv"], [[123.0]]), use_llm=False) == []


def test_red_and_refused_have_no_chart():
    rows = [["A", 1.0], ["B", 2.0]]
    assert charts_for(_run(["state", "v"], rows, final_verdict="red"), use_llm=False) == []
    assert charts_for(_run(["state", "v"], rows, status="refused"), use_llm=False) == []


def test_default_month_series_is_line_with_peak():
    [c] = charts_for(_run(["month", "gmv"], MONTHS), use_llm=False)
    assert c["kind"] == "line" and c["x"]["values"][0] == "1/2017" and c["highlight"] == [10]


def test_default_categories_are_ranked_hbar_with_cap():
    rows = [[f"S{i:02d}", float(i)] for i in range(27)]
    [c] = charts_for(_run(["state", "orders"], rows), use_llm=False)
    # cột ngang một chuỗi vẽ đủ tới 25 nhóm; quá thì cắt và ghi chú
    assert c["kind"] == "hbar" and c["x"]["values"][0] == "S26" and len(c["x"]["values"]) == 25 and "27" in c["note"]
    [c20] = charts_for(_run(["state", "orders"], rows[:20]), use_llm=False)
    assert len(c20["x"]["values"]) == 20 and not c20["note"]


def test_tied_top_groups_are_all_highlighted():
    rows = [["Hà Nội", 8], ["Bắc Ninh", 8], ["Đồng Nai", 7], ["Long An", 5]]
    [c] = charts_for(_run(["province", "stores"], rows), use_llm=False)
    assert c["kind"] == "hbar" and c["highlight"] == [0, 1]


def test_llm_choice_is_used_when_it_meets_the_template_needs(monkeypatch):
    rows = [[f"2018-0{m}-01", s, float(v)] for m in (1, 2, 3) for s, v in (("SP", 9), ("RJ", 7), ("MG", 5))]
    monkeypatch.setattr(chart, "_pick_llm", lambda q, p, valid: {"chart": "stacked_bar_100", "x": "month", "y": ["orders"],
                                                                 "color": "state", "title": "Cơ cấu số đơn theo bang"})
    meta = [{"key": "orders", "label": "Số đơn", "kind": "measure", "format": "integer"}]
    [c] = charts_for(_run(["month", "state", "orders"], rows, {"columns": meta}, question="tỷ trọng số đơn theo bang"))
    assert c["kind"] == "stacked_bar_100" and c["title"] == "Cơ cấu số đơn theo bang" and c["source"] == "llm"
    assert [s["name"] for s in c["series"]] == ["SP", "RJ", "MG"]


def test_llm_choice_breaking_a_rule_falls_back(monkeypatch):
    # tỷ trọng của một tỉ lệ (không cộng được) là vô nghĩa: không được vẽ cột chồng 100%
    rows = [[f"2018-0{m}-01", s, 0.1 * m] for m in range(1, 7) for s in ("SP", "RJ")]
    monkeypatch.setattr(chart, "_pick_llm", lambda q, p, valid: {"chart": "stacked_bar_100", "x": "month", "y": ["late_rate"],
                                                                 "color": "state"})
    [c] = charts_for(_run(["month", "state", "late_rate"], rows, question="tỉ lệ trễ theo bang theo tháng"))
    assert c["kind"] == "line" and c["source"] == "default" and len(c["series"]) == 2


def test_two_measures_different_units_never_share_an_axis():
    p = profile({"columns": ["state", "aov", "late_rate"], "rows": [[s, 100.0 + i, 0.05 * i] for i, s in enumerate("ABCDE")]},
                [{"key": "aov", "format": "currency", "unit": "BRL", "kind": "measure"}])
    assert chart.TEMPLATES["grouped_bar"].needs(p, {"x": "state", "y": ["aov", "late_rate"]}) is not None
    name, enc, _ = choose("", p, use_llm=False)
    assert name == "scatter"


def test_two_dimensions_without_time_trend_is_heatmap():
    rows = [[s, t, float(i + j)] for i, s in enumerate(["SP", "RJ", "MG"]) for j, t in enumerate(["boleto", "credit_card", "voucher"])]
    [c] = charts_for(_run(["state", "payment_type", "orders"], rows), use_llm=False)
    assert c["kind"] == "heatmap" and len(c["matrix"]) == 3 and len(c["matrix"][0]) == 3


def test_many_rows_of_one_measure_is_histogram():
    rows = [[f"o{i}", float(i % 17)] for i in range(60)]
    [c] = charts_for(_run(["order_id", "delivery_days"], rows), use_llm=False)
    assert c["kind"] == "histogram" and sum(b["count"] for b in c["bins"]) == 60 and c["threshold"]["axis"] == "x"


def test_compare_with_previous_period_is_two_bars():
    ans = {"compare": {"label": "năm 2017", "rows": [[80.0]], "columns": ["gmv"]}}
    [c] = charts_for(_run(["gmv"], [[100.0]], ans, interp={"time": {"label": "năm 2018"}}), use_llm=False)
    assert c["kind"] == "bar" and c["x"]["values"] == ["năm 2017", "năm 2018"] and c["delta"]["value"] == 20.0


def test_why_answer_draws_waterfall():
    steps = [{"label": "tháng 10/2017", "value": 78.0, "type": "total"}, {"label": "credit_card", "value": 30.0, "type": "delta"},
             {"label": "boleto", "value": 12.9, "type": "delta"}, {"label": "tháng 11/2017", "value": 120.9, "type": "total"}]
    run = {"status": "replied", "final_verdict": None, "answer": {"chart_data": {"waterfall": {"steps": steps, "title": "GMV",
                                                                                              "format": "currency", "unit": "BRL"}}}}
    [c] = charts_for(run, use_llm=False)
    assert c["kind"] == "waterfall" and c["steps"][1]["value"] == 30.0


def test_filter_hint_draws_base_table_with_threshold_and_marks():
    base = {"columns": ["state", "rate"], "rows": [["SP", 0.05], ["RJ", 0.15], ["MG", 0.12]]}
    hint = {"table": base, "highlight": ["RJ", "MG"], "threshold": 0.1, "sort_desc": True,
            "columns": [{"key": "rate", "label": "Tỷ lệ trễ", "kind": "measure", "format": "percent"}]}
    [c] = charts_for(_run(["state", "rate"], [["RJ", 0.15], ["MG", 0.12]]), hint, use_llm=False)
    assert c["x"]["values"] == ["RJ", "MG", "SP"] and c["highlight"] == [0, 1] and "10,0%" in c["threshold"]["label"]


def test_rank_change_draws_slope():
    hint = {"slope": {"items": [{"label": "A", "a": 1, "b": 3}, {"label": "B", "a": 3, "b": 1}], "a_name": "Theo GMV",
                      "b_name": "Theo số đơn", "title": "Thứ hạng", "highlight": ["A"]}}
    [c] = charts_for(_run(["x"], [[1]]), hint, use_llm=False)
    assert c["kind"] == "slope" and c["highlight"] == [0]


def test_answer_gets_default_chart_now_and_llm_pick_later(monkeypatch):
    rows = [[f"S{i}", float(10 - i)] for i in range(6)]
    run = _run(["state", "orders"], rows, question="top bang theo số đơn")
    assert chart.can_refine(run, None)  # cột ngang và cột đứng đều hợp lệ: để LLM chọn sau
    assert not chart.can_refine(_run(["gmv"], [[1.0]]), None)
    monkeypatch.setattr(chart, "_pick_llm", lambda q, p, valid: {"chart": "bar", "x": "state", "y": ["orders"], "title": "Số đơn theo bang"})
    [c] = chart.refine(run)
    assert c["kind"] == "bar" and c["source"] == "llm"
