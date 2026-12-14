"""Hỏi kỳ trước ngày đầu của dữ liệu, kết luận thiếu dữ liệu ở vòng sửa, danh mục cấp trên, giá trị thật của cột trạng thái."""

from datetime import date
from types import SimpleNamespace

from lvda.rag import generate, graph, retrieve


def test_period_before_first_data_is_detected(monkeypatch):
    spans = {"s.sales_fct_order": (date(2024, 1, 1), date(2026, 9, 26)), "s.core_dim_date": (date(2023, 1, 1), date(2026, 12, 31))}
    monkeypatch.setattr(retrieve, "span", lambda cat, t: spans.get(t, (None, None)))
    # năm 2023 = [2023-01-01, 2024-01-01): trước ngày đầu của bảng đơn hàng, bảng lịch thì có
    assert set(retrieve.before_data(None, list(spans), "2024-01-01")) == {"s.sales_fct_order"}
    assert retrieve.before_data(None, list(spans), "2025-01-01") == {}


def test_empty_result_before_data_answers_without_rewriting(monkeypatch):
    """Hỏi 2023 khi đơn hàng có từ 01/2024: không viết lại SQL, trả lời “không có dữ liệu” theo đúng bảng được dùng."""
    t = "src_42.sales_fct_order"
    cat = SimpleNamespace(columns={t: {"ordered_at": "timestamp"}})
    monkeypatch.setattr(graph, "catalog_for", lambda db: cat)
    monkeypatch.setattr(retrieve, "span", lambda c, x: (date(2024, 1, 1), date(2026, 9, 26)))
    st = {"ctx": {"database_id": 42}, "sql": f"SELECT 1 FROM {t} o", "schema_slice": {"tables": []}, "rounds": 0,
          "time_ctx": {"main": {"start": "2023-01-01", "end": "2024-01-01", "label": "năm 2023", "grain": "year"}}}
    out = graph._coverage(st, {"columns": ["m", "v"], "rows": []})
    assert "repair" not in out and out["schema_slice"]["too_early"] == {t: ["01/2024", "09/2026"]}


def test_missing_data_in_a_repair_round_is_a_clear_refusal(monkeypatch):
    """Lỗi đã gặp: LLM kết luận thiếu dữ liệu ở vòng sửa, SQL rỗng đi vào bộ kiểm, người dùng thấy “Chỉ cho phép đúng một câu
    lệnh”. Giờ trả lời từ chối có giải thích."""
    monkeypatch.setattr(graph, "catalog_for", lambda db: None)
    monkeypatch.setattr(graph, "generate", lambda st, cat, role, repair=None: {
        "sql": "", "missing_data": "doanh thu theo kênh năm 2023", "assumptions": [], "problems": [], "column_labels": {},
        "usage": {"tokens": 0, "cost_usd": 0, "retries": 0, "provider": "x", "model": "m", "prompt": "", "raw": ""}})
    monkeypatch.setattr(graph, "_metrics", lambda st: {})
    st = {"ctx": {"database_id": 42}, "sql": "SELECT 1", "rounds": 1, "missing_retry": True,
          "repair": {"kind": "logic", "rules": ["E01"], "findings": []}}
    out = graph.n_m10(st)
    assert out["outcome"]["status"] == "refused" and "doanh thu theo kênh năm 2023" in out["outcome"]["answer"]["text"]


def test_parent_dimension_is_loaded():
    cat = SimpleNamespace(
        relationships=[{"child": "s.sales_dim_channel_detail", "parent": "s.core_dim_channel"},
                       {"child": "s.sales_fct_order", "parent": "s.sales_dim_channel_detail"}],
        deprecated=set(), columns={"s.core_dim_channel": {"id": "bigint", "channel_name": "text"}})
    assert retrieve.parent_dims(cat, ["s.sales_fct_order", "s.sales_dim_channel_detail"]) == ["s.core_dim_channel"]
    # bảng sự kiện trỏ lên danh mục: không phải quan hệ cấp trên
    assert retrieve.parent_dims(cat, ["s.sales_fct_order"]) == []


def test_status_column_shows_real_values(monkeypatch):
    from lvda.rag import execute

    monkeypatch.setattr(execute, "run", lambda sql, params=None: ({"rows": [["Hủy"], ["Hoàn tất"], ["Trả hàng"]]}, None))
    generate._enum_cache.clear()
    assert generate._enum_note("s.sales_fct_order", {"name": "status", "type": "text"}) == " [Hủy, Hoàn tất, Trả hàng]"
    assert generate._enum_note("s.sales_fct_order", {"name": "order_total", "type": "numeric"}) == ""


def test_duplicate_groups_are_caught():
    """Lỗi đã gặp: gộp theo tỉnh rồi chỉ đổi nhãn thành miền → “Miền Trung, 2024” ra nhiều dòng, biểu đồ đè giá trị."""
    bad = {"columns": ["region_area", "order_year", "total_revenue"],
           "rows": [["Miền Trung", 2024, 10.5], ["Miền Trung", 2024, 7.5], ["Miền Nam", 2024, 3.0]]}
    assert graph._dup_groups(bad) == (["region_area", "order_year"], "Miền Trung, 2024", 2)
    ok = {"columns": ["area", "y", "v"], "rows": [["Miền Trung", 2024, 1.0], ["Miền Trung", 2025, 2.0]]}
    assert graph._dup_groups(ok) is None


def test_two_dimension_text_compares_periods_and_never_counts_rows_as_groups():
    from lvda.rag import execute

    res = {"columns": ["area", "order_year", "revenue"],
           "rows": [["Miền Nam", 2024, 100.0], ["Miền Nam", 2025, 110.0], ["Miền Bắc", 2024, 80.0], ["Miền Bắc", 2025, 76.0]]}
    a = execute.answer_adhoc(res, "", labels={"area": "Miền", "order_year": "Năm", "revenue": "Doanh thu"})
    assert a["text"] == ("Doanh thu của 2 miền, 2024 so với 2025: Miền Nam 100 → 110 (+10%); Miền Bắc 80 → 76 (−5,0%). "
                         "Tổng 180 → 186 (+3,3%).")
    assert not execute.numeric_guard(a["text"], res, "", a.get("numbers", []))
    cost = {"columns": ["area", "expense_type", "total"],
            "rows": [["Miền Bắc", "Điện", 9], ["Miền Bắc", "Nước", 2], ["Miền Nam", "Điện", 5], ["Miền Nam", "Nước", 4]]}
    t = execute.answer_adhoc(cost, "", labels={"area": "Miền", "expense_type": "Loại chi phí", "total": "Chi phí"})["text"]
    assert t == "Chi phí của 2 miền chia theo 2 loại chi phí. Miền Bắc cao nhất, tổng 11; ô cao nhất là Miền Bắc, Điện (9)."


def test_year_labels_have_no_decimal():
    from lvda.agent.chart import _disp

    assert _disp(2024.0) == "2024" and _disp("2025.0") == "2025" and _disp(2.5) != "2"
