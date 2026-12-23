"""Gateway changes made for eval v2: UI + env key pooling, another key of the same model on 429, model pinning."""

import httpx
import pytest
from pydantic import BaseModel

from lvda import config, llm_keys
from lvda.rag import gateway


class _Out(BaseModel):
    ok: bool


@pytest.fixture
def gw(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaFAKEKEYA0000000000000000000000000,AIzaFAKEKEYB0000000000000000000000000")
    monkeypatch.setattr(config, "LLM_FAST_CHAIN", "gemini:gemini-3.1-flash-lite,gemini:gemini-3.5-flash-lite")
    monkeypatch.setattr(config, "LLM_HEDGE_S", 0)
    monkeypatch.setattr(llm_keys, "active", lambda: None)
    g = gateway.ModelGateway()
    monkeypatch.setattr(g, "_load_state", lambda provider, key: None)
    return g


def _fake(monkeypatch, plan):
    """plan(key, model) -> status code; records (key, model) of every request."""
    calls = []

    def post(url, timeout=None, headers=None, json=None):
        key = headers["Authorization"].split()[-1]
        calls.append((key[-30:-25], json["model"]))
        code = plan(key, json["model"])
        req = httpx.Request("POST", url)
        if code == 200:
            return httpx.Response(200, request=req, json={"choices": [{"message": {"content": '{"ok": true}'}}],
                                                          "usage": {"prompt_tokens": 3, "completion_tokens": 2}})
        return httpx.Response(code, request=req, headers={"retry-after": "30"}, text="rate limited")

    monkeypatch.setattr(gateway.httpx, "post", post)
    return calls


def test_env_keys_are_pooled(gw, monkeypatch):
    assert len(gateway._keys("gemini")) == 2
    ui = llm_keys.LlmKey("gemini", "gemini-3.1-flash-lite", "AIzaFAKEKEYUI000000000000000000000000")
    monkeypatch.setattr(llm_keys, "active", lambda: ui)
    keys = gateway._keys("gemini")
    assert keys[0] == ui.key and len(keys) == 3


def test_429_tries_another_key_of_the_same_model(gw, monkeypatch):
    calls = _fake(monkeypatch, lambda key, model: 429 if "KEYA" in key else 200)
    gw._rr["gemini"] = 0  # key A (rate-limited) is picked first
    r = gw.chat_json("fast", "t", "q", _Out)
    assert r.model == "gemini-3.1-flash-lite"  # no fallback to the stronger model
    assert [m for _, m in calls] == ["gemini-3.1-flash-lite"] * 2 and calls[0][0] != calls[1][0]


def test_pin_restricts_the_chain_and_refuses_unknown_models(gw, monkeypatch):
    calls = _fake(monkeypatch, lambda key, model: 200)
    with gateway.pin("gemini:gemini-3.5-flash-lite"):
        assert gateway._chain("fast") == [("gemini", "gemini-3.5-flash-lite")]
        assert gw.chat_json("fast", "t", "q", _Out).model == "gemini-3.5-flash-lite"
    with gateway.pin("gemini:gemini-9-ultra"), pytest.raises(gateway.GatewayUnavailable):
        gw.chat_json("fast", "t", "q", _Out)
    assert gateway._chain("fast")[0] == ("gemini", "gemini-3.1-flash-lite")
    assert all(m != "gemini-9-ultra" for _, m in calls)


def test_pinned_model_does_not_fall_back(gw, monkeypatch):
    _fake(monkeypatch, lambda key, model: 429)
    monkeypatch.setenv("LVDA_LLM_PIN", "gemini:gemini-3.1-flash-lite")
    with pytest.raises(gateway.GatewayUnavailable):
        gw.chat_json("fast", "t", "q", _Out)
