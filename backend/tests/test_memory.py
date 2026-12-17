"""Bộ nhớ hội thoại: câu mới nói về lượt nào, hỏi lại khi không chắc, và bộ nhớ lấy theo đúng lượt được nhắc."""

from types import SimpleNamespace

import pytest

from lvda.rag import memory
from lvda.rag.gateway import GatewayUnavailable


def _card(no, question, *, metric_id=None, metric=None, time=None, dim=None, entities=(), rows=2, headline="x"):
    return {"no": no, "id": f"qa_{no}", "question": question, "status": "answered", "kind": "data", "metric_id": metric_id,
            "metric": metric, "time": time, "dimension": dim, "filters": [], "headline": headline, "rows": rows,
            "has_number": True, "verdict": "green", "entities": list(entities)}


CARDS = [
    _card(1, "doanh thu gộp theo loại thanh toán năm 2018", metric_id="gmv", metric="Doanh thu gộp", time="năm 2018",
          dim="Loại thanh toán", entities=["credit_card", "boleto", "voucher", "debit_card", "năm 2018"]),
    _card(2, "tỉ lệ giao trễ theo bang năm 2018", metric_id="late_delivery_rate", metric="Tỉ lệ giao trễ", time="năm 2018",
          dim="Bang", entities=["MT", "PA", "SP", "RJ", "năm 2018"]),
]


def _boom(*a, **kw):
    raise GatewayUnavailable("test")


@pytest.fixture
def offline(monkeypatch):
    """Không DB, không JEV: trạng thái hội thoại rỗng, JEV không chắc phạm vi (False), embedding tắt."""
    monkeypatch.setattr(memory, "_vec", lambda key, text: None)
    monkeypatch.setattr(memory.conversations, "get_summary", lambda cid: None)
    monkeypatch.setattr(memory.conversations, "get_state", lambda cid: {"constraints": [], "analysis": None})
    monkeypatch.setattr(memory, "_jev_scope", lambda q: False)


@pytest.fixture
def no_llm(monkeypatch, offline):
    monkeypatch.setattr(memory, "_ask_llm", _boom)


def _jev(monkeypatch, table):
    """JEV giả: quan hệ đọc được cho từng câu (câu không có trong bảng: JEV chưa chắc)."""
    monkeypatch.setattr(memory, "_jev_relation", lambda q: table.get(q))


def test_jev_sure_new_question_skips_llm(no_llm, monkeypatch):
    """JEV chắc là câu mới, không ràng buộc nào đang áp, câu không đặt phạm vi: câu mới, không gọi LLM (không bắt chữ)."""
    monkeypatch.setattr(memory, "cards", lambda db, cid: CARDS)
    _jev(monkeypatch, {"doanh thu gộp năm 2017 là bao nhiêu": "new"})
    r = memory.resolve(1, "c_x", "doanh thu gộp năm 2017 là bao nhiêu")
    assert r["relation"] == "new" and r["source"] == "jev"


def test_jev_unsure_asks_llm_and_llm_may_pick_any_existing_turn(offline, monkeypatch):
    """JEV chưa chắc thì hỏi LLM; LLM chọn được cả lượt ngoài danh sách ứng viên (“quay lại câu đầu”) miễn lượt đó có thật."""
    cs = [_card(i, f"câu {i}", metric_id="gmv") for i in range(1, 8)]
    monkeypatch.setattr(memory, "cards", lambda db, cid: cs)
    _jev(monkeypatch, {})
    monkeypatch.setattr(memory, "_ask_llm", lambda *a: SimpleNamespace(data=memory._Ref(
        target=1, relation="refine", confidence=0.9, turn_label="data", time="keep")))
    r = memory.resolve(1, "c_x", "quay lai cau dau, theo so don thi sao")
    assert r["turn"] == 1 and r["confidence"] == 0.9 and r["time_change"] == "keep"
    assert r["turn_label"] == {"label": "data", "p": 0.9}


def test_llm_turn_label_outside_label_set_is_dropped(offline, monkeypatch):
    monkeypatch.setattr(memory, "cards", lambda db, cid: CARDS)
    _jev(monkeypatch, {})
    monkeypatch.setattr(memory, "_ask_llm", lambda *a: SimpleNamespace(data=memory._Ref(
        target=2, relation="refine", confidence=0.9, turn_label="bịa")))
    assert "turn_label" not in memory.resolve(1, "c_x", "theo số đơn thì sao")


def test_entity_in_older_turn_beats_recency(no_llm):
    cands = memory.candidates(1, "boleto chiếm bao nhiêu", CARDS)
    assert cands[0]["no"] == 1 and "boleto" in " ".join(cands[0]["why"])


def test_resolve_without_llm_links_follow_up_to_best_candidate(no_llm, monkeypatch):
    """Mất LLM: JEV chắc là câu nối tiếp thì nối với ứng viên điểm cao nhất (SP có trong kết quả lượt 2); không thì câu mới."""
    monkeypatch.setattr(memory, "cards", lambda db, cid: CARDS)
    _jev(monkeypatch, {"vậy SP thì sao": "refine"})
    r = memory.resolve(1, "c_x", "vậy SP thì sao")
    assert r["relation"] == "refine" and r["turn"] == 2 and r["source"] == "score"
    assert memory.resolve(1, "c_x", "doanh thu gộp năm 2017 là bao nhiêu")["relation"] == "new"


def test_llm_target_that_does_not_exist_is_not_trusted(offline, monkeypatch):
    monkeypatch.setattr(memory, "cards", lambda db, cid: CARDS)
    _jev(monkeypatch, {})
    monkeypatch.setattr(memory, "_ask_llm", lambda *a: SimpleNamespace(data=memory._Ref(target=9, relation="refine", confidence=0.9)))
    r = memory.resolve(1, "c_x", "bang nào trên 10%")
    assert r["turn"] in (1, 2) and r["confidence"] <= 0.5


def test_low_confidence_with_close_candidates_asks_back(offline, monkeypatch):
    monkeypatch.setattr(memory, "cards", lambda db, cid: CARDS)
    _jev(monkeypatch, {})
    monkeypatch.setattr(memory, "_ask_llm", lambda *a: SimpleNamespace(data=memory._Ref(target=2, relation="about_result", confidence=0.3)))
    r = memory.resolve(1, "c_x", "cái đó cao nhất là bao nhiêu")
    assert r.get("choices") and {c["turn"] for c in r["choices"]} == {1, 2}
    ans = memory.ask_back("cái đó cao nhất là bao nhiêu", r)
    assert ans["choices"][-1]["run_id"] == "none" and ans["choices"][0]["label"].startswith("Lượt 2")


def test_memory_comes_from_the_referenced_turn():
    row = {"interpretation": {"memory": {"metric_id": "gmv", "time_label": "năm 2018", "dimension": "payment_type"}}}
    assert memory.memory_of(row)["dimension"] == "payment_type"
    assert memory.memory_of({"interpretation": {}}) is None


def test_context_text_keeps_old_turns_as_one_line_each():
    cs = [_card(i, f"câu {i}", metric="Doanh thu gộp", time=f"tháng {i}/2018") for i in range(1, 10)]
    txt = memory._context_text(cs, {"text": "Người dùng xem doanh thu 2018", "upto": 3, "constraints": ["chỉ xét SP"]})
    assert "Tóm tắt các lượt đầu (tới lượt 3)" in txt and "chỉ xét SP" in txt
    assert "#1 câu 1" in txt and txt.index("Các lượt cũ") < txt.index("Các lượt gần nhất")


def _fake_ask(calls):
    def ask(db, uid, question, **kw):
        calls.append((question, kw))
        return {"id": "qa_x", "question": kw.get("shown") or question, "status": "answered", "answer": {"text": "ok"},
                "interpretation": {"understood_as": question if kw.get("shown") else None}, "conversation_id": kw.get("conversation_id")}
    return ask


def test_follow_up_on_adhoc_turn_runs_the_rewritten_question(monkeypatch):
    """Lượt đích là câu ad-hoc (không có chỉ số chuẩn để kế thừa theo luật): chạy câu đã viết lại đầy đủ ý."""
    from lvda.agent import pipeline
    from lvda.rag import graph

    calls = []
    monkeypatch.setattr(graph, "ask", _fake_ask(calls))
    from lvda import conversations
    monkeypatch.setattr(conversations, "exists", lambda db, cid: True)
    monkeypatch.setattr(memory, "resolve", lambda db, cid, q, cs=None: {
        "relation": "refine", "run_id": "qa_1", "turn": 1, "confidence": 0.9, "source": "llm", "question": "tỷ lệ X tháng 1/2026",
        "target_metric": None, "standalone": "tỷ lệ X theo từng tháng"})
    monkeypatch.setattr(memory, "maybe_compact", lambda db, cid: None)
    pipeline.answer_question(1, None, "thế các kỳ còn lại thì sao", conversation_id="c_x", persist=False)
    q, kw = calls[-1]
    assert q == "tỷ lệ X theo từng tháng" and kw["shown"] == "thế các kỳ còn lại thì sao" and kw["context_run_id"] is None


def test_challenge_explains_then_reruns_the_wrong_turn(monkeypatch):
    from lvda import conversations
    from lvda.agent import pipeline
    from lvda.rag import graph

    calls = []
    monkeypatch.setattr(graph, "ask", _fake_ask(calls))
    monkeypatch.setattr(conversations, "exists", lambda db, cid: True)
    monkeypatch.setattr(memory, "maybe_compact", lambda db, cid: None)
    monkeypatch.setattr(memory, "resolve", lambda db, cid, q, cs=None: {
        "relation": "meta", "run_id": "qa_2", "turn": 2, "confidence": 0.9, "source": "llm", "question": "doanh thu 2 tháng mới nhất",
        "others": [{"turn": 3, "run_id": "qa_3", "question": "doanh thu năm 2025"}]})
    monkeypatch.setattr(memory, "meta_answer", lambda db, cid, q, ref, all_cards=None: {
        "explanation": "Lượt 2 trả lời sai: đã kết luận thiếu dữ liệu trong khi lượt 3 tìm thấy bảng có doanh thu.",
        "rerun_question": "doanh thu 2 tháng mới nhất có dữ liệu", "wrong_turn": 2, "wrong_run_id": "qa_2"})
    pipeline.answer_question(1, None, "sao lúc trước bạn bảo không có dữ liệu doanh thu?", conversation_id="c_x", persist=False)
    q, kw = calls[-1]
    assert q == "doanh thu 2 tháng mới nhất có dữ liệu" and kw["preface"].startswith("Lượt 2 trả lời sai")


def test_relative_time_detection_for_reanchoring():
    from lvda.rag.graph import _relative

    assert _relative({"question_ascii": "doanh thu 2 thang gan day"}, {"window": "calendar"})
    assert _relative({"question_ascii": "doanh thu 2 thang moi nhat trong data"}, {"window": "calendar"})
    assert _relative({"question_ascii": "doanh thu"}, {"window": "rolling"})
    assert not _relative({"question_ascii": "doanh thu thang 1/2026"}, {"window": "calendar"})


def test_pipeline_binds_llm_key_before_memory(monkeypatch):
    """Lỗi đã gặp: bộ nhớ hội thoại chạy trước khi cắm khóa LLM của database, nên trên máy chủ mọi lời gọi LLM của nó báo
    không có khóa và câu nối tiếp không được viết lại. Bộ nhớ phải thấy đúng database ngay ở lượt đầu của luồng mới."""
    import contextvars

    from lvda import conversations, llm_keys
    from lvda.agent import pipeline

    seen = {}

    def fake_resolve(database_id, cid, question, cs=None):
        seen["db"] = llm_keys.current_db.get()
        return {"relation": "new", "run_id": None, "choices": [{"turn": 1, "run_id": "qa_x", "question": "q"}]}

    monkeypatch.setattr(memory, "resolve", fake_resolve)
    monkeypatch.setattr(conversations, "exists", lambda *a: True)
    # luồng mới (như một request mới của máy chủ): ContextVar chưa được đặt
    contextvars.Context().run(pipeline.answer_question, 42, None, "theo miền thì sao", persist=False, conversation_id="c_x")
    assert seen["db"] == 42


def test_analysis_sheet_keeps_structured_state_of_an_answered_turn():
    """Phiếu phân tích (Write ngoài context): số đo, bảng nguồn, kỳ và gốc của kỳ, giả định; lượt không có số thì không mở phiếu."""
    run = {"id": "qa_1", "status": "answered", "question": "số đơn theo tỉnh", "final_sql":
           "SELECT c.province, count(*) FROM src_42.sales_fct_order o JOIN src_42.crm_dim_customer c ON c.id = o.customer_id GROUP BY 1",
           "interpretation": {"time": {"label": "năm 2026", "start": "2026-01-01", "end": "2027-01-01"}, "flags": ["time_from_basis"]},
           "answer": {"assumptions": ["Tỉnh lấy theo địa chỉ khách hàng"]}, "result": {"columns": ["province", "count"], "rows": [["HN", 3]]}}
    a = memory.analysis_of(run, 3)
    assert a["turn"] == 3 and a["tables"] == ["src_42.sales_fct_order", "src_42.crm_dim_customer"]
    assert a["time"]["origin"] == "kế thừa lượt trước" and a["assumptions"] == ["Tỉnh lấy theo địa chỉ khách hàng"]
    assert memory.analysis_of({**run, "status": "replied"}, 4) is None
