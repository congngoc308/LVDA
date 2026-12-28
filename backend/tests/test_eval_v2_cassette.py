"""LLM/JEV cassette: record outputs by request fingerprint, replay them offline with a strict miss policy."""

import sys
from pathlib import Path

import pytest
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness import capture, cassette  # noqa: E402
from lvda.rag import decision, gateway  # noqa: E402


class Out(BaseModel):
    answer: str


@pytest.fixture
def fake(monkeypatch):
    calls = []

    def chat_json(self, role, task, user, schema, *, system=gateway.SYSTEM, max_tokens=900, temperature=0.0):
        calls.append(user)
        if user == "boom":
            raise gateway.GatewayUnavailable("503 everywhere")
        return gateway.GatewayResult(schema(answer=f"A:{user}"), "{}", "gemini", "gemini-3.1-flash-lite", 10, 5, 0.0, 12)

    def jev_post(key, state, questions, timeout=4.0):
        calls.append(("jev", state))
        return {"answers": {"pick": {"choice": "data"}}, "tokens": 3, "cost_usd": 0.0}

    monkeypatch.setattr(gateway.ModelGateway, "chat_json", chat_json)
    monkeypatch.setattr(decision, "_jev_post", jev_post)
    cassette.uninstall()
    yield calls
    cassette.uninstall()


def test_record_then_replay_offline(fake, tmp_path):
    path = tmp_path / "cassette.jsonl"
    cassette.install("record", record_path=path)
    gw = gateway.ModelGateway()
    tok = cassette.CONV.set(("item-1", 0))
    assert gw.chat_json("fast", "v1_understand", "q1", Out, system="S").data.answer == "A:q1"
    with pytest.raises(gateway.GatewayUnavailable):
        gw.chat_json("fast", "generate_sql", "boom", Out)
    assert decision._jev_post("k", "state", {"pick": {}})["answers"]["pick"]["choice"] == "data"
    cassette.CONV.reset(tok)
    assert cassette.stats()["recorded"] == 3 and len(fake) == 3
    cassette.uninstall()

    cassette.install("replay", replay_path=path)
    fake.clear()
    tc = capture.TurnCapture()
    ttok, ctok = capture.TURN.set(tc), cassette.CONV.set(("item-1", 0))
    r = gw.chat_json("fast", "v1_understand", "q1", Out, system="S")
    assert r.data.answer == "A:q1" and r.model == "gemini-3.1-flash-lite"
    with pytest.raises(gateway.GatewayUnavailable):  # the recorded failure is replayed
        gw.chat_json("fast", "generate_sql", "boom", Out)
    assert decision._jev_post("k", "state", {"pick": {}})["answers"]["pick"]["choice"] == "data"
    with pytest.raises(gateway.GatewayUnavailable):  # another prompt: strict miss, no network
        gw.chat_json("fast", "v1_understand", "q2", Out, system="S")
    with pytest.raises(decision.JevError):
        decision._jev_post("k", "other state", {"pick": {}})
    capture.TURN.reset(ttok)
    cassette.CONV.reset(ctok)
    assert fake == [] and tc.replay_misses == ["llm:v1_understand", "jev"]
    st = cassette.stats()
    assert st["hits"] == 3 and st["misses"] == 2
    assert gw.available("fast")


def test_fingerprint_covers_prompt_schema_and_settings():
    base = cassette.llm_fp("t", "fast", "u", Out, "s", 700, 0.0)
    assert base == cassette.llm_fp("t", "fast", "u", Out, "s", 700, 0.0)
    assert base != cassette.llm_fp("t", "fast", "u2", Out, "s", 700, 0.0)
    assert base != cassette.llm_fp("t", "fast", "u", Out, "s2", 700, 0.0)
    assert base != cassette.llm_fp("t", "strong", "u", Out, "s", 700, 0.0)
    assert base != cassette.llm_fp("t", "fast", "u", Out, "s", 900, 0.0)


def test_occurrences_replay_in_order_per_conversation():
    e = [{"fp": "f", "conv": ["a", 0], "n": 1}, {"fp": "f", "conv": ["a", 0], "n": 2}, {"fp": "f", "conv": ["b", 1], "n": 3}]
    idx = cassette.Index(e)
    assert [idx.take("f", ("a", 0))["n"] for _ in range(3)] == [1, 2, 2]
    assert idx.take("f", ("b", 1))["n"] == 3 and idx.take("f", ("c", 0))["n"] == 1
    assert idx.take("g", ("a", 0)) is None and idx.misses == 1


def test_loose_replay_serves_the_same_task_in_order():
    e = [{"fp": "f1", "conv": ["a", 0], "task": "generate_sql", "n": 1}, {"fp": "f2", "conv": ["a", 0], "task": "generate_sql", "n": 2}]
    strict, loose = cassette.Index(e), cassette.Index(e, loose=True)
    assert strict.take("changed", ("a", 0), "generate_sql") is None
    assert loose.take("changed", ("a", 0), "generate_sql")["n"] == 1 and loose.take("changed2", ("a", 0), "generate_sql")["n"] == 2
    assert loose.loose_hits == 2 and loose.take("x", ("a", 0), "v1_understand") is None
