"""Tín hiệu JEV thay luật bắt chữ: JEV đủ chắc thì theo JEV, không có JEV thì luật cũ chạy như trước."""

from lvda.rag import cues, execute, memory, resultops


def _fake(monkeypatch, fields):
    monkeypatch.setattr(cues, "read", lambda text: {k: {"value": v, "p": 0.95, "ranked": []} for k, v in fields.items()})


def test_only_registered_question_is_read(monkeypatch):
    from lvda.rag import decision

    calls = []
    monkeypatch.setattr(decision, "jev_available", lambda: True)
    monkeypatch.setattr(decision, "jev_ask", lambda state, qs, timeout=5.0: calls.append(state) or {"answers": {}})
    cues.begin(1, None, "doanh thu thang 3")
    cues.read("doanh thu thang 3")
    cues.read("câu cũ của lượt trước")  # m0.analyze chạy trên câu khác: không tốn lượt gọi
    assert len(calls) == 1


def test_no_jev_falls_back_to_rules(monkeypatch):
    monkeypatch.setattr(cues, "read", lambda text: None)
    assert cues.get("bang đó thì sao", "relation") is None
    assert memory.cued("bang đó thì sao")  # luật từ nối vẫn chạy


def test_jev_relation_decides_followup(monkeypatch):
    # câu không dấu, không có từ nối quen thuộc, nhưng JEV đọc là hỏi tiếp
    _fake(monkeypatch, {"relation": "refine"})
    assert memory.cued("xet rieng mien bac")
    _fake(monkeypatch, {"relation": "new"})
    assert not memory.cued("thế doanh thu năm 2018")  # có “thế” nhưng JEV chắc là câu mới


def test_jev_ask_drives_result_ops(monkeypatch):
    prev = {"status": "answered", "question": "doanh thu theo bang", "metric_id": "gmv",
            "answer": {"columns": [{"key": "customer_state", "label": "Bang", "kind": "dimension"},
                                   {"key": "gmv", "label": "Doanh thu gộp", "kind": "measure", "format": "currency"}]},
            "result": {"columns": ["customer_state", "gmv"], "rows": [["SP", 100.0], ["RJ", 50.0], ["MG", 20.0]]},
            "interpretation": {"dimension": "customer_state"}}
    monkeypatch.setattr(resultops, "_changes_scope", lambda *a: False)
    _fake(monkeypatch, {"ask": "bottom"})
    op = resultops.detect(1, "chỗ nào kém nhứt", prev)  # gõ sai chính tả: luật “thấp nhất” không bắt được
    assert op and op["op"] == "extreme" and op["low"]


def test_named_group_leads_the_answer():
    r = {"columns": ["area", "revenue"], "rows": [["Miền Nam", 36.0], ["Miền Bắc", 33.0], ["Miền Trung", 30.0]]}
    t = execute.answer_adhoc(r, "mien bac chiem bao nhieu", labels={"area": "Miền", "revenue": "Doanh thu"})["text"]
    assert t.startswith("Miền Bắc") and "2/3" in t
