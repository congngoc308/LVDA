"""LLM/JEV cassettes: record every model call of a run, replay them offline (`run.py --replay <run>`).

Recording (on by default, cheap): every `ModelGateway.chat_json` call (V1 understanding, SQL generation and repair, memory
resolution, time parsing, every other LLM step: they all go through it) and every JEV request (`decision._jev_post`) is
appended to `<run>/cassette.jsonl` with a request fingerprint and the validated output (or the error the call ended with).
The fingerprint is a hash of what determines the answer: task, role, system and user prompt, output schema (name and JSON
schema), max_tokens, temperature (LLM); state, questions and model (JEV). Prompts themselves are not stored. Keys are
never involved.

Replay: the same hooks serve recorded outputs by fingerprint instead of calling the network, so the deterministic layers
(resolver, compiler, guard, verifier, executor, composer) run on the recorded understanding with no API quota. Within one
conversation run the n-th call with a fingerprint gets the n-th recorded output of that conversation run (then any
recording of that fingerprint). Strict miss policy: a call with no recording raises `GatewayUnavailable` (LLM) or
`JevError` (JEV) without any network call, and the turn is marked `replay_miss`. A recorded error is replayed as the
same failure. The model list probe of `llm_keys` is disabled in replay.
"""

from __future__ import annotations

import contextvars
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any

from .util import append_jsonl, canonical, now_iso, read_jsonl, sha256_text

CONV: contextvars.ContextVar[tuple[str, int] | None] = contextvars.ContextVar("eval_conv", default=None)
_state: dict[str, Any] = {}
_lock = threading.Lock()


def llm_fp(task: str, role: str, user: str, schema: Any, system: str, max_tokens: int, temperature: float) -> str:
    js = schema.model_json_schema() if hasattr(schema, "model_json_schema") else str(schema)
    return sha256_text(canonical({"kind": "llm", "task": task, "role": role, "system": system, "user": user,
                                  "schema": getattr(schema, "__name__", str(schema)), "schema_json": js,
                                  "max_tokens": max_tokens, "temperature": temperature}))[:24]


def jev_fp(state: Any, questions: Any, model: str) -> str:
    return sha256_text(canonical({"kind": "jev", "state": state, "questions": questions, "model": model}))[:24]


class Index:
    """Recorded outputs by fingerprint, per conversation run and in call order."""

    def __init__(self, entries: list[dict], loose: bool = False):
        self.by_conv: dict[tuple, list[dict]] = defaultdict(list)
        self.by_fp: dict[str, list[dict]] = defaultdict(list)
        self.by_task: dict[tuple, list[dict]] = defaultdict(list)
        for e in entries:
            conv = tuple(e.get("conv") or ())
            self.by_conv[(conv, e["fp"])].append(e)
            self.by_fp[e["fp"]].append(e)
            self.by_task[(conv, e.get("task") or e.get("kind"))].append(e)
        self.used: dict[tuple, int] = defaultdict(int)
        self.loose = loose
        self.hits = self.misses = self.loose_hits = 0

    def take(self, fp: str, conv: tuple | None, task: str | None = None) -> dict | None:
        with _lock:
            k = (tuple(conv or ()), fp)
            lst = self.by_conv.get(k)
            if lst:
                n = self.used[k]
                self.used[k] = n + 1
                self.hits += 1
                return lst[min(n, len(lst) - 1)]
            if self.by_fp.get(fp):
                self.hits += 1
                return self.by_fp[fp][0]
            if self.loose and task:
                # the prompt changed (an upstream layer was edited): the n-th recorded call of the same task in the same
                # conversation run. Only with --replay-loose; counted apart
                kt = (tuple(conv or ()), task)
                lst = self.by_task.get(kt)
                if lst:
                    n = self.used[("task",) + kt]
                    self.used[("task",) + kt] = n + 1
                    self.loose_hits += 1
                    return lst[min(n, len(lst) - 1)]
            self.misses += 1
            return None


def _note_miss(what: str) -> None:
    from . import capture

    tc = capture.TURN.get()
    if tc is not None:
        tc.replay_misses.append(what)


def install(mode: str | None, record_path: Path | None = None, replay_path: Path | None = None, loose: bool = False) -> dict[str, Any]:
    """mode: None (off), "record", or "replay". Idempotent per process."""
    if _state or not mode:
        return _state
    from lvda import config, obs
    from lvda.rag import decision, gateway

    _state.update(mode=mode, recorded=0, path=str(record_path or replay_path))
    orig_chat = gateway.ModelGateway.chat_json
    orig_jev = decision._jev_post
    from lvda import llm_keys

    _state["orig"] = (orig_chat, orig_jev, gateway.ModelGateway.available, llm_keys._fetch_models)
    idx = Index(read_jsonl(replay_path), loose) if mode == "replay" and replay_path else None
    _state["index"] = idx

    def rec(entry: dict) -> None:
        entry.update(conv=list(CONV.get() or ()), at=now_iso())
        append_jsonl(record_path, entry)
        with _lock:
            _state["recorded"] += 1

    def chat_json(self, role, task, user, schema, *, system=gateway.SYSTEM, max_tokens=900, temperature=0.0):
        fp = llm_fp(task, role, user, schema, system, max_tokens, temperature)
        if mode == "replay":
            e = idx.take(fp, CONV.get(), task)
            if e is None:
                _note_miss(f"llm:{task}")
                obs.record(f"llm:{task}", "llm", 0.0, error="replay_miss")
                raise gateway.GatewayUnavailable(f"replay miss ({task})")
            if e.get("error"):
                obs.record(f"llm:{task}", "llm", 0.0, provider=e.get("provider"), model=e.get("model"), error=e["error"][:120], key="replay")
                raise gateway.GatewayUnavailable(e["error"])
            data = schema.model_validate(e["data"])
            obs.record(f"llm:{task}", "llm", float(e.get("ms") or 0), provider=e.get("provider"), model=e.get("model"),
                       tokens=(e.get("tokens_in") or 0) + (e.get("tokens_out") or 0), key="replay")
            return gateway.GatewayResult(data, e.get("raw") or "", e.get("provider") or "replay", e.get("model") or "replay",
                                         int(e.get("tokens_in") or 0), int(e.get("tokens_out") or 0), float(e.get("cost_usd") or 0),
                                         int(e.get("ms") or 0), 0, [])
        try:
            r = orig_chat(self, role, task, user, schema, system=system, max_tokens=max_tokens, temperature=temperature)
        except Exception as ex:
            rec({"fp": fp, "kind": "llm", "task": task, "role": role, "schema": getattr(schema, "__name__", ""),
                 "error": f"{type(ex).__name__}: {str(ex)[:300]}"})
            raise
        try:
            data = r.data.model_dump(mode="json")
        except Exception:  # noqa: BLE001 - not a pydantic model
            data = r.data
        rec({"fp": fp, "kind": "llm", "task": task, "role": role, "schema": getattr(schema, "__name__", ""), "provider": r.provider,
             "model": r.model, "data": data, "raw": r.raw[:20000], "tokens_in": r.tokens_in, "tokens_out": r.tokens_out,
             "cost_usd": r.cost_usd, "ms": r.ms})
        return r

    def jev_post(key, state, questions, timeout=4.0):
        fp = jev_fp(state, questions, config.JEV_MODEL)
        if mode == "replay":
            e = idx.take(fp, CONV.get(), "jev")
            if e is None:
                _note_miss("jev")
                obs.record("jev", "jev", 0.0, error="replay_miss")
                raise decision.JevError("replay miss")
            obs.record("jev", "jev", float(e.get("ms") or 0), n=len(questions), key="replay")
            if e.get("error"):
                raise decision.JevError(e["error"])
            return {"answers": e["answers"], "tokens": e.get("tokens", 0), "cost_usd": e.get("cost_usd", 0.0)}
        import time

        t0 = time.perf_counter()
        try:
            out = orig_jev(key, state, questions, timeout)
        except Exception as ex:
            rec({"fp": fp, "kind": "jev", "task": "jev", "error": f"{type(ex).__name__}: {str(ex)[:300]}",
                 "ms": round((time.perf_counter() - t0) * 1000)})
            raise
        rec({"fp": fp, "kind": "jev", "task": "jev", "answers": out.get("answers"), "tokens": out.get("tokens"), "cost_usd": out.get("cost_usd"),
             "ms": round((time.perf_counter() - t0) * 1000)})
        return out

    gateway.ModelGateway.chat_json = chat_json
    decision._jev_post = jev_post
    if mode == "replay":
        gateway.ModelGateway.available = lambda self, role="fast": True  # recorded answers stand in for every provider

        def no_probe(provider, key):
            raise llm_keys.LlmKeyError("replay: no network")

        llm_keys._fetch_models = no_probe
    return _state


def uninstall() -> None:
    """Restore the original entry points (tests)."""
    if not _state.get("orig"):
        _state.clear()
        return
    from lvda import llm_keys
    from lvda.rag import decision, gateway

    chat, jev, avail, fetch = _state["orig"]
    gateway.ModelGateway.chat_json, decision._jev_post, gateway.ModelGateway.available, llm_keys._fetch_models = chat, jev, avail, fetch
    _state.clear()


def stats() -> dict[str, Any]:
    idx = _state.get("index")
    out = {"mode": _state.get("mode"), "recorded": _state.get("recorded", 0)}
    if idx is not None:
        out.update(hits=idx.hits, misses=idx.misses, loose_hits=idx.loose_hits)
    return out
