"""Biểu đồ: chọn mẫu, kiểm yêu cầu của mẫu, dựng spec từ đúng các dòng đã chạy, và các câu hỏi biểu đồ đã gặp lỗi."""

import pytest
from lvda.agent import chart
from lvda.agent.chart import charts_for, choose, profile
from datetime import date
from types import SimpleNamespace
from lvda.agent.answer import _label
from lvda.agent.chart import _disp
from lvda.rag import execute, generate, m0, retrieve, timeparse


# ==================== chart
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


# ==================== chart_questions
def test_open_and_paired_periods():
    a = date(2026, 9, 26)
    t = m0.parse_time("so don hang theo thang tu dau 2024 toi nay", a)["main"]
    assert (t["start"], t["end"]) == ("2024-01-01", "2026-09-27")
    t = m0.parse_time("doanh thu tu 2024 den 2025", a)["main"]
    assert (t["start"], t["end"]) == ("2024-01-01", "2026-01-01")
    p = m0.parse_time("doanh thu nam 2024 va nam 2025 cua tung mien", a)
    assert p["main"]["label"] == "năm 2025" and p["compare"]["label"] == "năm 2024"


def test_split_only_time_is_not_a_vague_period():
    """“qua từng quý” là cách chia trên toàn bộ dữ liệu, không hỏi lại mốc; “theo tháng … năm 2025” không cần LLM đọc lại."""
    q = "co cau doanh thu theo kenh ban thay doi the nao qua tung quy"
    assert timeparse.SPLIT_TIME.search(q) and not timeparse.TIME_WORD.search(timeparse.SPLIT_TIME.sub(" ", q))
    assert not timeparse._partial("so don hang theo thang va kenh ban nam 2025", {"grain": "year"})
    assert timeparse._partial("doanh thu thang bay nam 2025", {"grain": "year"})


def test_period_labels():
    assert _label("2025-01") == "1/2025" and _label("2024-Q2") == "Q2/2024" and _disp(2024.0) == "2024"


def test_unqualified_time_column_counts_as_time_filter():
    cat = SimpleNamespace(is_time=lambda c: c == "s.agg.report_month")
    sql = "SELECT report_month, SUM(n) FROM s.agg WHERE report_month >= '2024-01-01' GROUP BY report_month"
    assert generate.time_filtered(sql, cat) is True


def test_versioned_copy_aggregate_source_and_fact_guarantee():
    cat = SimpleNamespace(columns={"s.sales_fct_order": {}, "s.sales_fct_order_v1": {}, "s.sales_agg_order_monthly": {}},
                          deprecated=set(), relationships=[])
    assert retrieve.versioned_base(cat, "s.sales_fct_order_v1") == "s.sales_fct_order"
    assert retrieve.versioned_base(cat, "s.sales_fct_order") is None
    assert retrieve.source_facts(cat, ["s.sales_agg_order_monthly"]) == ["s.sales_fct_order"]
    assert retrieve.FACT_TABLE.search("s.sales_fct_order") and not retrieve.FACT_TABLE.search("s.merch_dim_product")


def test_coverage_ignores_dimension_tables(monkeypatch):
    """Ngày tạo cuối của bảng danh mục (kênh bán chi tiết, 10/11/2024) không phải là “dữ liệu mới tới đâu”."""
    monkeypatch.setattr(retrieve, "latest", lambda cat, t: date(2024, 11, 10))
    assert retrieve.gaps(None, ["s.sales_dim_channel_detail"], "2025-01-01") == {}
    assert retrieve.gaps(None, ["s.sales_fct_order"], "2025-01-01")


def test_relationship_text_and_rates():
    rows = [[f"Cửa hàng {i}", i * 10, 1000 + (i % 3)] for i in range(10)]
    t = execute.answer_adhoc({"columns": ["store_name", "area_m2", "total_revenue"], "rows": rows}, "",
                             labels={"store_name": "Cửa hàng", "area_m2": "Diện tích", "total_revenue": "Doanh thu"})["text"]
    assert t.startswith("Giữa diện tích và doanh thu của 10 cửa hàng:") and "hệ số tương quan" in t
    assert execute.RATE_COL.search("order_proportion") and execute.RATE_COL.search("revenue_share_percentage")


def test_cumulative_column_reports_the_last_value():
    rows = [["2024-01-01", 10], ["2024-02-01", 25], ["2024-03-01", 40]]
    t = execute.answer_adhoc({"columns": ["order_month", "cumulative_order_count"], "rows": rows}, "",
                             labels={"order_month": "Tháng", "cumulative_order_count": "Số đơn tích lũy"})["text"]
    assert t == "Số đơn tích lũy tới 3/2024: 40."


def test_single_group_names_the_group():
    # SQL trả nhóm đứng đầu bằng LIMIT 1: không nói "qua 1 tháng: cao nhất X, thấp nhất X"
    t = execute.answer_adhoc({"columns": ["report_month", "total_revenue"], "rows": [["2025-12", 799300.45]]}, "",
                             labels={"report_month": "Tháng", "total_revenue": "Doanh thu"})["text"]
    assert "thấp nhất" not in t and "12/2025" in t and "799.300,45" in t


def test_metric_dimension_from_reading():
    from lvda.rag.m2_m3 import dim_from_reading

    def rd(shape, entity):
        return {"fields": {"shape": {"value": shape, "p": 0.95, "ranked": []}, "entity": {"value": entity, "p": 0.95, "ranked": []}}}

    allowed = ["seller_state", "customer_state", "category", "payment_type", "month"]
    assert dim_from_reading(rd("rank", "none"), allowed)[0] == "month"  # "doanh thu tháng nào nhiều nhất"
    d, note, why = dim_from_reading(rd("breakdown", "region"), allowed)  # "doanh thu theo từng miền"
    assert d == "customer_state" and note and why is None
    assert dim_from_reading(rd("rank", "customer"), allowed)[2]  # chỉ số không chia theo khách → M10 viết SQL
    assert dim_from_reading(rd("single", "none"), allowed) == (None, None, None)
