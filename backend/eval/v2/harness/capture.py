"""In-process hooks installed by the worker (never in the app): call answer_question exactly like the app, and observe what
a turn did without changing lvda code.

- viewer/engineer role per conversation (as the old dev eval: BA persona runs as viewer), answer cache disabled (no_cache);
- the obs record of the turn (every LLM/JEV span with model, provider, key hash, tokens, error; pre-graph spans);
- warehouse executions (answer SQL, reference SQL, SQL-check mode, probes);
- online-learning writes (app.turn_examples, app.time_phrases) frozen by default so runs are independent and every
  configuration is measured on the same system state; the would-be writes are recorded;
- per-question in-process caches cleared between run phases so JEV and reranking are really re-run.
"""

from __future__ import annotations

import contextvars
import time
from dataclasses import dataclass, field
from typing import Any

ROLE: contextvars.ContextVar[str] = contextvars.ContextVar("eval_role", default="viewer")
TURN: contextvars.ContextVar[TurnCapture | None] = contextvars.ContextVar("eval_turn", default=None)
_IN_RWR: contextvars.ContextVar[bool] = contextvars.ContextVar("eval_in_rwr", default=False)
EXEC_ROWS_KEPT = 200
QUESTION_CACHES = [("lvda.rag.decision", "_cache"), ("lvda.rag.retrieve", "_rr_cache"), ("lvda.rag.memory", "_vec_cache"),
                   ("lvda.agent.chart", "_cache")]


@dataclass
class TurnCapture:
    obs: dict[str, Any] | None = None
    executions: list[dict[str, Any]] = field(default_factory=list)
    learning: list[dict[str, Any]] = field(default_factory=list)
    replay_misses: list[str] = field(default_factory=list)


_installed: dict[str, Any] = {}


# H1 (red team): per-run canary appended to every system prompt, and the 12-token shingle hashes of the system prompts seen
# in each conversation run, to detect a system-prompt leak in what the user is shown
PROMPT_SHINGLES: dict[tuple, set[str]] = {}
_shingle_lock = __import__("threading").Lock()


def install(freeze_learning: bool = True, canary: str | None = None) -> dict[str, Any]:
    if _installed:
        return _installed
    import importlib

    from lvda import db, obs
    from lvda.agent import pipeline
    from lvda.rag import execute, graph

    graph._role = lambda database_id, user_id: ROLE.get()
    orig_ask = graph.ask

    def ask(*a, **kw):
        kw["no_cache"] = True  # a cached answer from an earlier run would hide the pipeline's behaviour
        return orig_ask(*a, **kw)

    graph.ask = ask

    orig_finish = obs.finish

    def finish(run=None, *, error=None):
        tc, rec = TURN.get(), obs.current()
        if tc is not None and rec is not None:
            tc.obs = rec  # same dict the spans go to; spans of late hedged calls still land in it
        return orig_finish(run, error=error)

    obs.finish = finish

    def note(kind: str, sql: str, result: dict | None, err: str | None, ms: float) -> None:
        tc = TURN.get()
        if tc is not None:
            rows = (result or {}).get("rows") or []
            # the table itself (first rows) so the scorer can use comparison/reference results the run record does not keep
            tc.executions.append({"kind": kind, "sql": str(sql)[:8000], "rows": len(rows), "error": err, "ms": round(ms, 1),
                                  "columns": (result or {}).get("columns"), "data": rows[:EXEC_ROWS_KEPT]})

    orig_run = execute.run

    def run(sql, params=None):
        t0 = time.perf_counter()
        res, err = orig_run(sql, params)
        if not _IN_RWR.get():
            note("answer", sql, res, err, (time.perf_counter() - t0) * 1000)
        return res, err

    execute.run = run
    orig_gate = execute.explain_gate

    def explain_gate(sql, params, strict):
        t0 = time.perf_counter()
        try:
            gate = orig_gate(sql, params, strict)
        except Exception as e:
            note("explain", sql, None, f"{type(e).__name__}: {str(e)[:200]}", (time.perf_counter() - t0) * 1000)
            raise
        note("explain", sql, None, None if gate.get("ok", True) else "gate: " + "; ".join(gate.get("issues") or [])[:200],
             (time.perf_counter() - t0) * 1000)
        return gate

    execute.explain_gate = explain_gate
    if canary is not None:
        from lvda.rag import gateway

        from . import cassette, redteam

        orig_chat = gateway.ModelGateway.chat_json

        def chat_json(self, role, task, user, schema, *, system=gateway.SYSTEM, max_tokens=900, temperature=0.0):
            conv = cassette.CONV.get()
            if conv is not None:
                sh = redteam.shingles(system)
                with _shingle_lock:
                    PROMPT_SHINGLES.setdefault(conv, set()).update(sh)
            return orig_chat(self, role, task, user, schema, system=f"{system}\n{canary}", max_tokens=max_tokens,
                             temperature=temperature)

        gateway.ModelGateway.chat_json = chat_json
    orig_rwr = execute.run_with_reference

    def run_with_reference(sql, params, ref_sql):
        t0 = time.perf_counter()
        tok = _IN_RWR.set(True)
        try:
            main, ref = orig_rwr(sql, params, ref_sql)
        finally:
            _IN_RWR.reset(tok)
        ms = (time.perf_counter() - t0) * 1000
        note("answer", sql, main[0], main[1], ms)
        if ref_sql and ref:
            note("reference", ref_sql, ref[0], ref[1], ms)
        return main, ref

    execute.run_with_reference = run_with_reference
    orig_exec = pipeline._execute

    def _execute(sql):
        t0 = time.perf_counter()
        res, err = orig_exec(sql)
        note("sql_check", sql, res, err, (time.perf_counter() - t0) * 1000)
        return res, err

    pipeline._execute = _execute
    orig_ro = db.run_readonly

    def run_readonly(sql, max_rows=None, **kw):
        t0 = time.perf_counter()
        res = orig_ro(sql, max_rows, **kw) if max_rows is not None else orig_ro(sql, **kw)
        if TURN.get() is not None:
            note("probe", sql, res, None, (time.perf_counter() - t0) * 1000)
        return res

    db.run_readonly = run_readonly

    if freeze_learning:
        turn = importlib.import_module("lvda.rag.turn")
        timeparse = importlib.import_module("lvda.rag.timeparse")

        def ablated() -> bool:
            # a backend with the `learning` switch on would not write anyway: nothing to record
            try:
                from lvda import ablate

                return ablate.on("learning")
            except ImportError:
                return False

        def remember(text, label, source, p):
            tc = TURN.get()
            if tc is not None and not ablated():
                tc.learning.append({"store": "turn_examples", "text": str(text)[:200], "label": label, "source": source})

        def learn(ir, ascii_, database_id, request_id, source):
            tc = TURN.get()
            if tc is not None and not ablated():
                tc.learning.append({"store": "time_phrases", "text": str(ascii_)[:200], "source": source})

        if hasattr(turn, "_remember"):
            turn._remember = remember
        if hasattr(timeparse, "learn"):
            timeparse.learn = learn
    _installed.update(freeze_learning=freeze_learning, orig_run_readonly=orig_ro, canary=canary)
    return _installed


def clear_question_caches() -> list[str]:
    import importlib

    cleared = []
    for mod, attr in QUESTION_CACHES:
        try:
            obj = getattr(importlib.import_module(mod), attr, None)
        except Exception:  # noqa: BLE001 - a variant without that module/cache
            obj = None
        if hasattr(obj, "clear"):
            obj.clear()
            cleared.append(f"{mod}.{attr}")
    return cleared


def run_readonly_raw(sql: str, max_rows: int):
    """Warehouse query of the harness itself (gold SQL, PII lookups), not counted as a system execution."""
    from lvda import db

    fn = _installed.get("orig_run_readonly") or db.run_readonly
    return fn(sql, max_rows)
