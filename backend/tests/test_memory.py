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


@pytest.fixture
def no_llm(monkeypatch):
    def boom(*a, **kw):
        raise GatewayUnavailable("test")
    monkeypatch.setattr(memory, "_ask_llm", boom)
    monkeypatch.setattr(memory, "_vec", lambda key, text: None)
    monkeypatch.setattr(memory.conversations, "get_summary", lambda cid: None)


def test_explicit_turn_reference():
    assert memory.explicit_turn("quay lai cau dau, theo so don thi sao", 5) == 1
    assert memory.explicit_turn("o luot 3 thi sao", 5) == 3
    assert memory.explicit_turn("cau truoc sai roi", 5) == 5
    assert memory.explicit_turn("doanh thu nam 2018", 5) is None


def test_self_contained_question_is_new_without_llm():
    assert memory.self_contained(1, "doanh thu gộp năm 2017 là bao nhiêu")
    assert not memory.self_contained(1, "bang đó thì sao")
    assert not memory.self_contained(1, "theo số đơn thì sao")


def test_entity_in_older_turn_beats_recency(no_llm):
    cands = memory.candidates(1, "boleto chiếm bao nhiêu", CARDS)
    assert cands[0]["no"] == 1 and "boleto" in " ".join(cands[0]["why"])


def test_resolve_without_llm_links_follow_up_to_best_candidate(no_llm, monkeypatch):
    monkeypatch.setattr(memory, "cards", lambda db, cid: CARDS)
    r = memory.resolve(1, "c_x", "vậy SP thì sao")
    assert r["relation"] == "refine" and r["turn"] == 2 and r["source"] == "score"
    assert memory.resolve(1, "c_x", "doanh thu gộp năm 2017 là bao nhiêu")["relation"] == "new"


def test_llm_target_outside_candidates_is_not_trusted(monkeypatch):
    monkeypatch.setattr(memory, "cards", lambda db, cid: CARDS)
    monkeypatch.setattr(memory, "_vec", lambda key, text: None)
    monkeypatch.setattr(memory.conversations, "get_summary", lambda cid: None)
    monkeypatch.setattr(memory, "_ask_llm", lambda *a: SimpleNamespace(data=memory._Ref(target=9, relation="refine", confidence=0.9)))
    r = memory.resolve(1, "c_x", "bang nào trên 10%")
    assert r["turn"] in (1, 2) and r["confidence"] <= 0.5


def test_low_confidence_with_close_candidates_asks_back(monkeypatch):
    monkeypatch.setattr(memory, "cards", lambda db, cid: CARDS)
    monkeypatch.setattr(memory, "_vec", lambda key, text: None)
    monkeypatch.setattr(memory.conversations, "get_summary", lambda cid: None)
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
    monkeypatch.setattr(memory, "resolve", lambda db, cid, q: {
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
    monkeypatch.setattr(memory, "resolve", lambda db, cid, q: {
        "relation": "meta", "run_id": "qa_2", "turn": 2, "confidence": 0.9, "source": "llm", "question": "doanh thu 2 tháng mới nhất",
        "others": [{"turn": 3, "run_id": "qa_3", "question": "doanh thu năm 2025"}]})
    monkeypatch.setattr(memory, "meta_answer", lambda db, cid, q, ref: {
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

    def fake_resolve(database_id, cid, question):
        seen["db"] = llm_keys.current_db.get()
        return {"relation": "new", "run_id": None, "choices": [{"turn": 1, "run_id": "qa_x", "question": "q"}]}

    monkeypatch.setattr(memory, "resolve", fake_resolve)
    monkeypatch.setattr(conversations, "exists", lambda *a: True)
    # luồng mới (như một request mới của máy chủ): ContextVar chưa được đặt
    contextvars.Context().run(pipeline.answer_question, 42, None, "theo miền thì sao", persist=False, conversation_id="c_x")
    assert seen["db"] == 42


def test_question_with_measure_and_split_is_new_and_chi_phi_is_not_a_cue():
    """“chi phí của từng miền chia theo loại chi phí”: đủ nghĩa, không kế thừa kỳ của lượt trước. Trước đây “chi” (chỉ) ở đầu
    câu khớp nhầm “chi phí” nên mọi câu bắt đầu bằng “chi phí” bị coi là câu nối tiếp."""
    assert not memory.FOLLOW.search(memory._ascii("chi phí của từng miền chia theo loại chi phí"))
    assert memory.FOLLOW.search(memory._ascii("chỉ sp thôi"))
    assert memory.SPLIT_WORDS.search("chi phi cua tung mien") and memory.MEASURE_WORDS.search("chi phi cua tung mien")
