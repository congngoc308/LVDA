"""Khóa API LLM cắm từ giao diện: mã hóa khi lưu, không trả ra API, chỉ dùng cho database của nó."""

import json

import pytest
from fastapi.testclient import TestClient

from lvda import db, llm_keys
from lvda.main import app
from lvda.rag import gateway

client = TestClient(app)
SECRET = "gsk_test_" + "x" * 30 + "9z8y"


def login(email: str) -> dict:
    tok = client.post("/api/auth/login", json={"email": email, "password": "lvda1234"}).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def no_network(monkeypatch):
    calls = []
    # danh sách model nhà cung cấp trả về cho khóa (không gọi mạng)
    models = {"groq": {"llama-3.3-70b-versatile", "openai/gpt-oss-120b", "llama-3.1-8b-instant", "whisper-large-v3"},
              "deepseek": {"deepseek-chat", "deepseek-reasoner"}}
    monkeypatch.setattr(llm_keys, "_fetch_models", lambda p, k: calls.append((p, k)) or set(models.get(p, set())))
    llm_keys._ensure_columns()
    # giữ lại khóa thật người dùng đã cắm cho database 1, test xong trả lại
    saved = db.fetch_one("SELECT * FROM app.llm_keys WHERE database_id = 1")
    yield calls
    llm_keys.remove(1)
    if saved:
        saved["models"] = db.jsonb(saved.get("models"))
        db.execute("""INSERT INTO app.llm_keys (database_id, provider, model, models, key_enc, key_hint, updated_by, updated_at)
                      VALUES (%(database_id)s, %(provider)s, %(model)s, %(models)s, %(key_enc)s, %(key_hint)s, %(updated_by)s,
                              %(updated_at)s)""", saved)
        llm_keys._invalidate(1)


def test_key_is_encrypted_and_never_returned(no_network):
    eng = login("engineer@lvda.dev")
    r = client.put("/api/db/1/settings/llm-key", headers=eng,
                   json={"provider": "groq", "model": "llama-3.3-70b-versatile", "api_key": SECRET})
    assert r.status_code == 200 and SECRET not in r.text
    assert r.json()["current"]["key_hint"] == "…9z8y"
    row = db.fetch_one("SELECT key_enc FROM app.llm_keys WHERE database_id = 1")
    assert SECRET not in row["key_enc"]
    assert SECRET not in client.get("/api/db/1/settings/llm-key", headers=eng).text
    audit = db.fetch_all("SELECT detail FROM app.audit_events WHERE action = 'settings.llm_key' ORDER BY id DESC LIMIT 1")
    assert SECRET not in json.dumps(audit, default=str)
    # đổi model không cần dán lại khóa
    assert client.put("/api/db/1/settings/llm-key", headers=eng, json={"provider": "groq", "model": "openai/gpt-oss-120b"}).status_code == 200
    assert llm_keys.get(1).key == SECRET and "openai/gpt-oss-120b" in llm_keys.get(1).models


def test_rejects_bad_input(no_network):
    eng = login("engineer@lvda.dev")
    assert client.put("/api/db/1/settings/llm-key", headers=eng, json={"provider": "evil", "model": "m", "api_key": SECRET}).status_code == 422
    assert client.put("/api/db/1/settings/llm-key", headers=eng, json={"provider": "groq", "model": "m", "api_key": "short key"}).status_code == 422
    assert client.put("/api/db/1/settings/llm-key", headers=eng, json={"provider": "groq", "model": "m"}).status_code == 422  # chưa có khóa


def test_key_only_used_for_its_database(no_network):
    eng = login("engineer@lvda.dev")
    client.put("/api/db/1/settings/llm-key", headers=eng, json={"provider": "deepseek", "model": "deepseek-chat", "api_key": SECRET})
    tok = llm_keys.current_db.set(1)
    try:
        assert gateway._keys("deepseek") == [SECRET] and gateway._chain("fast")[0] == ("deepseek", "deepseek-chat")
    finally:
        llm_keys.current_db.reset(tok)
    tok = llm_keys.current_db.set(2)
    try:
        assert SECRET not in gateway._keys("deepseek")
    finally:
        llm_keys.current_db.reset(tok)


def test_key_reaches_graph_worker_threads(no_network, monkeypatch):
    from lvda.rag import graph

    llm_keys.save(1, "groq", "llama-3.3-70b-versatile", SECRET, None)
    seen = []

    def fake(st, cat, role, repair=None):
        seen.append(llm_keys.active())
        return {"sql": "SELECT COUNT(*) AS n FROM mart.fct_orders o", "assumptions": [], "problems": [],
                "usage": {"tokens": 0, "cost_usd": 0, "retries": 0, "provider": "fake", "model": "fake", "prompt": "", "raw": ""}}

    monkeypatch.setattr(graph, "generate", fake)
    graph.ask(1, None, "có bao nhiêu người bán có trên 10 đơn năm 2017", persist=False, no_cache=True)
    assert seen and all(k is not None and k.key == SECRET for k in seen)


def test_key_alone_finds_provider_and_ranks_models_weak_first(no_network):
    eng = login("engineer@lvda.dev")
    key = "gsk_" + "A1b2C3d4" * 6
    r = client.put("/api/db/1/settings/llm-key", headers=eng, json={"api_key": key})
    assert r.status_code == 200 and key not in r.text
    k = llm_keys.get(1)
    assert k.provider == "groq" and k.models[0] == "llama-3.1-8b-instant"  # yếu trước, hết hạn mức mới lên model mạnh
    assert k.models[-1] in ("llama-3.3-70b-versatile", "openai/gpt-oss-120b") and "whisper-large-v3" not in k.models
    # chỉ hỏi đúng nhà cung cấp của khóa, không đem khóa đi thử ở nơi khác
    assert {p for p, _ in no_network} == {"groq"}


def test_unknown_key_format_asks_for_provider(no_network):
    eng = login("engineer@lvda.dev")
    r = client.put("/api/db/1/settings/llm-key", headers=eng, json={"api_key": "weird-format-key-0123456789"})
    assert r.status_code == 422 and "nhà cung cấp" in r.json()["detail"]
    assert no_network == []  # không gửi khóa đi đâu cả


def test_gateway_switches_model_when_quota_runs_out(monkeypatch):
    import httpx
    from pydantic import BaseModel

    class Out(BaseModel):
        ok: bool

    key = llm_keys.LlmKey("groq", "big-model", "gsk_" + "z" * 48, ("big-model", "small-model"))
    monkeypatch.setattr(llm_keys, "active", lambda: key)
    monkeypatch.setattr(gateway.config, "LLM_FAST_CHAIN", "")
    sent = []

    def fake_post(url, **kw):
        sent.append(kw["json"]["model"])
        if kw["json"]["model"] == "big-model":
            return httpx.Response(429, text='{"error": "quota exceeded: requests per day"}', request=httpx.Request("POST", url))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}], "usage": {}},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(gateway.httpx, "post", fake_post)
    gw = gateway.ModelGateway()
    r = gw.chat_json("fast", "t", "x", Out)
    assert r.model == "small-model" and sent == ["big-model", "small-model"]
    st = gw.model_states("groq", key.key, list(key.models))
    assert st["current"] == "small-model" and st["models"][0]["state"] == "skipped"
    assert "ngày" in st["models"][0]["reason"]
    # lần sau không thử lại model đã hết hạn mức trong ngày
    sent.clear()
    gw.chat_json("fast", "t", "x", Out)
    assert sent == ["small-model"]
    # danh sách model bị loại được lưu: khởi động lại (gateway mới) vẫn không thử lại model đã hết, tới mốc đặt lại ngày
    sent.clear()
    gateway.ModelGateway().chat_json("fast", "t", "x", Out)
    assert sent == ["small-model"]
    row = db.fetch_one("SELECT extract(epoch FROM until) AS u FROM app.llm_model_state WHERE key_hash = %s AND model = 'big-model'",
                       (gateway._key_hash(key.key),))
    assert row and abs(float(row["u"]) - gateway.next_reset("groq")) < 5


def test_gateway_moves_on_at_once_when_model_is_overloaded(monkeypatch):
    """503 với khóa duy nhất: không còn khóa khác để thử lại cùng model, sang model kế tiếp ngay; model quá tải chỉ nghỉ ngắn
    (cầu dao mở lần đầu BUSY_BASE_S, không phải vài phút)."""
    import httpx
    from pydantic import BaseModel

    class Out(BaseModel):
        ok: bool

    key = llm_keys.LlmKey("groq", "big-model", "gsk_" + "w" * 48, ("big-model", "small-model"))
    monkeypatch.setattr(llm_keys, "active", lambda: key)
    monkeypatch.setattr(gateway.config, "LLM_FAST_CHAIN", "")
    sent = []

    def fake_post(url, **kw):
        sent.append(kw["json"]["model"])
        if kw["json"]["model"] == "big-model":
            return httpx.Response(503, text="overloaded", request=httpx.Request("POST", url))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}], "usage": {}},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(gateway.httpx, "post", fake_post)
    gw = gateway.ModelGateway()
    assert gw.chat_json("fast", "t", "x", Out).model == "small-model" and sent == ["big-model", "small-model"]
    st = gw.model_states("groq", key.key, list(key.models))["models"][0]
    assert st["state"] == "skipped" and st["until"] - __import__("time").time() <= gateway.BUSY_BASE_S + 1
    # quá tải không lưu như hết hạn mức ngày
    assert not db.fetch_one("SELECT 1 FROM app.llm_model_state WHERE key_hash = %s", (gateway._key_hash(key.key),))


def test_daily_reset_is_midnight_pacific_for_gemini():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    pt = ZoneInfo("America/Los_Angeles")
    now = datetime(2026, 12, 14, 23, 30, tzinfo=pt).timestamp()
    assert datetime.fromtimestamp(gateway.next_reset("gemini", now), pt) == datetime(2026, 12, 15, 0, 0, tzinfo=pt)


@pytest.fixture(autouse=True)
def _clean_model_state():
    yield
    import contextlib

    with contextlib.suppress(Exception):
        db.execute("DELETE FROM app.llm_model_state WHERE model IN ('big-model', 'small-model') RETURNING model")


def test_viewer_cannot_manage_keys():
    viewer = login("analyst@lvda.dev")
    r = client.put("/api/db/1/settings/llm-key", headers=viewer, json={"provider": "groq", "model": "m", "api_key": SECRET})
    assert r.status_code == 403


def test_questions_need_a_real_llm(monkeypatch):
    """Không còn LLM mô phỏng: chưa có khóa thì không hỏi được, dán SQL để kiểm vẫn được."""
    monkeypatch.setattr(llm_keys, "status", lambda db_id: {"ready": False})
    eng = login("engineer@lvda.dev")
    r = client.post("/api/db/1/ask", headers=eng, json={"question": "Doanh thu gộp năm 2017"})
    assert r.status_code == 409 and "API key" in r.json()["detail"]
    r = client.post("/api/db/1/ask", headers=eng, json={"question": "SELECT COUNT(*) FROM mart.fct_orders o"})
    assert r.status_code == 200 and r.json()["status"] == "checked"
    db.execute("DELETE FROM app.qa_runs WHERE id = %s", (r.json()["id"],))


def test_models_are_used_weakest_first_and_gemini_only_allowed():
    """Gemini chỉ dùng ba model trả lời ổn định, theo thứ tự yếu trước; nhà cung cấp khác: mọi model, yếu trước."""
    old = llm_keys.LlmKey("gemini", "gemini-3.1-pro-preview", "k",
                          ("gemini-3.1-pro-preview", "gemini-3.8-flash", "gemini-3-flash-preview", "gemini-3.5-flash-lite",
                           "gemini-3.1-flash-lite"))
    k = llm_keys._ordered(old)
    assert k.models == ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3-flash-preview")
    assert k.model == "gemini-3.1-flash-lite"
    groq = llm_keys.order_models("groq", ["llama-3.1-8b-instant", "llama-3.3-70b-versatile"])
    assert groq == list(reversed(llm_keys.rank_models("groq", ["llama-3.1-8b-instant", "llama-3.3-70b-versatile"])))


def test_flash_lite_models_are_kept_and_invalid_argument_drops_reasoning():
    """Lỗi đã gặp: danh sách bị cắt ở 12 model nên mất các bản flash-lite (model duy nhất còn hạn mức ở gói miễn phí); và Gemini
    báo “invalid argument” chung chung khi model không nhận reasoning_effort."""
    ids = [f"gemini-3.{i}-flash" for i in range(10)] + [f"gemini-pro-{i}" for i in range(6)] + ["gemini-3.5-flash-lite"]
    assert "gemini-3.5-flash-lite" in llm_keys.rank_models("gemini", ids)[:llm_keys.MAX_MODELS]
    payload = {"model": "m", "reasoning_effort": "none"}
    assert gateway._adapt(payload, '{"error": {"message": "Request contains an invalid argument."}}') and "reasoning_effort" not in payload
