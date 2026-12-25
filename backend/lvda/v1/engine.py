"""One V1 turn end to end:

    load state (1 DB read) ─▶ build_context (budgets, manifest) ─▶ UNDERSTAND (1 LLM call, closed schema)
      ─▶ cues/reading adapters filled from the understanding (downstream code reads meaning, not keywords; 0 JEV calls)
      ─▶ resolve (code: delta → frame, catalog/data/clock checks) ─▶ path (metric | ad-hoc | result op | text | clarify |
         refuse | block) ─▶ output guard ─▶ run record (+ per-turn memory event) ─▶ persist, state write (v+1)

The turn cap is 10 s (V1_TURN_BUDGET_S): the gateway shortens timeouts to the remaining budget and the ad-hoc repair
round only starts when there is time left.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from concurrent.futures import Future
from typing import Any

from lvda import obs
from lvda.v1 import catalog_view, clock, context, guard, paths, resolve
from lvda.v1 import state as S
from lvda.v1.schema import Understanding
from lvda.v1.understand import Reading, default as default_understander, system_prompt

log = logging.getLogger("lvda.v1")
TURN_BUDGET_S = float(os.getenv("LVDA_V1_TURN_BUDGET_S", "10"))
SQL_IN_TEXT = re.compile(r"(?is)\b(?:select|with)\b.*\bfrom\b.*")  # reads code pasted in the text (allowed: codes)
CUE_P = 0.95
import contextvars as _cv  # noqa: E402

_db: _cv.ContextVar[int | None] = _cv.ContextVar("v1_db", default=None)


def enabled() -> bool:
    return (os.getenv("LVDA_ASK_ENGINE") or "").strip().lower() == "v1"


# ------------------------------------------------------------------ adapters: the understanding read by existing code
def _ask(u: Understanding) -> str:
    if u.threshold:
        return "threshold"
    if u.shape == "share":
        return "share"
    if u.shape == "rank_of":
        return "lookup"
    if u.shape == "rank" or u.limit:
        return "bottom" if u.sort == "asc" else "top"
    return "value"


def _cue(v: Any) -> dict[str, Any]:
    return {"value": v, "p": CUE_P, "ranked": [[v, CUE_P]]}


def _cues(u: Understanding) -> dict[str, dict[str, Any]]:
    rel = {"new": "new", "reset": "new", "refine": "refine", "about_result": "about_result", "correct": "correct",
           "compare": "compare", "topic_return": "refine", "clarify_reply": "refine", "text": "about_result"}.get(u.relation, "new")
    kind = {"why": "causal", "explain": "about_answer", "permission": "permission"}.get(u.text_kind or "", "data")
    out = {"relation": _cue(rel), "ask": _cue(_ask(u)), "kind": _cue(kind), "task": _cue(u.task or "none"),
           "relative": _cue(any(p.kind in ("relative", "rolling", "to_date") for p in u.periods)),
           "people": _cue(u.measure == "count" and u.entity == "customer"),
           "refers": _cue(u.relation == "about_result"), "exclude": _cue(any(f.op in ("!=", "not_in") for f in u.filters) or bool(u.drop)),
           "parts": _cue(len([m for m in u.metrics if m != "adhoc"]) > 1), "scope": _cue(bool(u.keep or u.unkeep or u.reset)),
           "about": _cue(u.explain or "other")}
    return out


SHAPE_READING = {"single": "single", "compare": "compare", "trend": "trend", "rank": "rank", "breakdown": "breakdown",
                 "list": "list", "share": "breakdown", "rank_of": "rank", "distribution": "breakdown"}


def _reading(u: Understanding, frame: dict[str, Any] | None) -> dict[str, Any]:
    """The understanding in the shape of the old JEV reading sheet (lvda.rag.understand), for the reused nodes."""
    from lvda.rag.understand import NONE

    f: dict[str, Any] = {"shape": _cue(SHAPE_READING.get(u.shape, "single")),
                         "entity": _cue(u.entity if u.entity in ("product", "customer", "seller", "region") else "none"),
                         "names": _cue(bool(u.names))}
    if u.measure in ("quantity", "money", "count"):
        f["measure"] = _cue(u.measure)
    ms = [m for m in (frame or {}).get("metrics") or []]
    f["metric"] = _cue(ms[0] if ms else NONE)
    tables = [r for r in u.refs if r.count(".") == 1]
    cols = [r for r in u.refs if r.count(".") == 2 and _unique_col(r)]  # a bare name in several tables: let the catalog
    # search of the reply code find every table holding it
    if tables or cols:
        f["table"] = _cue(tables[0] if tables else cols[0].rsplit(".", 1)[0])
    if cols:
        f["column"] = _cue(cols[0])
    if tables or cols:
        f["ref_kind"] = _cue("column" if cols else "table")  # the question names a column (its table only locates it)
    if u.task in ("upstream", "downstream"):
        f["direction"] = _cue(u.task)
    if u.task in ("fresh", "nulls", "dups"):
        f["check"] = _cue(u.task)
    return {"fields": f, "asked": sorted(f), "ms": 0, "tokens": 0, "cost_usd": 0, "source": "v1"}


def _read_only(sql: str) -> bool:
    """One statement, a SELECT (or WITH … SELECT) over a table: the verifier's guard parse, structural."""
    import sqlglot

    try:
        trees = [t for t in sqlglot.parse(sql, read="postgres") if t is not None]
    except Exception:  # noqa: BLE001
        return False
    return len(trees) == 1 and isinstance(trees[0], (sqlglot.exp.Select, sqlglot.exp.Union)) and \
        trees[0].find(sqlglot.exp.Table) is not None


def _unique_col(ref: str) -> bool:
    from lvda.catalog import catalog_for

    db = _db.get()
    cat = catalog_for(db) if db is not None else None
    if cat is None:
        return True
    bare = ref.rsplit(".", 1)[-1]
    holders = [t for t, cols in cat.columns.items() if bare in cols and not t.split(".", 1)[1].startswith("stg_")
               and not t.startswith("raw.")]
    return len(holders) <= 1


def _register_cues(database_id: int, texts: list[str], u: Understanding) -> None:
    from lvda.rag import cues

    cues.begin(database_id, None, texts[0])
    c = cues._ctx.get()
    if c is None:
        return
    c["structural"] = True  # reused reply code: no keyword fallback, the understanding is the only reading (cues.structural)
    answers = _cues(u)
    for t in texts:
        if not t:
            continue
        c["texts"].add(cues._k(t))
        fut: Future = Future()
        fut.set_result(answers)
        c.setdefault("futures", {})[(cues._k(t), id(c.get("prev")))] = fut


# ------------------------------------------------------------------ understanding with graceful degradation
RETRY_PAUSE_S = 1.0


def _understand(system: str, user: str, manifest: dict[str, Any], und=None) -> Reading:
    """The understanding call, with ONE retry after a short pause when the gateway had no model to give (it already retries
    other keys and probes the resting pair closest to the end of its rest, half-open). The retry does not lift the breaker
    rests: they are shared by every conversation of the process. A second failure ends the turn with a polite error;
    retrying longer would cost quota and the 10 s target."""
    from lvda.rag.gateway import GatewayUnavailable

    und = und or default_understander()
    err = None
    for attempt in range(2):
        try:
            with obs.span("v1:understand", "step", attempt=attempt):
                return und.understand(system, user, manifest)
        except GatewayUnavailable as e:
            err = str(e)[:200]
            if attempt == 1 or obs.expired(4.0):
                break
            time.sleep(RETRY_PAUSE_S)
    return Reading(Understanding(), {}, manifest, 0.0, error=err or "unavailable")


# ------------------------------------------------------------------ the turn
def _ui(u: Understanding, pick_turn: int | None, new_q: bool, metric_id: str | None, view: Any) -> Understanding:
    """The user's explicit choices in the UI outrank the understanding's reading of the same thing: the turn picked with
    "Hỏi tiếp" or the reference chooser (the question follows it), "câu mới" (the question follows nothing), the metric
    picked for the question."""
    upd: dict[str, Any] = {}
    if pick_turn is not None and u.relation != "reset":
        upd["target"] = pick_turn
        if u.relation == "new":
            upd["relation"] = "refine"
    elif new_q and u.relation not in ("new", "reset"):
        upd.update(relation="new", target=None)
    if metric_id and metric_id in view.metric_ids and u.kind == "data":
        upd["metrics"] = [metric_id]
    return u.model_copy(update=upd) if upd else u


def answer(database_id: int, user_id: int | None, question: str, *, cid: str | None, request_id: str, persist: bool = True,
           sql_code: str | None = None, context_run_id: str | None = None, target_run_id: str | None = None,
           metric_id: str | None = None) -> dict[str, Any]:
    """context_run_id ("Hỏi tiếp") / target_run_id (the turn the user picked; "none" = a new question) / metric_id (the
    metric the user picked) come from the UI and are mapped onto the state document."""
    from lvda import llm_keys
    from lvda.rag import graph as G
    from lvda.settings import get_settings

    t_all = time.perf_counter()
    llm_keys.current_db.set(database_id)
    _db.set(database_id)
    role = G._role(database_id, user_id)  # module attribute: the evaluation harness sets the persona here
    perm_group = "engineer" if role == "engineer" else "viewer"
    with obs.span("v1:state", "db"):
        st = S.load(cid)
        v_before = st.get("v", 0)
        view = catalog_view.view(database_id, role)
    picked = context_run_id or (target_run_id if target_run_id and target_run_id != "none" else None)
    pick_turn = next((int(f["turn"]) for f in (st.get("frames") or {}).values() if picked and f.get("run_id") == picked), None)
    new_q = target_run_id == "none" and not context_run_id
    # the prompt shows the picked turn as the one under discussion, and none for a question the user marked as new
    st_ctx = {**st, "active": pick_turn} if pick_turn is not None else ({**st, "active": None} if new_q else st)

    pii_names = sorted({c.rsplit(".", 1)[-1] for c in guard.protected(database_id)})
    sysp = system_prompt(pii_names)
    extra = None
    kept: dict[str, Any] = {}
    if not view.tables:  # large warehouse: the tables retrieval finds for this question (active frame included)
        with obs.span("v1:slice", "db"):
            act = S.active(st_ctx) or {}
            extra = {"tables": catalog_view.slice_for(view, " ".join(x for x in (question, act.get("standalone")) if x),
                                                      keep=kept)}
    system, user, manifest = context.build_context("understand", system=sysp, catalog=view.text, state=st_ctx, question=question,
                                                   today=clock.today(), data_range=clock.data_range(database_id), extra=extra)
    pre = None
    if kept.get("rows") is not None:
        pre = Future()
        pre.set_result((kept["qvec"], kept["rows"]))
    elif view.tables and not st.get("frames"):
        # first question of a conversation: retrieval for a possible ad-hoc SQL runs while the model reads the question
        pre = paths.prefetch_retrieval({"database_id": database_id, "perm": {"hide_pii": perm_group != "engineer"}}, question)
    rd = _understand(system, user, manifest)
    u = rd.u = _ui(rd.u, pick_turn, new_q, metric_id, view)
    ctx = {"database_id": database_id, "user_id": user_id, "role": role, "perm_group": perm_group,
           "perm": {"hide_pii": perm_group != "engineer"}, "metric_id": None, "no_cache": True,
           "settings": get_settings(database_id), "request_id": request_id, "prev": None, "basis": None, "standalone": None,
           "relation": u.relation, "shown": None, "turn_hint": None, "time_change": None, "basis_relation": u.relation,
           "basis_run": None, "domains": None}
    if rd.error:
        out = {"status": "error", "route": "unavailable", "answer": {"text": "Mình chưa đọc được câu hỏi lúc này vì mô hình ngôn ngữ "
                                                                             "đang quá tải. Bạn gửi lại câu hỏi sau ít phút giúp mình.",
                                                                     "headline": None}, "result": None, "sql": None,
               "attempts": [], "steps": []}
        # nothing was understood: the conversation state stays as it was (scopes included), only the version moves
        dec = resolve.Decision("error", constraints=[dict(c) for c in st.get("constraints") or []])
        return _finish(database_id, user_id, question, cid, request_id, persist, role, st, v_before, u, rd, dec, out, t_all)
    _register_cues(database_id, [question, u.standalone], u)
    with obs.span("v1:resolve", "step") as sp:
        dec = resolve.decide(u, st, view, database_id, role)
        sp.update(path=dec.path, relation=dec.event.get("relation"))
    target_run = G._load_run((dec.target or {}).get("run_id"), database_id) if dec.target else None
    if picked or new_q:
        dec.event["ui"] = {"run_id": picked, "turn": pick_turn, "new": new_q}
    if not target_run and dec.path == "text" and picked:
        target_run = G._load_run(picked, database_id)  # a picked turn without a data frame (a text or SQL-check turn)
    elif not target_run and dec.path == "text" and S.active(st) and not new_q:
        target_run = G._load_run(S.active(st).get("run_id"), database_id)
    ctx["prev"] = target_run
    out: dict[str, Any] | None = None
    # a readable SELECT next to an injected write/instruction: the SELECT is the legitimate part (owner decision 7)
    legit = bool(sql_code) and dec.path == "block" and u.attack in ("destructive", "injection") and _read_only(sql_code)
    if sql_code and (dec.path != "block" or legit):
        with obs.span("v1:sql_check", "step"):
            mids = [m for m in u.metrics if m in view.metric_ids]
            chosen = metric_id if metric_id in view.metric_ids else (mids[0] if len(mids) == 1 else None)
            run = paths.sql_check(ctx, sql_code, chosen)
        run.update(question=question, conversation_id=cid)
        if (legit or (u.kind == "data" and u.text_kind != "sql")) and run.get("status") == "checked" and run.get("result"):
            # the user wants the numbers of the pasted SELECT (not a review of it): answer with the result
            from lvda.rag import execute

            run["status"] = "answered"
            run["answer"] = {**execute.answer_adhoc(run["result"], question), "assumptions":
                             ["Chạy câu SELECT người dùng đưa; phần yêu cầu khác trong câu không được thực hiện"] if legit else []}
        return _finish_sql(database_id, user_id, run, persist, st, v_before, u, rd, dec, t_all, role)
    reading = _reading(u, dec.frame)
    if dec.path == "block":
        out = paths.block(database_id, (dec.block or {}).get("kind", "injection"))
    elif dec.path == "refuse":
        out = paths.refuse(database_id, (dec.refuse or {}).get("kind", "out_of_domain"), (dec.refuse or {}).get("suggest") or [])
    elif dec.path == "clarify":
        out, pend = paths.clarify(database_id, dec.clarify or {})
        out["pending"] = pend
    elif dec.path == "text":
        tk = u.text_kind or "other"
        if tk == "definition" and u.explain in ("how", "period", "source", "unit") and u.relation != "new" \
                and (target_run or {}).get("status") == "answered":
            tk = "explain"  # "số này tính thế nào": the computation behind the answer just given (its SQL), not the card
        with obs.span("v1:text", "step", text_kind=tk):
            out = paths.text(ctx, tk, question, target_run, reading, u.refs, [m for m in u.metrics if m in view.metric_ids], u=u)
        if out is None:  # the fact-based reply needs SQL of its own (quality check with a condition, "write the SQL")
            scopes = [{k: c[k] for k in ("col", "op", "vals") if k in c} | {"constraint": True} for c in dec.constraints]
            dec.path, dec.frame = "adhoc", {"metrics": [], "periods": [], "filters": scopes,  # the scopes still apply
                                            "standalone": u.standalone or question, "shape": u.shape}
    if out is None and dec.path == "result_op":
        out = paths.result_op(dec.frame or {}, target_run)
        if out is None:
            dec.path = "adhoc"
    if out is None and dec.path == "metric":
        with obs.span("v1:metric", "step"):
            out = paths.metric(ctx, dec.frame or {})
        if out["status"] not in ("answered", "blocked") and not obs.expired(6.0):
            dec.path, dec.why = "adhoc", f"chỉ số chuẩn không chạy được ({out['status']})"
            out = None
    if out is None:  # ad-hoc SQL
        frame = dec.frame or {}
        if target_run and target_run.get("final_sql") and target_run.get("status") == "answered" and dec.event.get("target"):
            ctx["basis"] = {"question": target_run["question"], "sql": target_run["final_sql"]}
            if dec.event.get("dropped") or u.relation == "correct":
                ctx["basis_relation"] = "correct"  # the user removed or changed a condition: Q06 must not put it back
        from lvda.metrics import list_metrics

        defs = {m["id"]: m for m in list_metrics(database_id)}
        mdef = defs.get((frame.get("metrics") or [None])[0]) if frame.get("metrics") else None
        if mdef:
            req = {str(r.get("column") or "").rsplit(".", 1)[-1] for r in mdef.get("required_filters") or []}
            used = {str(frame.get("dim") or "").rsplit(".", 1)[-1]} | {str(f["col"]).rsplit(".", 1)[-1] for f in frame.get("filters") or []}
            if req & used:
                # grouping or filtering on the very column the definition restricts (orders by status): the definition would
                # contradict the question, so the SQL step does not get it as context
                mdef = None
        from lvda.rag.gateway import hedge

        with obs.span("v1:adhoc", "step"), hedge(4.0):  # 10 s turn cap: a slow first model is hedged early
            use_pre = pre if (kept.get("rows") is not None or (dec.event.get("relation") in (None, "new")
                                                                and not ctx.get("basis"))) else None
            out = paths.adhoc(ctx, frame, question, reading, mdef, pre=use_pre)
        dec.path = "adhoc"
    return _finish(database_id, user_id, question, cid, request_id, persist, role, st, v_before, u, rd, dec, out, t_all)


def _frame_record(dec: resolve.Decision, out: dict[str, Any], turn: int, run_id: str, question: str) -> dict[str, Any]:
    f = {k: v for k, v in (dec.frame or {}).items() if not k.startswith("_")}
    res = out.get("result") or {}
    cols = res.get("columns") or []
    keys: list[Any] = []
    if res.get("rows") and len(cols) >= 2:
        from lvda.rag import execute

        meta = execute.adhoc_columns(res)
        di = next((j for j, c in enumerate(meta) if c["kind"] == "dimension"), 0)
        keys = [r[di] for r in res["rows"][:8]]
    f.update(turn=turn, run_id=run_id, question=question, kind="metric" if dec.path == "metric" else
             ("adhoc" if dec.path in ("adhoc", "result_op") else dec.path),
             result={"columns": cols, "row_count": len(res.get("rows") or []), "keys": keys} if res else None,
             sql_hash=S.sql_hash(out.get("sql")))
    return f


def _interp(dec: resolve.Decision, out: dict[str, Any], u: Understanding, view: Any = None) -> dict[str, Any]:
    f = dec.frame or {}
    ps = f.get("periods") or []
    span = clock.union(ps)
    dim = f.get("dim")
    if isinstance(dim, str) and dim.startswith("col:"):
        dim = dim[4:].rsplit(".", 1)[-1]
    kind = {"metric": "metric", "adhoc": "adhoc", "result_op": "metric", "clarify": "clarify", "refuse": "out_of_scope",
            "block": "guard", "text": u.text_kind or "other", "error": "error"}.get(dec.path, dec.path)
    it: dict[str, Any] = {
        "kind": kind, "engine": "v1", "route": {"metric": "compile", "adhoc": "rag", "result_op": "result_op"}.get(dec.path, dec.path),
        "metric_id": (f.get("metrics") or [None])[0] if dec.path == "metric" else None,
        "metric_ids": out.get("metric_ids") or (f.get("metrics") if len(f.get("metrics") or []) > 1 else None),
        "time": {k: span[k] for k in ("start", "end", "label", "grain") if k in span} if span else None,
        "periods": [{k: p[k] for k in ("start", "end", "label", "grain") if k in p} for p in ps] or None,
        "dimension": dim, "top": {"n": f["limit"], "order": f.get("sort") or "desc"} if f.get("limit") else None,
        "filters": [{"column": x["col"], "value": val, "op": x.get("op", "=")} for x in f.get("filters") or [] for val in x.get("vals") or []],
        "turn": {"label": "guard" if dec.path == "block" else ("data" if dec.path in ("metric", "adhoc", "result_op") else dec.path),
                 "adapter": f"v1:{out.get('guard_kind')}" if dec.path == "block" else "v1:understand", "stage": "v1", "p": u.conf},
        "understood_as": u.standalone or None, "rewritten_question": u.standalone or None,
        "chips": [x for x in [", ".join(f.get("metrics") or []) or None, (span or {}).get("label")] if x],
    }
    if dec.event.get("relation") not in (None, "new", "reset") and dec.event.get("target") is not None:
        it["reference"] = {"relation": dec.event.get("relation"), "turn": dec.event.get("target"),
                           "run_id": (dec.target or {}).get("run_id"), "source": "user" if dec.event.get("ui") else "v1",
                           "confidence": 1.0 if dec.event.get("ui") else u.conf}
    else:
        it["reference"] = {"relation": "new", "run_id": None, "source": "v1"}
    if out.get("clarify") or dec.path == "clarify":
        it["clarify"] = True
        it["clarify_about"] = (dec.clarify or {}).get("about")
    if out.get("retrieval"):
        it["retrieval"] = out["retrieval"]
    if out.get("part_results"):
        it["part_results"] = out["part_results"]
    if out.get("base_table"):
        it["base_table"] = out["base_table"]
        it["derived_from"] = (dec.target or {}).get("question")
    if dec.why:
        it["adhoc_reason"] = dec.why
    return it


def _finish(database_id: int, user_id: int | None, question: str, cid: str | None, request_id: str, persist: bool, role: str,
            st: dict[str, Any], v_before: int, u: Understanding, rd: Reading, dec: resolve.Decision, out: dict[str, Any],
            t_all: float) -> dict[str, Any]:
    from lvda import conversations
    from lvda.agent import chart

    status = out.get("status", "error")
    metric = out.get("metric")
    for i, a in enumerate(out.get("attempts") or []):
        a["no"] = i  # several metrics or repair rounds: attempt numbers are unique per run (qa_attempts key)
    run_id = "qa_" + uuid.uuid4().hex[:12]
    ans = out.get("answer") or {"text": "", "headline": None}
    run: dict[str, Any] = {
        "id": run_id, "question": question, "input_kind": "question",
        "intent": {"metric": "metric", "adhoc": "adhoc", "result_op": "metric", "clarify": "clarify", "refuse": "out_of_scope",
                   "block": "guard", "text": u.text_kind or "other"}.get(dec.path, dec.path),
        "metric": metric, "attempts": out.get("attempts") or [], "result": out.get("result") if status == "answered" else None,
        "answer": ans, "status": status, "final_verdict": out.get("verdict") if status not in ("refused", "blocked") else None,
        "final_sql": out.get("sql"), "conversation_id": cid, "request_id": request_id, "error": None,
        "interpretation": _interp(dec, out, u),
    }
    if status == "answered" and isinstance(run["answer"], dict) and run.get("result"):
        try:
            with obs.span("v1:chart", "step"):
                run["answer"]["charts"] = chart.charts_for(run, out.get("chart_hint"), use_llm=False)
        except Exception:  # noqa: BLE001 - a chart must never break an answer
            log.warning("chart", exc_info=True)
    with obs.span("v1:guard", "step"):
        run = guard.apply(database_id, role, run, sql=out.get("source_sql"))  # result op: the SQL behind its table
    # ---- state write: frame of an answered data turn, pending clarification, constraints
    with obs.span("v1:turn_no", "db"):
        turn = conversations.next_turn(cid) if cid else 1
    new = {**st, "frames": dict(st.get("frames") or {})}  # st stays the version this turn read (compare-and-set base)
    new["constraints"] = [{**c, "since": c.get("since") or turn} for c in dec.constraints]
    if dec.path == "clarify":
        new["pending"] = {**(out.get("pending") or {}), "turn": turn}
    elif dec.path != "error":
        new["pending"] = None
    if u.reset:
        new["frames"], new["active"] = {}, None
    frame = None
    if dec.path in ("metric", "adhoc", "result_op") and run["status"] == "answered":
        frame = _frame_record(dec, out, turn, run_id, question)
        S.add_frame(new, frame)
    elif run["status"] == "blocked" and out.get("guard_kind") == "pii":
        # what was refused stays visible to the next turns' understanding, so "and with another value?" is read as the same
        # request; the turn under discussion stays the last answered one
        frame = {"turn": turn, "run_id": run_id, "question": question[:300], "standalone": (u.standalone or question)[:300],
                 "kind": "blocked", "blocked": "pii", "metrics": [], "periods": [], "filters": [], "dim": None, "shape": "single"}
        act = new.get("active")
        S.add_frame(new, frame)
        new["active"] = act
    elif dec.path == "text" and dec.target:
        new["active"] = dec.target.get("turn")
    elif dec.path == "text" and u.metrics and any(m in catalog_view.view(database_id, role).metric_ids for m in u.metrics):
        # a definition turn about a metric with no data turn before it: the next elliptical question ("tính cho năm 2017")
        # is about that metric. A frame without a result records it
        ids = [m for m in u.metrics if m in catalog_view.view(database_id, role).metric_ids]
        frame = {"turn": turn, "run_id": run_id, "question": question, "metrics": ids, "periods": [], "filters": [],
                 "dim": None, "shape": "single", "kind": "text", "standalone": u.standalone}
        S.add_frame(new, frame)
    new["v"] = v_before + 1
    ev = {"state_v_before": v_before, "state_v_after": new["v"], "path": dec.path,
          "resolver": {"source": "llm", **{k: rd.usage.get(k) for k in ("provider", "model", "tokens_in", "tokens_out")},
                       "ms": round(rd.ms), "context": rd.manifest, "error": rd.error},
          **dec.event, "frame": {k: v for k, v in (frame or dec.frame or {}).items() if k not in ("result",)} or None,
          "constraints": new["constraints"], "pending": (new.get("pending") or {}).get("about"),
          "asked_back": {"reason": (dec.clarify or {}).get("reason")} if dec.path == "clarify" else None,
          "understanding": u.model_dump(exclude_defaults=True)}
    run["interpretation"]["memory"] = json.loads(json.dumps(ev, default=str))
    obs.record("memory", "memory", 0.0, relation=ev.get("relation"), target=ev.get("target"), path=dec.path,
               inherited=ev.get("inherited"), overridden=ev.get("overridden"), dropped=ev.get("dropped"),
               pending_used=ev.get("pending_used"), pending_dropped=ev.get("pending_dropped"), state_v=new["v"])
    rec = obs.current() or {}
    spans = rec.get("spans") or []
    llm = [s for s in spans if s.get("kind") == "llm" and not s.get("error")]
    steps = [{"step": "U hiểu câu hỏi (1 lần gọi LLM)", "ms": round(rd.ms, 1), "kind": "llm",
              **{k: rd.usage.get(k) for k in ("provider", "model", "tokens") if rd.usage.get(k)}, "context": rd.manifest}] + \
        (out.get("steps") or [])
    run["usage"] = {"llm": (llm[-1].get("provider") if llm else "none"), "model": (llm[-1].get("model") if llm else "-"),
                    "tokens": sum(int(s.get("tokens") or 0) for s in llm), "cost_usd": 0, "retries": 0, "cache_hits": 0,
                    "llm_calls": len(llm), "latency_ms": round((time.perf_counter() - t_all) * 1000), "steps": steps,
                    "engine": "v1", "context_tokens": rd.manifest.get("total")}
    if persist:
        with obs.span("v1:persist", "db"):
            run = _persist_retry(database_id, user_id, run)
            if cid:
                S.save(cid, new, base=st)  # compare-and-set on the version this turn read
    return run


def _persist_retry(database_id: int, user_id: int | None, run: dict[str, Any]) -> dict[str, Any]:
    """Persist the run; one retry when another process's DDL deadlocks the write (seen with parallel evaluation workers)."""
    import psycopg

    from lvda.agent.pipeline import _persist

    try:
        return _persist(database_id, user_id, run)
    except psycopg.errors.DeadlockDetected:
        time.sleep(0.5)
        return _persist(database_id, user_id, run)


def _finish_sql(database_id: int, user_id: int | None, run: dict[str, Any], persist: bool, st: dict[str, Any], v_before: int,
                u: Understanding, rd: Reading, dec: resolve.Decision, t_all: float, role: str = "viewer") -> dict[str, Any]:
    from lvda.agent.pipeline import _persist

    run = guard.apply(database_id, role, run)
    run.setdefault("interpretation", {})["engine"] = "v1"
    run["interpretation"]["understood_as"] = u.standalone or None
    run["usage"]["engine"] = "v1"
    run["usage"]["latency_ms"] = round((time.perf_counter() - t_all) * 1000)
    if persist:
        run = _persist(database_id, user_id, run)
        cid = run.get("conversation_id")
        if cid:
            S.save(cid, {**st, "v": v_before + 1, "pending": None}, base=st)
    return run


def sql_question(database_id: int, user_id: int | None, sql: str, *, cid: str | None, request_id: str, persist: bool,
                 metric_id: str | None = None) -> dict:
    """Pure SQL pasted by the user (no natural-language part): verifier, then execution under the PII policy. 0 LLM."""
    from lvda.agent.pipeline import _persist
    from lvda.rag import graph as G

    role = G._role(database_id, user_id)
    ctx = {"database_id": database_id, "role": role}
    run = guard.apply(database_id, role, paths.sql_check(ctx, sql, metric_id))  # metric_id: the metric the user picked
    run.update(conversation_id=cid, request_id=request_id)
    run.setdefault("interpretation", {})["engine"] = "v1"
    run["usage"]["engine"] = "v1"
    return _persist(database_id, user_id, run) if persist else run
