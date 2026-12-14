"""Các lỗi tìm ra khi hỏi lần lượt bộ câu thử biểu đồ trên một warehouse chưa biết trước (14/12/2026)."""

from datetime import date
from types import SimpleNamespace

from lvda.agent.answer import _label
from lvda.agent.chart import _disp
from lvda.rag import execute, generate, m0, retrieve, timeparse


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
