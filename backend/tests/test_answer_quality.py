"""Các luật làm câu trả lời đúng và dễ đọc hơn (không gọi LLM)."""

from lvda.agent.answer import compose
from lvda.rag import guards
from lvda.rag.generate import question_checks
from lvda.rag.graph import _opaque_ids, _stale_relative


def test_dimension_answer_names_the_unit_and_lists_top_and_bottom():
    metric = {"name_vi": "Tỉ lệ giao trễ", "format": "percent", "unit": ""}
    rows = [["MT", 0.107], ["PA", 0.096], ["CE", 0.088], ["SC", 0.087], ["SP", 0.06]]
    a = compose(metric, {"dimension": "customer_state", "time": {"label": "năm 2018"}}, {"columns": ["customer_state", "r"], "rows": rows})
    assert "trong 5 bang" in a["text"] and "nhóm" not in a["text"]
    assert a["points"][0].startswith("Đứng đầu: MT 10,7%") and "SP 6,0%" in a["points"][1]


def test_relative_time_on_stale_data_asks_back():
    a = {"question_ascii": "doanh thu thang truoc",
         "time_ctx": {"anchor": "2018-08-29", "main": {"label": "tháng 7/2018", "grain": "month", "start": "2018-07-01", "end": "2018-08-01"}}}
    c = _stale_relative("doanh thu tháng trước", a)
    assert c and "29/8/2018" in c["text"] and "tháng 7/2018" in c["text"]
    assert c["suggestions"] == ["doanh thu tháng 7/2018", "doanh thu tháng 8/2018"]


def test_relative_meaning_question_is_answered_not_explained():
    g = guards.check(1, "tháng trước là tháng mấy", "viewer", {"answer": {"suggestions": ["doanh thu tháng 7/2018"]}})
    assert g and g["kind"] == "relative_time" and "dữ liệu chỉ có từ" in g["answer"]["text"]
    assert g["answer"]["suggestions"] == ["doanh thu tháng 7/2018"]


def test_hash_ids_only_result_suggests_readable_grouping():
    r = {"columns": ["product_id", "revenue"], "rows": [["513f5b5ee9917f5f825e11d8bf09504e", 1.0], ["a6568143b1ef422cf103b016b1c6e8e2", 2.0]]}
    o = _opaque_ids(1, r, "top 10 sản phẩm bán chạy nhất năm 2018")
    assert o and "không có tên sản phẩm" in o["text"] and o["suggestions"] == ["top 10 danh mục bán chạy nhất năm 2018"]
    assert _opaque_ids(1, {"columns": ["state", "n"], "rows": [["SP", 1], ["RJ", 2]]}, "x") is None


def test_threshold_in_question_must_be_in_sql():
    bad = "SELECT o.customer_state, COUNT(*) AS n FROM mart.fct_orders o GROUP BY 1 HAVING COUNT(*) > 0"
    good = "SELECT o.customer_state, COUNT(*) AS n FROM mart.fct_orders o WHERE o.order_status = 'canceled' GROUP BY 1 HAVING COUNT(*) > 100"
    q = "bang nao co don huy nhieu hon 100 don nam 2017"
    assert any(f["rule"] == "Q04" for f in question_checks(q, bad, []))
    assert not any(f["rule"] == "Q04" for f in question_checks(q, good, []))
    assert not any(f["rule"] == "Q04" for f in question_checks("bang nao tre tren 10%", "SELECT 1 HAVING AVG(x) > 0.1", []))
