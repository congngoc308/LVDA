"""T1: phân loại lượt hội thoại và các câu trả lời bằng chữ (không cần LLM), khóa JEV và Gemini."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from lvda import config, db, llm_keys
from lvda.main import app
from lvda.rag import decision, graph, replies, turn

client = TestClient(app)
SECRET = "jev_test_" + "k" * 24 + "7q6w"


def login(email: str) -> dict:
    tok = client.post("/api/auth/login", json={"email": email, "password": "lvda1234"}).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def runs():
    ids: list[str] = []
    yield ids
    if ids:
        db.execute("DELETE FROM app.qa_runs WHERE id = ANY(%s)", (ids,))


@pytest.mark.parametrize("q,label,has_prev", [
    ("sao doanh thu thấp thế", "why", True),
    ("vì sao doanh thu giảm", "why", False),
    ("số này tính thế nào", "explain", True),
    ("kết quả này lấy từ bảng nào", "explain", True),
    ("cảm ơn", "chat", False),
    ("bạn làm được gì", "chat", False),
    ("bảng nào lưu thanh toán", "schema", False),
    ("doanh thu tháng 3/2018", "data", False),
    ("đơn vị là j", "explain", True),
    ("gmv tính như thế nào", "metric_def", False),
    ("join fct_payments với fct_orders bằng cột nào", "schema", False),
    ("cột delivered_at đến từ đâu", "lineage", False),
    ("order_id có bị trùng không", "quality", False),
    ("viết SQL đếm số đơn theo bang", "sql", False),
])
def test_local_classifier(q, label, has_prev):
    r = turn.local(q, has_prev)
    # câu mẫu chỉ tự quyết khi gần như trùng; còn lại là dự đoán, dùng khi không gọi được JEV/LLM
    assert (r["label"] or r["guess"]) == label, r


def test_explain_needs_a_previous_answer():
    assert turn.local("số này tính thế nào", has_prev=False)["label"] != "explain"


class FakeLLM:
    """Gateway giả: trả `payload` theo lược đồ được yêu cầu (None = không gọi được LLM)."""

    def __init__(self, payload: dict | None):
        self.payload, self.calls = payload, []

    def chat_json(self, role, task, prompt, schema, **kw):
        from lvda.rag.gateway import GatewayUnavailable

        self.calls.append(task)
        if self.payload is None:
            raise GatewayUnavailable("fake")
        return SimpleNamespace(data=schema(**self.payload), provider="fake", model="fake-1", tokens_in=10, tokens_out=10, cost_usd=0)

    def available(self, role="fast"):
        return self.payload is not None


@pytest.fixture
def llm(monkeypatch):
    def use(payload):
        fake = FakeLLM(payload)
        monkeypatch.setattr(replies, "get_gateway", lambda: fake)
        return fake
    return use


def test_why_runs_drilldown_not_a_single_number(runs, llm):
    """Lỗi cũ: “sao doanh thu thấp thế” khớp từ “doanh thu” nên trả luôn một con số và gắn Xanh."""
    llm(None)
    run = graph.ask(1, None, "sao doanh thu thấp thế", no_cache=True)
    runs.append(run["id"])
    assert run["status"] == "replied" and run["intent"] == "why"
    assert run["final_verdict"] is None and run["result"] is None
    ans = run["answer"]
    # tối đa 3 insight + 1 ý cuối nói rõ đây là phân rã số liệu, chưa phải nguyên nhân
    assert len(ans["queries"]) >= 3 and ans["evidence"] and 2 <= len(ans["points"]) <= 4
    assert "chưa phải nguyên nhân" in ans["points"][-1]
    assert "mức giảm" in " ".join(ans["points"]) or "mức tăng" in " ".join(ans["points"])  # có mức đóng góp, không chỉ liệt kê


def test_why_summary_must_use_real_numbers(llm):
    llm({"headline": "Doanh thu giảm 99,9% vì mùa mưa.", "points": []})  # số bịa → bỏ, dùng bản soạn sẵn
    ans, use = replies.why(1, "vì sao doanh thu gộp tháng 7/2018 giảm", None)
    assert use["unsupported_numbers"] and "99,9" not in ans["text"] and ans["text"].startswith("Doanh thu gộp tháng 7/2018")
    assert ans["points"]  # bản soạn sẵn vẫn có insight đã tính
    llm({"headline": "Doanh thu tháng 7/2018 giảm 18,4%, chủ yếu từ credit_card.", "points": [ans["points"][0]]})
    ans2, use2 = replies.why(1, "vì sao doanh thu gộp tháng 7/2018 giảm", None)
    assert not use2["unsupported_numbers"] and ans2["text"].startswith("Doanh thu tháng 7/2018 giảm 18,4%")


def test_why_contributions_and_composition(llm):
    llm(None)
    from datetime import date

    from lvda.metrics import get_metric
    from lvda.rag import m0

    m = get_metric(1, "gmv")
    jul = m0._span("month", date(2018, 7, 1), date(2018, 8, 1))
    dd = replies.drilldown(1, m, jul)
    assert "−25.547,60 BRL" in dd["headline_fact"]  # mức chênh có sẵn trong dữ kiện
    assert any("93% mức giảm" in i["text"] for i in dd["insights"])  # credit_card chiếm phần lớn mức giảm
    aug = m0._span("month", date(2018, 8, 1), date(2018, 9, 1))
    assert "bình quân mỗi ngày" in replies.drilldown(1, m, aug)["insights"][0]["text"]  # kỳ thiếu ngày: so theo ngày trước
    comp = replies.drilldown(1, m, jul, "composition")
    assert "6/2018" not in comp["headline_fact"] and any("3 nhóm đầu chiếm" in i["text"] for i in comp["insights"])
    ans, _ = replies.why(1, "doanh thu tháng 7/2018 chủ yếu đến từ đâu", None)
    assert any("%" in p for p in ans["points"])


PREV = {"question": "doanh thu gộp năm 2018", "metric_id": "gmv", "status": "answered", "answer": {"text": "x"},
        "final_sql": "SELECT SUM(i.price + i.freight_value) AS gmv FROM mart.fct_order_items AS i JOIN mart.fct_orders AS o "
                     "ON o.order_id = i.order_id WHERE o.order_status = 'delivered'",
        "interpretation": {"time": {"label": "năm 2018", "start": "2018-01-01", "end": "2019-01-01", "grain": "year"}}}


def test_explain_template_aspects_need_no_llm(llm):
    fake = llm(None)
    how, _ = replies.explain(1, "số này tính thế nào", PREV)
    assert how["aspect"] == "how" and "SUM(i.price + i.freight_value)" in how["text"] and "Doanh thu gộp" in how["text"]
    src, _ = replies.explain(1, "lấy từ bảng nào", PREV)
    assert "mart.fct_order_items" in src["text"]
    assert fake.calls == []


def test_explain_grounded_answer(llm):
    llm({"answer": "Có, phí vận chuyển nằm trong phép tính.", "quotes": ["SUM(i.price + i.freight_value)"]})
    ans, use = replies.explain(1, "đã gồm phí vận chuyển chưa", PREV)
    assert ans["text"].startswith("Có") and ans["quotes"] == ["SUM(i.price + i.freight_value)"] and not use["bad_quotes"]
    llm({"answer": "Có, đã trừ đơn hủy.", "quotes": ["o.order_status <> 'canceled'"]})  # trích không có trong SQL → bỏ
    ans, use = replies.explain(1, "có tính đơn bị hủy không", PREV)
    assert use["bad_quotes"] and "o.order_status = 'delivered'" in ans["text"]


def test_explain_through_graph(runs, llm):
    llm(None)
    first = graph.ask(1, None, "doanh thu gộp năm 2018", no_cache=True)
    runs.append(first["id"])
    how = graph.ask(1, None, "số này tính thế nào", prev_run_id=first["id"], no_cache=True)
    runs.append(how["id"])
    assert how["status"] == "replied" and how["intent"] == "explain"
    assert how["answer"]["sql"] == first["final_sql"] and how["answer"]["based_on"] == first["question"]


def test_chat_replies(runs, llm):
    fake = llm(None)
    run = graph.ask(1, None, "cảm ơn nhé", no_cache=True)
    runs.append(run["id"])
    assert run["status"] == "replied" and run["intent"] == "chat" and run["usage"]["llm_calls"] == 0
    ans, _ = replies.chat(1, "bạn làm được gì")
    assert "dán SQL" in ans["text"] and fake.calls == []
    llm({"answer": "Mình đang dùng fake-1."})
    ans, use = replies.chat(1, "bạn đang chạy mô hình nào")
    assert use.get("provider") == "fake"


def test_jev_contract(monkeypatch):
    """Đúng hợp đồng TypeSafe: POST /v1/systemone, câu hỏi choice, đọc answers.pick."""
    monkeypatch.setattr(llm_keys, "jev_key", lambda database_id=None: SECRET)
    seen = {}

    def fake_post(url, headers, json, **kw):
        seen.update(url=url, auth=headers["Authorization"], body=json, redirects=kw.get("follow_redirects"))
        return httpx.Response(200, json={"model": "jev-1.14.0", "usage": {"input_tokens": 120, "output_tokens": 3},
                                         "answers": {"pick": {"type": "choice", "choice": "why", "confidence": 0.93,
                                                              "probabilities": {"why": 0.93, "data": 0.07}}}})

    monkeypatch.setattr(httpx, "post", fake_post)
    d = decision.jev_classify("câu thử jev", {"why": "nguyên nhân", "data": "số liệu"})
    assert d is not None and d.choice == "why" and d.p == 0.93 and d.zone == "high" and d.adapter == "jev" and d.tokens == 123
    assert seen["url"] == "https://api.typesafe.ai/v1/systemone" and seen["auth"] == f"Bearer {SECRET}" and seen["redirects"] is False
    q = seen["body"]["questions"]["pick"]
    assert seen["body"]["model"] == config.JEV_MODEL and seen["body"]["state"] == "câu thử jev"
    assert q["type"] == "choice" and q["criteria"] == {"why": "nguyên nhân", "data": "số liệu"}


def test_jev_errors_fall_through(monkeypatch):
    monkeypatch.setattr(llm_keys, "jev_key", lambda database_id=None: SECRET)
    for code in (401, 429, 500, 529):
        monkeypatch.setattr(httpx, "post", lambda *a, code=code, **k: httpx.Response(code))
        assert decision.jev_classify(f"câu lỗi jev {code}", {"a": "a", "b": "b"}) is None
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(200, json={"oops": 1}))
    assert decision.jev_classify("câu sai định dạng", {"a": "a", "b": "b"}) is None


def test_jev_probe(monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda url, **k: httpx.Response(401))
    with pytest.raises(llm_keys.LlmKeyError):
        decision.jev_probe(SECRET)
    monkeypatch.setattr(httpx, "get", lambda url, **k: httpx.Response(200, json={"data": [{"id": "jev-1.13.0"}]}))
    with pytest.raises(llm_keys.LlmKeyError, match="jev-1.14.0"):
        decision.jev_probe(SECRET)
    monkeypatch.setattr(httpx, "get", lambda url, **k: httpx.Response(200, json={"data": [{"id": "jev-1.14.0"}, {"id": "jev-latest"}]}))
    decision.jev_probe(SECRET)


@pytest.mark.real_jev_key
def test_jev_key_encrypted(monkeypatch):
    probed = []
    monkeypatch.setattr(decision, "jev_probe", lambda key: probed.append(key))
    eng = login("engineer@lvda.dev")
    try:
        r = client.put("/api/db/1/settings/jev-key", headers=eng, json={"api_key": SECRET})
        assert r.status_code == 200 and SECRET not in r.text, r.text
        assert r.json()["current"]["key_hint"] == "…7q6w" and probed == [SECRET]
        assert SECRET not in db.fetch_one("SELECT key_enc FROM app.jev_keys WHERE database_id = 1")["key_enc"]
        assert llm_keys.jev_key(1) == SECRET
        assert SECRET not in client.get("/api/db/1/settings/jev-key", headers=eng).text
        viewer = login("analyst@lvda.dev")
        assert client.put("/api/db/1/settings/jev-key", headers=viewer, json={"api_key": SECRET}).status_code == 403
    finally:
        llm_keys.jev_remove(1)


def test_gemini_is_offered():
    assert "gemini" in llm_keys.PROVIDERS
    from lvda.rag.gateway import PROVIDERS

    assert PROVIDERS["gemini"]["url"].startswith("https://generativelanguage.googleapis.com/")


# ================================================================== nhãn kiểu data engineer (đọc catalog, 0 LLM)
from lvda.agent.pipeline import answer_question  # noqa: E402
from lvda.rag import engineer  # noqa: E402

PERM = {"hide_pii": False}


def test_metric_def_reads_the_certified_definition():
    r = engineer.metric_def(1, "gmv tính thế nào", None)
    assert r["text"].startswith("Doanh thu gộp (gmv v")
    assert any(p.startswith("Công thức: SUM(i.price + i.freight_value)") for p in r["points"])
    assert "Đơn vị: BRL (tiền tệ)" in r["points"]


def test_metric_def_compares_two_metrics(llm):
    llm(None)  # không có LLM: thẻ so sánh dựng sẵn từ định nghĩa
    r = engineer.metric_def(1, "gmv và aov khác gì nhau", None)
    assert "khác nhau" in r["text"] and any("COUNT(DISTINCT" in p for p in r["points"])
    assert r["metric_ids"] == ["gmv", "aov"]


def test_metric_def_answers_the_specific_question(llm):
    """Câu có/không về định nghĩa: câu đầu trả lời thẳng (LLM chỉ dựa trên định nghĩa), thẻ chỉ số vẫn đi kèm."""
    llm({"answer": "Không, doanh thu gộp không trừ voucher.", "quotes": [], "enough": True})
    r = engineer.metric_def(1, "doanh thu gộp có gồm voucher không", None, role="viewer")
    assert r["text"].startswith("Không,") and r["metric_ids"] == ["gmv"]
    assert not any("SUM(" in p for p in r["points"])  # người xem: ý chính bằng lời, không đưa công thức SQL


def test_definition_route_keeps_explain_for_previous_number():
    assert engineer.is_def_question(1, "doanh thu gộp có gồm voucher không", None)
    assert not engineer.is_def_question(1, "số này tính thế nào", {"metric_id": "gmv"})
    assert not engineer.is_def_question(1, "doanh thu gộp năm 2018 bao nhiêu", None)


def test_schema_join_keys_come_from_catalog():
    r = engineer.schema(1, "join fct_payments với fct_orders bằng cột nào", PERM)
    assert r["points"] == ["mart.fct_payments.order_id = mart.fct_orders.order_id (lấy 1 dòng: payment_sequential = 1)"]


def test_schema_grain_and_column_location():
    assert "order_id" in engineer.schema(1, "fct_orders grain là gì", PERM)["points"][0]
    r = engineer.schema(1, "cột review_score nằm ở bảng nào", PERM)
    assert "mart.fct_reviews (integer)" in r["points"]


def test_schema_hides_pii_for_viewers():
    shown = " ".join(engineer.schema(1, "bảng fct_orders có những cột nào", {"hide_pii": True})["points"])
    from lvda.catalog import catalog_for

    pii = [c.rsplit(".", 1)[1] for c in catalog_for(1).pii if c.startswith("mart.fct_orders.")]
    assert all(f"{c} (" not in shown for c in pii)


def test_lineage_source_vs_impact():
    """“được dựng từ” là hỏi nguồn; bỏ dấu thì trùng “được dùng” (hỏi hạ nguồn)."""
    src = engineer.lineage(1, "cột delivered_at đến từ đâu", None, PERM)
    # một chuỗi duy nhất từ bản mart chính, không liệt kê thêm bản stg trùng tên như một cột riêng
    assert src["text"].startswith("mart.fct_orders.delivered_at ←") and src["text"].endswith("raw.orders.order_delivered_customer_date.")
    assert src["points"] == []
    built = engineer.lineage(1, "dim_customers được dựng từ bảng nào", None, PERM)
    assert built["text"].startswith("mart.dim_customers: đọc từ")
    imp = engineer.lineage(1, "đổi cột price thì ảnh hưởng chỉ số nào", None, PERM)
    assert "chỉ số đã chứng nhận" in imp["text"] and "Doanh thu gộp" in imp["points"][0]


def test_quality_runs_counting_sql():
    r = engineer.quality(1, "order_id của fct_orders có bị trùng không", PERM)
    assert r["text"].startswith("mart.fct_orders.order_id không trùng") and "count(DISTINCT" in r["sql"]
    r = engineer.quality(1, "cột delivered_at trống bao nhiêu phần trăm", PERM)
    assert r["text"].startswith("mart.fct_orders.delivered_at:") and "dòng trống" in r["text"]


def test_quality_with_own_condition_goes_to_the_data_pipeline():
    assert engineer.quality(1, "có đơn nào giao trước ngày mua không", PERM) is None
    assert engineer.sql(1, "viết SQL đếm đơn theo tháng", None) is None


def test_explain_unit_from_metric_definition():
    prev = {"question": "doanh thu gộp tháng 7/2018", "metric_id": "gmv", "final_sql": "SELECT 1", "answer": {}, "interpretation": {}}
    r, use = replies.explain(1, "đơn vị là j", prev)
    assert r["aspect"] == "unit" and r["text"].startswith("Đơn vị: BRL (tiền tệ)") and use == {}


@pytest.mark.parametrize("label,status", [("schema", "replied"), ("metric_def", "replied"), ("lineage", "replied")])
def test_graph_routes_engineer_labels(monkeypatch, runs, label, status):
    monkeypatch.setattr(turn, "classify", lambda *a, **k: {"label": label, "p": 1.0, "adapter": "test", "stage": "test"})
    run = graph.ask(1, None, "gmv và fct_orders.delivered_at", no_cache=True)
    runs.append(run["id"])
    assert run["status"] == status and run["intent"] == label and run["answer"]["text"]


def test_quality_handoff_reaches_data_pipeline(monkeypatch, runs):
    monkeypatch.setattr(turn, "classify", lambda *a, **k: {"label": "quality", "p": 1.0, "adapter": "test", "stage": "test"})
    run = graph.ask(1, None, "doanh thu tháng 7/2018", no_cache=True)
    runs.append(run["id"])
    assert run["status"] == "answered" and run["final_sql"]


def test_sql_inside_a_sentence_is_checked(runs):
    run = answer_question(1, None, "kiểm giúp câu này: SELECT count(*) FROM mart.fct_orders", persist=False)
    assert run["input_kind"] == "sql" and run["final_sql"].startswith("SELECT")


# ================================================================== hiểu sai đối tượng, lộ tên, đồng hạng, viết tắt
from lvda.rag import execute, m0  # noqa: E402
from lvda.rag.generate import question_checks  # noqa: E402

BY_CUSTOMER = ("SELECT c.full_name AS customer_name, COUNT(o.order_id) AS order_count FROM src_54.crm_dim_customer c "
               "JOIN src_54.sales_fct_order o ON o.customer_id = c.customer_id GROUP BY c.full_name ORDER BY 2 DESC LIMIT 10")
V10 = {"rule": "V10", "severity": "medium", "message_vi": "Trả về cột nhạy cảm full_name ở mức từng dòng.", "fix": None}


def test_slang_is_expanded_before_understanding():
    assert m0.normalize("khách hàng hay mua cái j")[0] == "khách hàng hay mua cái gì"
    assert m0.normalize("doanh thu 10k ko")[1].endswith("khong")
    assert m0.normalize("fct_orders.k")[0] == "fct_orders.k"  # tên cột không bị đụng


def test_grouping_by_the_wrong_entity_is_red():
    """Lỗi cũ: “khách hàng hay mua cái gì” ra top khách theo số đơn, vẫn Vàng."""
    f = question_checks(m0.normalize("khách hàng hay mua cái j")[1], BY_CUSTOMER, [])
    assert [x["rule"] for x in f] == ["Q01"] and f[0]["severity"] == "high" and "sản phẩm" in f[0]["message_vi"]
    ok = BY_CUSTOMER.replace("c.full_name AS customer_name", "p.category AS category").replace("GROUP BY c.full_name", "GROUP BY p.category") \
        .replace("JOIN src_54.sales_fct_order o", "JOIN src_54.sales_fct_order o JOIN src_54.dim_product p ON p.id = o.product_id")
    assert question_checks(m0.normalize("khách hàng hay mua cái gì")[1], ok, []) == []


def test_personal_names_escalate_unless_asked():
    q = m0.normalize("khách nào mua nhiều nhất")[1]
    assert question_checks(q, BY_CUSTOMER, [V10])[0]["severity"] == "high"
    asked = m0.normalize("cho tôi danh sách tên khách mua nhiều nhất")[1]
    assert question_checks(asked, BY_CUSTOMER, [V10])[0]["severity"] == "medium"


def test_ties_are_not_called_highest():
    all_tied = {"columns": ["name", "n"], "rows": [[f"k{i}", 4] for i in range(10)]}
    t = execute.answer_adhoc(all_tied, "")["text"]
    assert "Cao nhất" not in t and "đồng hạng" in t
    some = {"columns": ["name", "n"], "rows": [["a", 9], ["b", 9], ["c", 3]]}
    assert execute.answer_adhoc(some, "")["text"] == "N: tổng 21, ở 3 name. Cao nhất là a và b (9 mỗi nhóm)."


def test_q01_repair_loads_the_target_and_bridge_tables():
    from lvda.catalog import catalog_for
    from lvda.rag import retrieve
    from lvda.rag.generate import TARGETS

    pat = TARGETS[0][2]
    assert retrieve.target_tables(catalog_for(1), {"mart.dim_customers", "mart.fct_orders"}, pat) == \
        ["mart.dim_products", "mart.fct_order_items"]
    # bảng sản phẩm đã có trong schema: chỉ thiếu bảng cầu nối
    assert retrieve.target_tables(catalog_for(1), {"mart.fct_orders", "mart.dim_products"}, pat) == ["mart.fct_order_items"]


def test_adhoc_label_uses_text_columns():
    r = {"columns": ["id", "name", "qty", "sales"], "rows": [[7, "Sản phẩm 7", 105, 99.5], [8, "Sản phẩm 8", 90, 50.0]]}
    assert execute.answer_adhoc(r, "")["text"] == "Sales của 2 id. Cao nhất là Sản phẩm 7 (99,50)."
    only_ids = {"columns": ["buyer_id", "total"], "rows": [[45, 514.5], [13, 513.0]]}
    assert execute.answer_adhoc(only_ids, "")["text"] == "Total của 2 buyer id. Cao nhất là buyer_id 45 (514,50)."
    hashed = {"columns": ["product_id", "units_sold"], "rows": [["513f5b5ee9917f5f825e11d8bf09504e", 500], ["aa" * 16, 400]]}
    assert execute.answer_adhoc(hashed, "")["text"] == "Units sold: tổng 900, ở 2 product id. Cao nhất là product_id 513f5b5e… (500), chiếm 56% tổng."
    rate = {"columns": ["late_rate"], "rows": [[0.09]]}
    assert execute.answer_adhoc(rate, "", period="năm 2018")["text"] == "Late rate năm 2018: 9,0%."


def test_viewer_sees_aliases_instead_of_personal_data():
    from lvda.catalog import catalog_for
    from lvda.runs import mask_result

    cat = catalog_for(1)
    col = next(c for c in sorted(cat.pii) if "customer" in c)
    ver = {"fingerprint": {"outputs": [{"name": "who", "columns": [col], "aggregated": False},
                                       {"name": "n", "columns": [], "aggregated": True}]}}
    res = {"columns": ["who", "n"], "rows": [["Lê Đức Mai", 4], ["Trần An", 4], ["Lê Đức Mai", 2]]}
    out, cols, ans = mask_result(res, ver, cat, {"text": "Cao nhất: Lê Đức Mai với 4."})
    assert cols == ["who"] and out["alias"] == "Khách hàng"
    assert [r[0] for r in out["rows"]] == ["Khách hàng 1", "Khách hàng 2", "Khách hàng 1"]
    assert ans["text"] == "Cao nhất: Khách hàng 1 với 4."


def test_grouped_adhoc_text_says_the_point_once():
    """“phân bố các cửa hàng”: một câu nêu tổng, số nhóm, mức đều và nhóm đứng đầu; không nói “dòng”."""
    rows = [["Hà Nội", 8], ["Bắc Ninh", 8], ["Đồng Nai", 7], ["Long An", 4]]
    a = execute.answer_adhoc({"columns": ["province_name", "store_count"], "rows": rows}, "",
                             labels={"province_name": "Tỉnh", "store_count": "Số cửa hàng"})
    assert a["text"] == "Số cửa hàng: tổng 27, ở 4 tỉnh. Các tỉnh khá đều, từ 4 đến 8; cao nhất là Hà Nội và Bắc Ninh (8 mỗi nhóm)."
    assert "dòng" not in a["text"]
    assert not execute.numeric_guard(a["text"], {"columns": ["p", "n"], "rows": rows}, "", a.get("numbers", []))
    one = execute.answer_adhoc({"columns": ["area", "n"], "rows": [["Miền Bắc", 90], ["Miền Nam", 20], ["Miền Trung", 10]]}, "",
                               labels={"area": "Miền", "n": "Số cửa hàng"})
    assert one["text"] == "Số cửa hàng: tổng 120, ở 3 miền. Cao nhất là Miền Bắc (90), chiếm 75% tổng."
    cols = execute.adhoc_columns({"columns": ["region_name", "n"], "rows": rows}, {"region_name": "Tên khu vực"})
    assert cols[0]["label"] == "Khu vực"
