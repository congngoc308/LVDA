"""U — phiếu hiểu câu hỏi bằng một lần gọi JEV (giả lập HTTP đúng hợp đồng TypeSafe)."""

from datetime import date

import httpx
import pytest

from lvda import db, llm_keys
from lvda.rag import decision, engineer, graph, m0, understand
from lvda.rag.generate import question_checks

SECRET = "jev_test_" + "k" * 24 + "u1x9"


class FakeJev:
    """Trả lời từng câu hỏi theo `want` {tên: (giá trị, p)}; câu không có trong want thì chọn lựa chọn đầu với p thấp."""

    def __init__(self, want: dict):
        self.want = want
        self.bodies: list[dict] = []

    def __call__(self, url, headers, json, **kw):
        self.bodies.append(json)
        answers = {}
        for name, q in json["questions"].items():
            v, p = self.want.get(name, (None, 0.3))
            if q["type"] == "noul":
                answers[name] = {"type": "noul", "noul": (p if v else 1 - p) if v is not None else 0.5}
                continue
            crit = list(q["criteria"])
            v = v if v in crit else crit[0]
            rest = [c for c in crit if c != v]
            probs = {v: p, **{c: round((1 - p) / max(len(rest), 1), 4) for c in rest}}
            if isinstance(self.want.get(name + "_probs"), dict):
                probs = self.want[name + "_probs"]
            answers[name] = {"type": "choice", "choice": v, "confidence": p, "probabilities": probs}
        return httpx.Response(200, json={"model": "jev-1.14.0", "answers": answers,
                                         "usage": {"input_tokens": 500, "output_tokens": 9}})


@pytest.fixture
def jev(monkeypatch):
    monkeypatch.setattr(llm_keys, "jev_key", lambda database_id=None: SECRET)
    decision._cache.clear()

    def use(want: dict) -> FakeJev:
        f = FakeJev(want)
        monkeypatch.setattr(httpx, "post", f)
        return f
    yield use
    decision._cache.clear()


def test_one_request_many_typed_questions(jev):
    f = jev({"shape": ("compare", 0.94), "names": (False, 0.9)})
    r = understand.read(1, "so sánh doanh thu 2 tháng gần nhất", None, need_label=True, kind=None,
                        labels={"data": "số liệu", "why": "nguyên nhân"})
    assert len(f.bodies) == 1
    qs = f.bodies[0]["questions"]
    assert {"label", "shape", "time", "entity", "measure", "names", "metric"} <= set(qs)
    assert qs["names"]["type"] == "noul" and qs["shape"]["type"] == "choice"
    assert understand.val(r, "shape") == "compare" and understand.val(r, "names") is False
    assert understand.val(r, "time") is None  # p thấp: coi như không có, bước sau tự dò


def test_no_key_no_reading(monkeypatch):
    monkeypatch.setattr(llm_keys, "jev_key", lambda database_id=None: None)
    assert understand.read(1, "doanh thu", None, need_label=True, kind=None, labels={"data": "x"}) is None


def test_two_latest_months_become_each_month():
    anchor = date(2018, 8, 29)
    t = m0.parse_time(m0.normalize("so sánh doanh thu 2 tháng gần nhất")[1], anchor)
    assert t["main"]["window"] == "rolling"
    reading = {"fields": {"time": {"value": "each_of_last_n", "p": 0.92, "ranked": []},
                          "shape": {"value": "compare", "p": 0.95, "ranked": []}}}
    new = understand.reshape_time(t, reading, anchor)
    assert new["main"]["label"] == "tháng 8/2018" and new["compare"]["label"] == "tháng 7/2018"
    # "30 ngày qua" gộp một khoảng thì giữ nguyên
    t2 = m0.parse_time(m0.normalize("doanh thu 3 tháng qua")[1], anchor)
    assert understand.reshape_time(t2, {"fields": {"time": {"value": "window_total", "p": 0.9, "ranked": []}}}, anchor) is None
    trend = understand.reshape_time(t2, {"fields": {"time": {"value": "each_of_last_n", "p": 0.9, "ranked": []},
                                                    "shape": {"value": "trend", "p": 0.9, "ranked": []}}}, anchor)
    assert trend["main"]["split"] == "month" and trend["main"]["start"] == "2018-06-01" and trend["main"]["end"] == "2018-09-01"
    # "doanh thu 2 tháng gần đây như nào": thời gian "gộp" chưa chắc mà dạng câu là so sánh → từng tháng
    vague = {"fields": {"time": {"value": "window_total", "p": 0.71, "ranked": []},
                        "shape": {"value": "compare", "p": 0.59, "ranked": []}}}
    new2 = understand.reshape_time(t, vague, anchor)
    assert new2["main"]["label"] == "tháng 8/2018" and new2["compare"]["label"] == "tháng 7/2018"
    # chưa chắc nhưng dạng câu là một con số → giữ khoảng gộp
    single = {"fields": {"time": {"value": "window_total", "p": 0.71, "ranked": []},
                         "shape": {"value": "single", "p": 0.7, "ranked": []}}}
    assert understand.reshape_time(t, single, anchor) is None


def test_reading_drives_question_checks():
    sql = "SELECT c.customer_id, count(*) AS n FROM mart.fct_orders o JOIN mart.dim_customers c ON c.customer_id = o.customer_id GROUP BY c.customer_id"
    # câu không khớp mẫu regex nào, nhưng phiếu nói nhóm theo sản phẩm → Q01
    r = {"fields": {"entity": {"value": "product", "p": 0.91, "ranked": []}}}
    assert any(f["rule"] == "Q01" for f in question_checks("thu gi duoc ua chuong", sql, [], r))
    assert not any(f["rule"] == "Q01" for f in question_checks("thu gi duoc ua chuong", sql, []))
    # phiếu chắc chắn không nhóm theo đối tượng nào → bỏ qua mẫu regex
    none = {"fields": {"entity": {"value": "none", "p": 0.9, "ranked": []}}}
    assert not any(f["rule"] == "Q01" for f in question_checks("san pham nao", sql, [], none))
    v10 = [{"rule": "V10", "severity": "medium", "message_vi": "Trả về cột nhạy cảm."}]
    asked = {"fields": {"names": {"value": True, "p": 0.93, "ranked": []}}}
    assert question_checks("khach mua nhieu nhat", sql, v10, asked)[0]["severity"] == "medium"
    assert question_checks("khach mua nhieu nhat", sql, v10)[0]["severity"] == "high"


def test_ambiguous_measure():
    def r(probs):
        return {"fields": {"shape": {"value": "rank", "p": 0.9, "ranked": []},
                           "measure": {"value": probs[0][0], "p": probs[0][1], "ranked": probs}}}
    assert understand.ambiguous_measure(r([("quantity", 0.48), ("money", 0.42), ("count", 0.1)])) == ["quantity", "money"]
    assert understand.ambiguous_measure(r([("money", 0.85), ("quantity", 0.1)])) is None


def test_engineer_uses_reading_when_no_exact_name():
    r = {"fields": {"table": {"value": "mart.fct_orders", "p": 0.9, "ranked": []},
                    "column": {"value": "mart.fct_orders.delivered_at", "p": 0.88, "ranked": []},
                    "direction": {"value": "upstream", "p": 0.9, "ranked": []}}}
    ans = engineer.schema(1, "bảng đơn hàng có những gì", None, r)
    assert ans["text"].startswith("mart.fct_orders") and "gần nhất" not in ans["text"]
    lin = engineer.lineage(1, "ngày giao hàng đến từ đâu", None, None, r)
    assert "raw.orders.order_delivered_customer_date" in lin["text"] + " ".join(lin.get("points") or [])
    down = {"fields": {**r["fields"], "direction": {"value": "downstream", "p": 0.9, "ranked": []}}}
    assert "ảnh hưởng" in engineer.lineage(1, "ngày giao hàng mà bỏ đi thì sao", None, None, down)["text"]


def test_graph_compare_two_months(jev, runs):
    jev({"time": ("each_of_last_n", 0.93), "shape": ("compare", 0.95), "metric": ("gmv", 0.9)})
    run = graph.ask(1, None, "so sánh doanh thu 2 tháng gần nhất", no_cache=True)
    runs.append(run["id"])
    assert run["status"] == "answered"
    a = run["answer"]
    assert a.get("compare") and "So với tháng" in a["text"]
    assert any("xét từng kỳ" in x for x in a["assumptions"])
    steps = [s["step"] for s in run["usage"]["steps"]]
    assert steps[0].startswith("U phiếu hiểu") and run["usage"]["llm_calls"] == 0


def test_graph_asks_back_when_measure_is_ambiguous(jev, runs):
    jev({"label": ("data", 0.95), "shape": ("rank", 0.92), "entity": ("product", 0.9), "measure": ("quantity", 0.48),
         "measure_probs": {"quantity": 0.48, "money": 0.42, "count": 0.06, "none": 0.04}, "metric": ("__none__", 0.85)})
    run = graph.ask(1, None, "khách hàng hay mua cái gì", no_cache=True)
    runs.append(run["id"])
    assert run["status"] == "refused" and [o["question"] for o in run["answer"]["options"]] == [
        "khách hàng hay mua cái gì (tính theo số lượng hàng)", "khách hàng hay mua cái gì (tính theo giá trị tiền)"]


def test_engineer_asks_back_instead_of_guessing():
    ans = engineer.schema(1, "cái bảng lưu mấy thứ liên quan tới tiền ấy", None)
    assert ans["text"].startswith("Mình chưa nhận ra") and "gần nhất" not in ans["text"]
    assert ans["suggestions"] and all(s for s in ans["suggestions"])
    assert engineer.lineage(1, "cái đó lấy từ đâu ra", None)["text"].startswith("Mình chưa nhận ra")


def test_freshness_fallback_understands_english():
    a = engineer.quality(1, "data hiện tại update đến ngày bao nhiêu", None)
    assert a and a["text"].startswith("Dữ liệu từ")
    assert engineer.quality(1, "when was the data last updated", None)["text"].startswith("Dữ liệu từ")


def test_empty_result_is_not_a_normal_answer():
    from lvda.rag import execute

    null = {"columns": ["total"], "rows": [[None]]}
    assert execute.is_empty(null) and execute.is_empty({"columns": ["x"], "rows": []})
    assert not execute.is_empty({"columns": ["total"], "rows": [[0]]})
    a = execute.answer_adhoc(null, "", {"src.sales_agg_order_line_monthly": "01/10/2026"})
    assert a["text"].startswith("Không có dữ liệu") and "sales_agg_order_line_monthly mới có dữ liệu tới 01/10/2026" in a["text"]


def test_ambiguous_measure_any_shape():
    r = {"fields": {"shape": {"value": "single", "p": 0.9, "ranked": []},
                    "measure": {"value": "quantity", "p": 0.46, "ranked": [("quantity", 0.46), ("rows", 0.4), ("money", 0.1)]}}}
    assert understand.ambiguous_measure(r) == ["quantity", "rows"]


def test_stale_aggregate_is_dropped(monkeypatch):
    from lvda.catalog import catalog_for
    from lvda.rag import retrieve

    cat = catalog_for(1)
    agg, fct = "src.sales_agg_order_line_monthly", "src.sales_fct_order_line"
    assert retrieve.is_agg(agg) and not retrieve.is_agg(fct)
    monkeypatch.setattr(retrieve, "latest", lambda c, t: date(2018, 6, 1) if t == agg else date(2018, 9, 1))
    sl = {"tables": [{"table": agg}, {"table": fct}]}
    assert set(retrieve.stale_aggregates(sl, cat, "2018-08-01")) == {agg}
    assert retrieve.stale_aggregates(sl, cat, "2018-05-01") == {}


def test_quantity_question_needs_quantity_column():
    r = {"fields": {"measure": {"value": "quantity", "p": 0.95, "ranked": []}}}
    bad = "SELECT sum(t.record_count) AS n FROM src.sales_agg_order_line_monthly t"
    good = "SELECT sum(l.quantity) AS n FROM src.sales_fct_order_line l"
    assert any(f["rule"] == "Q02" for f in question_checks("so hang da ban", bad, [], r))
    assert not any(f["rule"] == "Q02" for f in question_checks("so hang da ban", good, [], r))
    assert not any(f["rule"] == "Q02" for f in question_checks("so hang da ban", bad, []))  # không có phiếu: không đoán


def test_correction_turn_merges_with_previous_question():
    from lvda.rag import turn

    prev = {"question": "tháng vừa rồi doanh thu bao nhiêu"}
    assert turn.correction("tôi hỏi tăng bao nhiêu mà", prev) == "tháng vừa rồi doanh thu bao nhiêu, tăng bao nhiêu"
    assert turn.correction("không phải, theo bang", prev) == "tháng vừa rồi doanh thu bao nhiêu, theo bang"
    assert turn.correction("tôi hỏi tháng vừa rồi doanh thu tăng bao nhiêu cơ mà", prev) == "tháng vừa rồi doanh thu tăng bao nhiêu"
    assert turn.correction("doanh thu tháng 3", prev) is None
    assert turn.correction("tôi hỏi tăng bao nhiêu mà", None) is None


def test_change_question_gets_previous_period(runs):
    run = graph.ask(1, None, "doanh thu gộp tháng 7/2018 tăng bao nhiêu", no_cache=True)
    runs.append(run["id"])
    assert run["status"] == "answered" and run["final_verdict"] == "green"
    assert "So với tháng 6/2018" in run["answer"]["text"] and ("tăng" in run["answer"]["text"] or "giảm" in run["answer"]["text"])
    r2 = graph.ask(1, None, "tôi hỏi giảm bao nhiêu mà", prev_run_id=run["id"], no_cache=True)
    runs.append(r2["id"])
    assert r2["question"] == "tôi hỏi giảm bao nhiêu mà" and r2["status"] == "answered" and "So với" in r2["answer"]["text"]


@pytest.mark.real_jev_key
def test_shared_key_used_when_database_has_none(monkeypatch):
    from lvda import llm_keys as lk

    monkeypatch.setattr(decision, "jev_probe", lambda key: None)
    before = db.fetch_one("SELECT key_enc, key_hint, updated_by FROM app.shared_keys WHERE kind = 'jev'")
    own = db.fetch_one("SELECT key_enc, key_hint, updated_by FROM app.jev_keys WHERE database_id = 1")
    try:
        db.execute("DELETE FROM app.jev_keys WHERE database_id = 1")
        lk.jev_save(1, SECRET, None, shared=True)
        assert lk.jev_key(1) == SECRET and lk.jev_key(987654) == SECRET  # database chưa cắm khóa vẫn dùng được
        d = lk.jev_describe(1)
        assert d["current"] is None and d["shared"]["key_hint"] == "…u1x9" and SECRET not in str(d)
        assert SECRET not in db.fetch_one("SELECT key_enc FROM app.shared_keys WHERE kind = 'jev'")["key_enc"]
    finally:
        db.execute("DELETE FROM app.shared_keys WHERE kind = 'jev'")
        if before:
            db.execute("INSERT INTO app.shared_keys (kind, key_enc, key_hint, updated_by) VALUES ('jev', %s, %s, %s)",
                       (before["key_enc"], before["key_hint"], before["updated_by"]))
        if own:
            db.execute("INSERT INTO app.jev_keys (database_id, key_enc, key_hint, updated_by) VALUES (1, %s, %s, %s)",
                       (own["key_enc"], own["key_hint"], own["updated_by"]))
        lk._clear_all()


def _measure_state(ranked, question_ascii, prev=None, followup="none"):
    reading = {"fields": {"shape": {"value": "single", "p": 0.9, "ranked": []},
                          "measure": {"value": ranked[0][0], "p": ranked[0][1], "ranked": ranked}}}
    return {"clarify_time": None, "cache": {}, "flags": [], "followup": {"mode": followup}, "lexicon_hits": [],
            "reading": reading, "ctx": {"metric_id": None, "prev": prev}, "question_ascii": question_ascii}


def test_measure_clarify_skips_follow_ups_and_row_counts():
    qm = [("quantity", 0.48), ("money", 0.42)]
    assert graph.after_m1(_measure_state(qm, "khach hay mua gi")) == "clarify_measure"
    # câu nối tiếp: giữ cách đo của lượt trước, không hỏi lại
    assert graph.after_m1(_measure_state(qm, "theo mien thi sao", prev={"id": "qa_1"})) == "m2"
    assert graph.after_m1(_measure_state(qm, "theo mien thi sao", followup="slot_delta")) == "m2"
    # “số dòng dữ liệu” chỉ khi câu nói “số hàng/bao nhiêu dòng”; “cửa hàng” không tính
    cr = [("count", 0.46), ("rows", 0.4)]
    assert graph.after_m1(_measure_state(cr, "phan bo cac cua hang theo mien")) == "m2"
    assert graph.after_m1(_measure_state(cr, "bang don co bao nhieu dong")) == "clarify_measure"


def test_measure_clarify_buttons_send_a_full_question():
    st = _measure_state([("quantity", 0.48), ("money", 0.42)], "khach hay mua gi")
    st["question_raw"] = "khách hay mua gì?"
    ans = graph.n_clarify_measure(st)["outcome"]["answer"]
    assert [o["label"] for o in ans["options"]] == ["Số lượng hàng", "Giá trị tiền"]
    assert ans["options"][0]["question"] == "khách hay mua gì (tính theo số lượng hàng)"
    assert "suggestions" not in ans


def test_period_from_basis_is_not_reanchored():
    # log 17/12: câu hỏi tiếp giữ kỳ “62 ngày tới 26/09/2026” của lượt trước, M6 không được tính lại theo bảng khác
    from lvda.rag.graph import _reanchor

    st = {"time_ctx": {"main": {"label": "62 ngày tới 26/09/2026", "rel": {"kind": "rolling", "grain": "month", "n": 2}},
                       "anchor": "2026-12-17"}, "flags": ["time_from_basis"]}
    assert _reanchor(st, {"tables": []}, None, "src_43.sales_fct_order") == (None, None)
