"""Gateway resilience: same-model retry with another key on 5xx / timeout, per-(key, model) circuit breaker, half-open probe.

No network: httpx.post is replaced by a fake transport; no database: the persisted model state is stubbed out."""

import contextvars
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from pydantic import BaseModel

from lvda import config, llm_keys, obs
from lvda.rag import gateway

KEYS = {c: f"AIzaFAKEKEY{c}" + "0" * 25 for c in "ABC"}
CHAIN = ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3-flash-preview"]
M1, M2, M3 = CHAIN


class _Out(BaseModel):
    ok: bool


@pytest.fixture
def gw(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", ",".join(KEYS.values()))
    monkeypatch.delenv("LVDA_LLM_PIN", raising=False)
    monkeypatch.setattr(config, "LLM_FAST_CHAIN", ",".join(f"gemini:{m}" for m in CHAIN))
    monkeypatch.setattr(config, "LLM_HEDGE_S", 0)
    monkeypatch.setattr(config, "LLM_TIMEOUT_S", 12.0)
    monkeypatch.setattr(llm_keys, "active", lambda: None)
    sleeps: list[float] = []
    monkeypatch.setattr(gateway, "_sleep", sleeps.append)
    g = gateway.ModelGateway()
    monkeypatch.setattr(g, "_load_state", lambda provider, key: None)
    monkeypatch.setattr(g, "_save_state", lambda *a: None)
    g._rr["gemini"] = 0  # key A first
    g.sleeps = sleeps
    return g


def _transport(monkeypatch, plan):
    """plan(key letter, model) -> 200 | status | (status, headers) | (status, headers, text) | exception to raise.
    Returns the list of (key letter, model, read timeout) of every request."""
    calls, lock = [], threading.Lock()

    def post(url, timeout=None, headers=None, json=None):
        letter = headers["Authorization"].split()[-1][11]
        with lock:
            calls.append((letter, json["model"], timeout.read))
        out = plan(letter, json["model"])
        req = httpx.Request("POST", url)
        if isinstance(out, Exception):
            raise out
        code, hdrs, text = (*out, {}, "overloaded")[:3] if isinstance(out, tuple) else (out, {}, "overloaded")
        if not isinstance(text, str):
            text = "overloaded"
        if code == 200:
            return httpx.Response(200, request=req, json={"choices": [{"message": {"content": '{"ok": true}'}}],
                                                          "usage": {"prompt_tokens": 3, "completion_tokens": 2}})
        return httpx.Response(code, request=req, headers=hdrs, text=text)

    monkeypatch.setattr(gateway.httpx, "post", post)
    return calls


def _q(g, letter, model):
    return g._quotas.get(g._qkey("gemini", KEYS[letter], model))


def _cooling(g, letter, model) -> float:
    q = _q(g, letter, model)
    return max(q.blocked_until - time.time(), 0.0) if q else 0.0


def _in_turn(fn, budget_s=30.0):
    """Run fn inside a turn (obs.begin) in an isolated context; returns (result or exception, spans of kind llm)."""
    def run():
        obs.begin("test", "q", budget_s=budget_s)
        try:
            out = fn()
        except Exception as e:  # noqa: BLE001 - returned to the test
            out = e
        return out, [s for s in obs.current()["spans"] if s["kind"] == "llm"]

    return contextvars.copy_context().run(run)


def _cool_all(g, seconds: dict[tuple[str, str], float]):
    """Open the breaker of the given (key letter, model) pairs for the given seconds."""
    now = time.time()
    for (letter, model), s in seconds.items():
        q = g._quotas.setdefault(g._qkey("gemini", KEYS[letter], model), gateway._Quota(0, 0))
        q.blocked_until, q.breaker, q.fails, q.opened_at = now + s, True, 1, time.perf_counter()
        g._reasons[g._qkey("gemini", KEYS[letter], model)] = "đang quá tải"


def _timeout():
    return httpx.ReadTimeout("timed out", request=httpx.Request("POST", "https://x"))


def test_chain_order_weakest_first(gw):
    assert gateway._chain("fast") == [("gemini", m) for m in CHAIN]


def test_503_retries_the_same_model_with_another_key(gw, monkeypatch):
    calls = _transport(monkeypatch, lambda k, m: 503 if k == "A" else 200)
    res, spans = _in_turn(lambda: gw.chat_json("fast", "t", "q", _Out))
    assert res.model == M1  # no fallback to the stronger model
    assert [(k, m) for k, m, _ in calls] == [("A", M1), ("B", M1)]
    assert len(gw.sleeps) == 1 and gateway.RETRY_BACKOFF_S[0] <= gw.sleeps[0] <= gateway.RETRY_BACKOFF_S[1]
    # every attempt is a span with provider, model, key hash, attempt number and error
    assert [(s["model"], s["attempt"], s.get("error")) for s in spans] == [(M1, 1, "503"), (M1, 2, None)]
    assert spans[0]["key"] != spans[1]["key"] and all(s["provider"] == "gemini" for s in spans)
    assert spans[1]["backoff_ms"] >= 300
    # key A rests briefly, not for minutes; key B is untouched
    assert 0 < _cooling(gw, "A", M1) <= gateway.BUSY_BASE_S and _q(gw, "A", M1).fails == 1
    assert _cooling(gw, "B", M1) == 0


def test_timeout_retries_the_same_model_with_another_key(gw, monkeypatch):
    calls = _transport(monkeypatch, lambda k, m: _timeout() if k == "A" else 200)
    res = gw.chat_json("fast", "t", "q", _Out)
    assert res.model == M1 and [(k, m) for k, m, _ in calls] == [("A", M1), ("B", M1)]
    assert 0.9 * gateway.SLOW_BASE_S - 1 <= _cooling(gw, "A", M1) <= gateway.SLOW_BASE_S
    assert gw._reasons[gw._qkey("gemini", KEYS["A"], M1)] == "phản hồi quá chậm"


def test_network_error_retries_the_same_model_with_another_key(gw, monkeypatch):
    err = httpx.ConnectError("refused", request=httpx.Request("POST", "https://x"))
    calls = _transport(monkeypatch, lambda k, m: err if k == "A" else 200)
    assert gw.chat_json("fast", "t", "q", _Out).model == M1 and [m for _, m, _ in calls] == [M1, M1]


def test_retry_after_is_honoured_and_capped(gw, monkeypatch):
    _transport(monkeypatch, lambda k, m: (503, {"retry-after": "1.5"}) if k == "A" else 200)
    assert gw.chat_json("fast", "t", "q", _Out).model == M1 and gw.sleeps == [1.5]
    # a long Retry-After is capped for the wait inside the turn but lengthens the rest of that (key, model)
    g2 = gateway.ModelGateway()
    monkeypatch.setattr(g2, "_load_state", lambda provider, key: None)
    g2._rr["gemini"] = 0
    gw.sleeps.clear()
    _transport(monkeypatch, lambda k, m: (503, {"retry-after": "120"}) if k == "A" else 200)
    assert g2.chat_json("fast", "t", "q", _Out).model == M1 and gw.sleeps == [gateway.RETRY_AFTER_MAX_S]
    assert 118 <= _cooling(g2, "A", M1) <= gateway.BUSY_SECONDS


def test_same_model_is_retried_once_then_the_next_model_in_order(gw, monkeypatch):
    calls = _transport(monkeypatch, lambda k, m: 503 if m == M1 else 200)
    res = gw.chat_json("fast", "t", "q", _Out)
    assert res.model == M2  # next model in the configured order, never the strongest first
    assert [m for _, m, _ in calls] == [M1, M1, M2] and calls[0][0] != calls[1][0]
    assert len(gw.sleeps) == 1  # one backoff for the one same-model retry; the next model is called at once


def test_no_same_model_retry_while_a_hedged_call_is_running(gw, monkeypatch):
    """The slow first call is hedged to the next model; when it then times out, the hedged call answers: no third call."""
    gate = threading.Event()

    def plan(k, m):
        if m == M1:
            gate.wait(2)
            return _timeout()
        time.sleep(0.2)
        return 200

    calls = _transport(monkeypatch, plan)
    with gateway.hedge(0.05):
        t = threading.Timer(0.1, gate.set)
        t.start()
        res = gw.chat_json("fast", "t", "q", _Out)
    assert res.model == M2 and [m for _, m, _ in calls] == [M1, M2] and gw.sleeps == []


def test_burst_of_503s_across_threads_rests_every_pair_only_briefly(gw, monkeypatch):
    """Six concurrent conversations, every gemini-3.1-flash-lite request fails at once with 503: each (key, model) pair
    counts the burst once and rests ≈20 s (the old gateway benched all of them for 180 s); the calls fall back to the next
    model; once the short rest is over the weakest model is used again."""
    n = 6
    sent_together, tripped_together = threading.Barrier(n, timeout=10), threading.Barrier(n, timeout=10)
    first_wave = threading.Semaphore(n)
    trip = gw._trip

    def trip_then_wait(*a, **kw):
        out = trip(*a, **kw)
        tripped_together.wait()  # every first-wave failure is recorded before any conversation picks its retry
        return out

    monkeypatch.setattr(gw, "_trip", trip_then_wait)

    def plan(k, m):
        if m != M1:
            return 200
        assert first_wave.acquire(blocking=False), "no second wave: every M1 pair is resting when the retries are picked"
        sent_together.wait()  # all six requests are in flight before any of them fails
        return 503

    calls = _transport(monkeypatch, plan)
    with ThreadPoolExecutor(n) as ex:
        results = list(ex.map(lambda _: contextvars.copy_context().run(gw.chat_json, "fast", "t", "q", _Out), range(n)))
    assert [r.model for r in results] == [M2] * n
    assert sum(1 for _, m, _ in calls if m == M1) == n
    for letter in "ABC":
        assert _q(gw, letter, M1).fails == 1  # two failures of the same burst on this pair count once
        assert 0 < _cooling(gw, letter, M1) <= gateway.BUSY_BASE_S
    # the short rest ends: the weakest model serves again and its breaker closes
    for letter in "ABC":
        _q(gw, letter, M1).blocked_until = time.time() - 1
    monkeypatch.setattr(gw, "_trip", trip)
    calls2 = _transport(monkeypatch, lambda k, m: 200)
    assert gw.chat_json("fast", "t", "q", _Out).model == M1 and [m for _, m, _ in calls2] == [M1]


def test_a_burst_counts_once_but_a_later_failure_escalates(gw):
    t0 = time.perf_counter()
    gw._trip("gemini", KEYS["A"], M1, False, t0)
    gw._trip("gemini", KEYS["A"], M1, False, t0)  # sent before the breaker opened: same burst
    assert _q(gw, "A", M1).fails == 1
    gw._trip("gemini", KEYS["A"], M1, False, time.perf_counter())  # sent after it opened (a probe): escalates
    q = _q(gw, "A", M1)
    assert q.fails == 2 and 2 * gateway.BUSY_BASE_S * 0.9 - 1 <= _cooling(gw, "A", M1) <= 2 * gateway.BUSY_BASE_S
    for _ in range(10):
        gw._trip("gemini", KEYS["A"], M1, False, time.perf_counter())
    assert _cooling(gw, "A", M1) <= gateway.BUSY_SECONDS  # capped
    for _ in range(10):
        gw._trip("gemini", KEYS["B"], M1, True, time.perf_counter())
    assert gateway.BUSY_SECONDS < _cooling(gw, "B", M1) <= gateway.SLOW_SECONDS


def test_every_pair_resting_probes_the_one_that_reopens_first(gw, monkeypatch):
    """No pair is available: instead of failing without a call, probe (half-open) the pair whose rest ends soonest.
    A pair excluded for the day is never probed, even when its exclusion ends sooner."""
    _cool_all(gw, {(k, m): 100 + 10 * i + j for i, m in enumerate(CHAIN) for j, k in enumerate("ABC")})
    _cool_all(gw, {("B", M2): 40})
    gw._exclude_today("gemini", KEYS["C"], M1, "hết hạn mức trong ngày")
    _q(gw, "C", M1).blocked_until = time.time() + 5  # ends sooner, but a daily exclusion
    calls = _transport(monkeypatch, lambda k, m: 200)
    res, spans = _in_turn(lambda: gw.chat_json("fast", "t", "q", _Out))
    assert res.model == M2 and [(k, m) for k, m, _ in calls] == [("B", M2)]
    assert spans[0]["probe"] is True and spans[0]["attempt"] == 1 and "error" not in spans[0]
    assert _q(gw, "B", M2).fails == 0 and _cooling(gw, "B", M2) == 0  # success closes the breaker
    assert gw.model_states("gemini", KEYS["B"], CHAIN)["current"] == M2


def test_a_per_minute_quota_rest_can_be_probed(gw, monkeypatch):
    """Every pair rests and the soonest to reopen is a per-minute 429 rest (the minute window rolls): probe it once; a
    success lifts that rest. Measured in gw-1224: the remaining 'every model resting' turns all came with a 429 on all six
    (key, model) pairs within the last minute (concurrent eval processes sharing the keys)."""
    _cool_all(gw, {(k, m): 100 for m in CHAIN for k in "ABC"})
    gw._block("gemini", KEYS["C"], 30, M1, "hết hạn mức theo phút")
    calls = _transport(monkeypatch, lambda k, m: 200)
    res, spans = _in_turn(lambda: gw.chat_json("fast", "t", "q", _Out))
    assert res.model == M1 and [(k, m) for k, m, _ in calls] == [("C", M1)] and spans[0]["probe"] is True
    assert _cooling(gw, "C", M1) == 0
    # a probe that gets 429 again: the 429 path rests the pair as before, then the gateway is unavailable
    gw2 = gateway.ModelGateway()
    monkeypatch.setattr(gw2, "_load_state", lambda provider, key: None)
    for k in "ABC":
        for m in CHAIN:
            gw2._block("gemini", KEYS[k], 60 if (k, m) != ("A", M2) else 10, m, "hết hạn mức theo phút")
    calls = _transport(monkeypatch, lambda k, m: (429, {"retry-after": "30"}, "rate limited"))
    with pytest.raises(gateway.GatewayUnavailable):
        gw2.chat_json("fast", "t", "q", _Out)
    assert [(k, m) for k, m, _ in calls] == [("A", M2)] and 28 <= _cooling(gw2, "A", M2) <= 30


def test_probe_ties_go_to_the_weakest_model(gw, monkeypatch):
    _cool_all(gw, {(k, m): 60 for m in CHAIN for k in "ABC"})
    for q in gw._quotas.values():
        q.blocked_until = 2_000_000_000.0  # exactly equal ends
    calls = _transport(monkeypatch, lambda k, m: 200)
    assert gw.chat_json("fast", "t", "q", _Out).model == M1 and calls[0][1] == M1


def test_failed_probe_escalates_and_then_the_gateway_is_unavailable(gw, monkeypatch):
    _cool_all(gw, {(k, m): 30 + 10 * j for m in CHAIN for j, k in enumerate("ABC")})
    calls = _transport(monkeypatch, lambda k, m: 503)
    res, spans = _in_turn(lambda: gw.chat_json("fast", "t", "q", _Out))
    assert isinstance(res, gateway.GatewayUnavailable)
    assert len(calls) == 1 and len(spans) == 1 and spans[0]["error"] == "503" and spans[0]["probe"] is True
    k, m, _ = calls[0]
    assert (k, m) == ("A", M1) and _q(gw, k, m).fails == 2  # one probe per call; its failure lengthens the rest


def test_success_resets_the_breaker(gw, monkeypatch):
    for _ in range(3):
        gw._trip("gemini", KEYS["A"], M1, False, time.perf_counter())
    assert _q(gw, "A", M1).fails == 3
    _q(gw, "A", M1).blocked_until = time.time() - 1  # the rest is over: half-open
    _transport(monkeypatch, lambda k, m: 200)
    assert gw.chat_json("fast", "t", "q", _Out).model == M1
    q = _q(gw, "A", M1)
    assert q.fails == 0 and not q.breaker
    gw._rr["gemini"] = 0
    _transport(monkeypatch, lambda k, m: 503 if k == "A" else 200)
    gw.chat_json("fast", "t", "q", _Out)
    assert _cooling(gw, "A", M1) <= gateway.BUSY_BASE_S  # back to the short first rest


def test_429_path_is_unchanged(gw, monkeypatch):
    calls = _transport(monkeypatch, lambda k, m: (429, {"retry-after": "30"}, "rate limited") if k == "A" else 200)
    assert gw.chat_json("fast", "t", "q", _Out).model == M1
    assert [(k, m) for k, m, _ in calls] == [("A", M1), ("B", M1)] and gw.sleeps == []  # other key at once, no backoff
    q = _q(gw, "A", M1)
    assert not q.breaker and q.fails == 0 and 28 <= _cooling(gw, "A", M1) <= 30
    assert gw._reasons[gw._qkey("gemini", KEYS["A"], M1)] == "hết hạn mức theo phút"


def test_daily_quota_exclusion_is_kept_and_never_probed(gw, monkeypatch):
    calls = _transport(monkeypatch, lambda k, m: (429, {}, "quota exceeded: requests per day"))
    with pytest.raises(gateway.GatewayUnavailable):
        gw.chat_json("fast", "t", "q", _Out)
    # 429 on each key of each model in order (other key first, then the next model), no backoff
    assert [m for _, m, _ in calls] == [M1] * 3 + [M2] * 3 + [M3] * 3 and gw.sleeps == []
    for k in "ABC":
        for m in CHAIN:
            assert _cooling(gw, k, m) > 3600 and not _q(gw, k, m).breaker
            assert abs(_q(gw, k, m).blocked_until - gateway.next_reset("gemini")) < 5
    calls.clear()
    with pytest.raises(gateway.GatewayUnavailable):
        gw.chat_json("fast", "t", "q", _Out)
    assert calls == []  # every model is out for the day: nothing to probe


def test_no_retry_or_probe_past_the_turn_budget(gw, monkeypatch):
    calls = _transport(monkeypatch, lambda k, m: 503 if m == M1 else 200)
    res, _ = _in_turn(lambda: gw.chat_json("fast", "t", "q", _Out), budget_s=gateway.RETRY_MIN_S + 0.2)
    # not enough budget for backoff + another try of the same model: straight to the next model, as before
    assert res.model == M2 and [m for _, m, _ in calls] == [M1, M2] and gw.sleeps == []
    # a Retry-After that would eat the rest of the budget: no retry either
    gw2 = gateway.ModelGateway()
    monkeypatch.setattr(gw2, "_load_state", lambda provider, key: None)
    gw2._rr["gemini"] = 0
    calls = _transport(monkeypatch, lambda k, m: (503, {"retry-after": "2"}) if m == M1 else 200)
    res, _ = _in_turn(lambda: gw2.chat_json("fast", "t", "q", _Out), budget_s=gateway.RETRY_MIN_S + 1.0)
    assert res.model == M2 and [m for _, m, _ in calls] == [M1, M2] and gw.sleeps == []
    # every pair resting and too little budget for a probe: unavailable without a call
    _cool_all(gw, {(k, m): 30 for m in CHAIN for k in "ABC"})
    calls = _transport(monkeypatch, lambda k, m: 200)
    res, spans = _in_turn(lambda: gw.chat_json("fast", "t", "q", _Out), budget_s=gateway.RETRY_MIN_S - 1)
    assert isinstance(res, gateway.GatewayUnavailable) and calls == [] and spans == []


def test_retry_timeout_is_cut_to_the_remaining_budget(gw, monkeypatch):
    calls = _transport(monkeypatch, lambda k, m: 503 if k == "A" else 200)
    res, _ = _in_turn(lambda: gw.chat_json("fast", "t", "q", _Out), budget_s=8.0)
    assert res.model == M1 and len(calls) == 2
    assert calls[0][2] <= 8.0 and calls[1][2] <= 8.0 - gw.sleeps[0]


def test_hedge_override_is_per_call(gw, monkeypatch):
    def plan(k, m):
        if m == M1:
            time.sleep(0.5)
        return 200

    calls = _transport(monkeypatch, plan)
    with gateway.hedge(0.05):
        assert gw.chat_json("fast", "t", "q", _Out).model == M2
    assert [m for _, m, _ in calls] == [M1, M2]
    calls.clear()
    with gateway.hedge(None):  # None: config.LLM_HEDGE_S (0 here: no hedge)
        assert gw.chat_json("fast", "t", "q", _Out).model == M1
    assert [m for _, m, _ in calls] == [M1]


def test_release_short_lifts_breaker_rests_but_not_daily_quota(gw):
    gw._trip("gemini", KEYS["A"], M1, False, time.perf_counter())
    gw._trip("gemini", KEYS["B"], M1, True, time.perf_counter())
    gw._exclude_today("gemini", KEYS["C"], M1, "hết hạn mức trong ngày")
    assert gw.release_short() == 2
    assert _cooling(gw, "A", M1) == 0 and _cooling(gw, "B", M1) == 0 and _cooling(gw, "C", M1) > 3600


def test_pinned_model_retries_another_key_but_never_falls_back(gw, monkeypatch):
    calls = _transport(monkeypatch, lambda k, m: 503)
    with gateway.pin(f"gemini:{M1}"), pytest.raises(gateway.GatewayUnavailable):
        gw.chat_json("fast", "t", "q", _Out)
    assert [m for _, m, _ in calls] == [M1, M1]


def test_invalid_key_is_excluded_for_every_model_and_another_key_answers(gw, monkeypatch):
    calls = _transport(monkeypatch, lambda k, m: (401, {}, "API key not valid. Please pass a valid API key.") if k == "A" else 200)
    res, _ = _in_turn(lambda: gw.chat_json("fast", "t", "q", _Out))
    assert res.data.ok and calls[0][0] == "A" and calls[1][0] != "A" and calls[1][1] == calls[0][1]
    assert all(_q(gw, "A", m) is not None and _q(gw, "A", m).daily for m in CHAIN)  # the key is out for the day
