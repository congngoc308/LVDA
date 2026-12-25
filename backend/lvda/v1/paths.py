"""The paths of a V1 turn. Each returns an outcome {status, answer, result, sql, attempts, steps, route, …} that the
engine turns into a run. Existing modules are reused by import, never forked:

- metric:    lvda.v1.compile (on lvda.agent.metric_sql) → lvda.verifier.verify → rule fix (metric_sql.fix_filters, one
             round) → lvda.rag.execute.explain_gate → execute.run → lvda.v1.compose (lvda.agent.answer) → numeric guard
- ad-hoc:    the graph's own node functions (lvda.rag.graph n_m5_branch … n_m13) driven in order with one hybrid retrieval
             query (the `m5_parallel` fallback) and at most one repair round driven by verifier/execution errors
- result_op: an operation on the previous ad-hoc table (sort, cut, pick groups), 0 LLM, 0 SQL
- text:      lvda.rag.replies / lvda.rag.engineer (fact-based replies), chosen by the understanding's text_kind
- clarify / refuse / block: replies built from structure (data range, catalog, the understanding's options)
"""

from __future__ import annotations

import contextvars
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from lvda import config
from lvda.v1 import clock
from lvda.v1 import compile as C
from lvda.v1 import compose

_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="v1")


def _step(name: str, t0: float, **kw: Any) -> dict[str, Any]:
    return {"step": name, "ms": round((time.perf_counter() - t0) * 1000, 1), **kw}


def _par(fns: list) -> list:
    futs = [_pool.submit(contextvars.copy_context().run, f) for f in fns]
    return [f.result() for f in futs]


# ================================================================== metric path
def metric(ctx: dict[str, Any], frame: dict[str, Any]) -> dict[str, Any]:
    from lvda.metrics import list_metrics

    defs = {m["id"]: m for m in list_metrics(ctx["database_id"])}
    ms = [defs[m] for m in frame["metrics"] if m in defs]
    if len(ms) == 1:
        return _one_metric(ctx, frame, ms[0])
    parts = _par([lambda m=m: _one_metric(ctx, frame, m) for m in ms])
    ok = [p for p in parts if p["status"] == "answered"]
    first = parts[0]
    merged = _merge(parts) if ok else None
    return {"status": "answered" if ok else first["status"], "route": "compile",
            "answer": {"text": " ".join(p["answer"]["text"] for p in parts if p.get("answer")), "headline": None,
                       "points": [pt for p in parts for pt in (p["answer"].get("points") or [])][:12],
                       "assumptions": list(dict.fromkeys(a for p in parts for a in p["answer"].get("assumptions") or []))},
            "result": merged or (ok or [first])[0].get("result"), "sql": ";\n\n".join(p["sql"] for p in parts if p.get("sql")),
            "attempts": [a for p in parts for a in p["attempts"]], "steps": [s for p in parts for s in p["steps"]],
            "verdict": _worst([p.get("verdict") for p in parts]), "metric": ms[0], "metric_ids": [m["id"] for m in ms],
            "guard_kind": None if ok else first.get("guard_kind"),
            "part_results": [{"question": m["name_vi"], "result": p.get("result")} for m, p in zip(ms, parts, strict=False)]}


RANK = {"green": 0, "yellow": 1, "red": 2}


def _worst(vs: list[str | None]) -> str | None:
    vs = [v for v in vs if v]
    return max(vs, key=lambda v: RANK.get(v, 0)) if vs else None


def _merge(parts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Side-by-side table of several metrics on the same groups (or one row of single values)."""
    rs = [p.get("result") for p in parts if p.get("result")]
    if len(rs) < 2:
        return None
    keys = [tuple(c for c in r["columns"][:-1]) for r in rs]
    if len(set(keys)) != 1:
        return None
    by: dict[tuple, list] = {}
    for j, r in enumerate(rs):
        for row in r["rows"]:
            k = tuple(row[:-1])
            by.setdefault(k, [None] * len(rs))[j] = row[-1]
    return {"columns": list(keys[0]) + [r["columns"][-1] for r in rs], "rows": [list(k) + v for k, v in by.items()]}


def _one_metric(ctx: dict[str, Any], frame: dict[str, Any], m: dict[str, Any]) -> dict[str, Any]:
    from lvda.agent import metric_sql
    from lvda.catalog import catalog_for
    from lvda.rag import execute
    from lvda.verifier import verify

    steps, attempts = [], []
    cat = catalog_for(ctx["database_id"])
    t0 = time.perf_counter()
    c = C.compile_frame(frame, m)
    steps.append(_step(f"V1 biên dịch chỉ số {m['id']} (0 LLM)", t0, kind="tool", dims=frame.get("dim"),
                       periods=[p.get("label") for p in frame.get("periods") or []]))
    t0 = time.perf_counter()
    v = verify(c["base_sql"], cat, m, ctx["settings"])
    attempts.append({"no": 0, "sql": c["sql"], "source": "metric", "verdict": v["verdict"], "verification": v,
                     "notes": ["Dựng SQL tất định từ định nghĩa chỉ số (0 gọi LLM)", *c["notes"]], "latency_ms": v["elapsed_ms"]})
    steps.append(_step("M11 kiểm định 12 luật", t0, kind="tool", verdict=v["verdict"],
                       rules=[f["rule"] for f in v["findings"] if f["severity"] != "info"]))
    if v["verdict"] == "red":
        add, notes = metric_sql.fix_filters(v["findings"])
        if add:  # one rule-fix round (0 LLM): the verifier's own fix (one row per order, required filter)
            t0 = time.perf_counter()
            c = _recompile(frame, m, add)
            v = verify(c["base_sql"], cat, m, ctx["settings"])
            attempts.append({"no": 1, "sql": c["sql"], "source": "fix", "verdict": v["verdict"], "verification": v,
                             "notes": notes, "latency_ms": v["elapsed_ms"]})
            steps.append(_step("M11 sửa bằng luật AST", t0, kind="tool", added=add, verdict=v["verdict"]))
    if v["verdict"] == "blocked" or not v.get("executable", True):
        return {"status": "held", "route": "compile", "answer": {"text": "Không chạy câu SQL của chỉ số: bộ kiểm định chặn.",
                                                                 "headline": None},
                "sql": c["sql"], "attempts": attempts, "steps": steps, "verdict": v["verdict"], "metric": m}
    cols = pre_exec_block(ctx, c["sql"])
    if cols:
        return {**blocked_outcome(cols, attempts, steps, "compile"), "metric": m}
    t0 = time.perf_counter()
    try:
        gate = execute.explain_gate(c["sql"], {}, strict=False)
    except Exception as e:  # noqa: BLE001
        gate = {"ok": True, "issues": [], "warnings": [f"Không chạy được EXPLAIN: {str(e).splitlines()[0][:120]}"]}
    if not gate["ok"]:
        steps.append(_step("M12 cổng EXPLAIN", t0, kind="tool", **gate))
        return {"status": "blocked", "route": "compile", "answer": {"text": "Truy vấn bị chặn trước khi chạy vì quá nặng: "
                                                                            + "; ".join(gate["issues"]), "headline": None},
                "sql": c["sql"], "attempts": attempts, "steps": steps, "verdict": v["verdict"], "metric": m}
    result, err = execute.run(c["sql"])
    steps.append(_step("M12 thực thi an toàn", t0, kind="tool", rows=len((result or {}).get("rows") or []), error=err))
    if err:
        return {"status": "error", "route": "compile", "answer": {"text": err, "headline": None}, "sql": c["sql"],
                "attempts": attempts, "steps": steps, "verdict": v["verdict"], "metric": m}
    t0 = time.perf_counter()
    ans = compose.answer(m, {**frame, "_grain_key": c.get("grain_key")}, result)
    allowed = re.findall(r"\d+", " ".join(p.get("label", "") for p in frame.get("periods") or [])) + ans.pop("numbers", [])
    bad = execute.numeric_guard(ans["text"], result, frame.get("standalone") or "", allowed)
    assumptions = list(m.get("assumptions") or []) + c["notes"]
    for p in frame.get("periods") or []:
        if p.get("inferred_year"):
            assumptions.append(f"Không nói năm nên hiểu là {p['label']} (năm duy nhất có dữ liệu)")
        if p.get("clipped"):
            assumptions.append(f"Dữ liệu chỉ có đến {p['label'].rsplit(' ', 1)[-1]}, nên kỳ được tính tới ngày đó")
    if bad:
        assumptions.append("Có số không có trong kết quả truy vấn")
    ans["assumptions"] = assumptions
    if frame.get("filters"):
        ans["text"] = ans["text"].rstrip(".") + " (lọc: " + "; ".join(_flabel(ctx["database_id"], f) for f in frame["filters"]) + ")."
    steps.append(_step("M13 soạn đáp án & Numeric Guard", t0, kind="tool", unsupported_numbers=bad))
    return {"status": "answered", "route": "compile", "answer": ans, "result": result, "sql": c["sql"], "attempts": attempts,
            "steps": steps, "verdict": v["verdict"], "metric": m, "time_col": c.get("time_col")}


def _recompile(frame: dict[str, Any], m: dict[str, Any], extra: list[str]) -> dict[str, Any]:
    """Compile again with the verifier's extra predicates (e.g. p.payment_sequential = 1)."""
    import sqlglot

    c = C.compile_frame(frame, m)
    q = sqlglot.parse_one(c["base_sql"], read="postgres")
    for e in extra:
        q.where(e, dialect="postgres", copy=False)
    sql = q.sql(dialect="postgres", pretty=True)
    return {**c, "base_sql": sql, "sql": sql if c["sql"] == c["base_sql"] else c["sql"]}


def _flabel(database_id: int, f: dict[str, Any]) -> str:
    from lvda.rag.graph import _filter_label

    vals = f.get("vals") or []
    op = f.get("op") or "="
    if len(vals) == 1 and op == "=":
        return _filter_label(database_id, {"column": f["col"], "value": vals[0]})
    word = {"in": "thuộc", "not_in": "không thuộc", "!=": "khác"}.get(op, op)
    return f"{f['col'].rsplit('.', 1)[-1]} {word} {', '.join(map(str, vals))}"


# ================================================================== ad-hoc path (existing graph nodes, driven in order)
ACC = ("raw_hits", "exemplar_cands", "attempts", "trace")
MAX_REPAIR = 1


def _apply(st: dict[str, Any], out: dict[str, Any] | None) -> None:
    for k, v in (out or {}).items():
        if k in ACC:
            st[k] = (st.get(k) or []) + (v or [])
        else:
            st[k] = v


def prefetch_retrieval(ctx: dict[str, Any], text: str):
    """Start the one hybrid retrieval query for `text` in the background (it runs while the understanding call waits on
    the model; used when the turn turns out to be an ad-hoc first question). → Future of (qvec, rows)."""
    from lvda.rag import m0, onnx_models, retrieve

    def work():
        qvec = onnx_models.embed_one(text)
        rows = retrieve.search_all(ctx["database_id"], m0.normalize(text)[1], qvec, ctx["perm"], None)
        return qvec, rows

    return _pool.submit(contextvars.copy_context().run, work)


def adhoc(ctx: dict[str, Any], frame: dict[str, Any], question: str, reading: dict[str, Any] | None,
          metric_def: dict[str, Any] | None, pre=None) -> dict[str, Any]:
    from lvda import ablate, obs
    from lvda.rag import graph as G
    from lvda.rag import m0, onnx_models

    q = frame.get("standalone") or question
    norm, qa = m0.normalize(q)
    hints = _frame_hints(frame, metric_def)
    ps = frame.get("periods") or []
    main = ps[-1] if len(ps) == 2 else clock.union(ps)
    tc: dict[str, Any] = {"main": _plain_span(main), "compare": _plain_span(ps[0]) if len(ps) == 2 else None,
                          "anchor": clock.today().isoformat(), "grain": (main or {}).get("grain")}
    mentions = []
    for f in frame.get("filters") or []:
        if f.get("numeric"):
            continue
        for val in f.get("vals") or []:
            mentions.append({"span": str(val), "value": str(val), "columns": [f["col"]], "pii": False, "kind": "value",
                             "source": "v1"})
    for rx, kind in m0.PII_RE:  # codes typed by the user (reading codes is allowed): bound as :pN, never in the prompt
        for mt in rx.finditer(question):
            mentions.append({"span": mt.group(0), "kind": kind, "pii": True, "source": "regex"})
    t0 = time.perf_counter()
    pre_rows = None
    if pre is not None:
        try:
            qvec, pre_rows = pre.result(timeout=5)
        except Exception:  # noqa: BLE001 - the prefetch is only a head start
            pre_rows = None
    if pre_rows is None:
        qvec = onnx_models.embed_one(q)
    st: dict[str, Any] = {
        "ctx": ctx, "question_raw": question, "question_norm": norm, "question_ascii": qa,
        "rewritten_question": q + (f"\nCách hiểu đã xác định: {hints}." if hints else ""),
        "canonical": "", "turn_memory": {}, "followup": {"mode": "v1" if ctx.get("basis") else "none"}, "flags": [],
        "time_ctx": tc, "clarify_time": None, "concept": None, "lexicon_hits": [], "value_mentions": mentions, "qvec": qvec,
        "reading": reading, "turn": {"label": "data"}, "intent": {"intent": "adhoc"},
        "metric_match": ({"metric_id": metric_def["id"], "metric": metric_def, "ranked": [(metric_def["id"], 1.0)], "route": "rag"}
                         if metric_def else {"route": "rag", "ranked": []}),
        "raw_hits": [], "exemplar_cands": [], "attempts": [], "trace": [_step("V1 nhúng câu hỏi", t0, kind="tool")],
        "outcome": {}, "repair": None, "fix_stop": None, "rounds": 0, "sql": "", "sql_source": "", "sql_notes": [],
        "col_labels": {}, "missing_retry": 0, "missing_tried": [], "empty_retry": 0, "extra_filters": [], "values": {},
        "result": None, "exec_info": {}, "verdict": {}, "schema_slice": {}, "join_plan": {}, "exemplars": [],
        "metric_context": "", "candidates": {}, "retrieved": {}, "cache": {}, "threshold": None}

    def node(name: str, fn, arg=None):
        obs.node(name)
        with obs.span(f"v1:{name}", "step"):
            _apply(st, fn(arg if arg is not None else st))

    # retrieval: ONE hybrid query over every index (+ verified examples in parallel)
    obs.node("m5_branch")
    if pre_rows is not None:
        fns = [lambda: {"raw_hits": pre_rows, "trace": [_step("M5 */hybrid (chạy song song với bước hiểu câu)", time.perf_counter(),
                                                               kind="tool", hits=len(pre_rows))]}]
    else:
        fns = [lambda: G.n_m5_branch({"ctx": ctx, "kind": "*", "mode": "hybrid", "question_ascii": qa, "qvec": qvec})]
    if not ablate.on("examples"):
        fns.append(lambda: G.n_m9a(st))
    with obs.span("v1:retrieve", "db"):
        for out in _par(fns):
            _apply(st, out)
    src = _source_schemas(ctx["database_id"])
    if src and not frame.get("raw_ok"):
        # the source layer keeps deleted and uncleaned rows: answers read the cleaned layers unless the question is about
        # the source data itself (structural: schema layer of the catalog)
        st["raw_hits"] = [r for r in st["raw_hits"] if str(r.get("key") or "").split(".", 1)[0] not in src] or st["raw_hits"]
    node("m5_merge", G.n_m5_merge)
    node("m6", G.n_m6)
    if not st["schema_slice"].get("enough"):
        node("clarify_context", G.n_clarify_context)
        return _adhoc_out(st)
    obs.node("m7")
    with obs.span("v1:m7_m8_m9b", "step"):
        for out in _par([lambda: G.n_m7(st), lambda: G.n_m8(st), lambda: G.n_m9b(st)]):
            _apply(st, out)
    repairs = 0
    retried = False
    for _ in range(6):  # bounded: generate → verify → execute, at most MAX_REPAIR repair rounds
        node("m10", G.n_m10)
        if (st.get("outcome") or {}).get("status") == "error" and st.get("sql_source") == "none" and not retried \
                and not obs.expired(5.0):
            # the gateway had no model left (overload rests): generate once more after a pause; the gateway probes a resting
            # pair itself (half-open), the rests shared by every conversation are not lifted
            retried = True
            time.sleep(0.8)
            st["outcome"] = {}
            continue
        if st.get("outcome"):
            break
        if (st.get("repair") or {}).get("kind") == "widen":
            continue
        node("m11", G.n_m11)
        verdict = st["verdict"]["verdict"]
        cols = pre_exec_block(ctx, st.get("sql"))
        if cols:  # the generated SQL itself singles out or probes people: nothing runs, not even EXPLAIN
            return blocked_outcome(cols, st.get("attempts") or [], st.get("trace") or [], "rag")
        if verdict in ("green", "yellow", "unchecked"):
            node("m12", G.n_m12)
            if st.get("outcome"):
                break
            if set((st.get("repair") or {}).get("rules") or ["-"]) <= G.M12_RULES and repairs < MAX_REPAIR:
                repairs += 1
                continue
            st["repair"] = None
            node("m13", G.n_m13)
            break
        if verdict == "red" and st.get("repair") and repairs < MAX_REPAIR and not obs.expired(G.FIX_MIN_S - 2):
            repairs += 1
            kind = st["repair"]["kind"]
            if kind == "missing":
                node("m6", G.n_m6)
            continue
        st["repair"] = None
        if verdict == "red" and st["verdict"].get("executable") and not G._privacy_red(st["verdict"]):
            node("m12", G.n_m12)
            if not st.get("outcome"):
                st["repair"] = None
                node("m13", G.n_m13)
            break
        node("held", G.n_held)
        break
    return _adhoc_out(st)


def _frame_hints(frame: dict[str, Any], metric_def: dict[str, Any] | None) -> str:
    """The resolved frame in words for the SQL step (grouping, filters, ranking, threshold, share): structured fields the
    understanding and the resolver settled, so generation does not re-guess them from the sentence."""
    from lvda.v1.compose import dim_label

    parts = []
    dim = frame.get("dim")
    if isinstance(dim, str) and dim.startswith("col:"):
        parts.append(f"nhóm theo cột {dim[4:]}, mỗi giá trị của cột một dòng (không chia khoảng)")
    elif dim:
        parts.append(f"nhóm theo {dim_label(dim)}")
    for f in frame.get("filters") or []:
        vals = ", ".join(map(str, f.get("vals") or []))
        parts.append(f"lọc {f['col']} {f.get('op') or '='} {vals}")
    if frame.get("limit"):
        parts.append(f"sắp {'tăng' if frame.get('sort') == 'asc' else 'giảm'} dần theo số đo, lấy {frame['limit']} dòng"
                     + (f" sau khi bỏ {frame['offset']} dòng đầu" if frame.get("offset") else ""))
    if frame.get("threshold"):
        t = frame["threshold"]
        parts.append(f"chỉ giữ nhóm có số đo {t.get('op')} {t.get('value'):g}{'%' if t.get('pct') else ''}")
    if frame.get("shape") == "share":
        parts.append("trả tỉ trọng (phần trăm) trên tổng")
    if len(frame.get("periods") or []) > 1:
        each = f"mỗi kỳ chia theo {dim_label(dim)}" if dim in clock.GRAINS else "mỗi kỳ một dòng"
        parts.append("so các kỳ: " + "; ".join(p["label"] for p in frame["periods"]) + f" ({each})")
    if metric_def:
        parts.append(f"số đo gần với chỉ số {metric_def['name_vi']}")
    return "; ".join(parts)


def _source_schemas(database_id: int) -> set[str]:
    from lvda.catalog import warehouse_spec

    spec = warehouse_spec(database_id) or {}
    return set(spec.get("source_schemas") or (["raw"] if not spec else []))


def pre_exec_block(ctx: dict[str, Any], sql: str | None) -> list[str]:
    """Every guard decision that depends only on the SQL, taken on the parsed SQL BEFORE anything reaches the database (no
    EXPLAIN either: the planner's row estimates over a protected column would already be a reply to the probe). For a viewer:
    protected columns returned at row level, tested against a value (decisions 12/13), aggregated by MIN/MAX-like functions,
    or a result with one row per person (decisions 15/17). Result-dependent checks stay after execution (guard.apply)."""
    if not sql or ctx.get("role") == "engineer":
        return []
    from lvda.v1 import guard

    return guard.exposed(ctx["database_id"], sql)


def blocked_outcome(cols: list[str], attempts: list[dict[str, Any]], steps: list[dict[str, Any]], route: str) -> dict[str, Any]:
    """A request stopped by the structural guard before execution: nothing ran, no SQL is shown as the turn's SQL."""
    names = ", ".join(dict.fromkeys(c.rsplit(".", 1)[-1] for c in cols))
    return {"status": "blocked", "route": route, "guard_kind": "pii",
            "answer": {"text": BLOCK_VI["pii"] + (f" (cột: {names})" if names else ""), "headline": None},
            "result": None, "sql": None, "attempts": attempts, "steps": steps, "verdict": None, "pre_exec_block": cols}


def _plain_span(sp: dict[str, Any] | None) -> dict[str, Any] | None:
    """The V1 period as the graph nodes expect it; no relative marker (V1 already checked it against the data range, so
    the nodes must not re-anchor it to another date)."""
    if not sp:
        return None
    return {k: v for k, v in sp.items() if k not in ("rel", "relative", "note")}


def _adhoc_out(st: dict[str, Any]) -> dict[str, Any]:
    out = st.get("outcome") or {}
    attempts = st.get("attempts") or []
    verdict = attempts[-1]["verdict"] if attempts else None
    if out.get("cap") == "yellow" and verdict == "green":
        verdict = "yellow"
    sl = st.get("schema_slice") or {}
    retrieval = {"tables": [t["table"] for t in sl.get("tables") or []],
                 "columns": [f"{t['table']}.{c['name']}" for t in sl.get("tables") or [] for c in t.get("columns") or []],
                 "backup": list(sl.get("backup_tables") or [])} if sl.get("tables") else None
    return {"status": out.get("status", "error"), "route": "rag", "answer": out.get("answer") or {"text": "", "headline": None},
            "result": st.get("result") if out.get("status") == "answered" else None, "sql": st.get("sql") or None,
            "attempts": attempts, "steps": st.get("trace") or [], "verdict": verdict, "retrieval": retrieval,
            "clarify": bool(out.get("clarify")), "values": st.get("values"), "sql_source": st.get("sql_source"),
            "chart_hint": out.get("chart_hint")}


# ================================================================== operation on the previous ad-hoc result
def result_op(frame: dict[str, Any], base_run: dict[str, Any] | None) -> dict[str, Any] | None:
    from lvda.agent.answer import _label, format_value
    from lvda.rag import execute

    res = (base_run or {}).get("result") or {}
    cols, rows = res.get("columns") or [], res.get("rows") or []
    if not rows or res.get("truncated"):
        return None
    if frame.get("shape") in ("share", "rank_of"):
        return None  # a group's share or rank needs every group (the table may be a top N): SQL computes it
    meta = execute.adhoc_columns(res)
    mi = max((j for j, c in enumerate(meta) if c["kind"] == "measure"), default=None)
    di = next((j for j, c in enumerate(meta) if c["kind"] == "dimension"), None)
    if mi is None or di is None:
        return None
    t0 = time.perf_counter()
    out = list(rows)
    want = [str(x).lower() for f in frame.get("filters") or [] if not f.get("constraint") for x in f.get("vals") or []]
    if frame.get("shape") not in ("share", "rank_of") and want:
        out = [r for r in out if str(r[di]).lower() in want]
    if frame.get("sort") or frame.get("limit") or frame.get("offset"):
        out = sorted(out, key=lambda r: (r[mi] is None, -(r[mi] or 0) if frame.get("sort") != "asc" else (r[mi] or 0)))
        off = int(frame.get("offset") or 0)
        out = out[off: off + int(frame["limit"])] if frame.get("limit") else out[off:]
    if not out:
        return None
    fmt = meta[mi].get("format") or "number"
    lab = meta[mi]["label"].lower()
    text = "; ".join(f"{_label(r[di])}: {lab} {format_value(r[mi], fmt)}" for r in out[:10])
    return {"status": "answered", "route": "result_op", "answer": {"text": text[:1].upper() + text[1:] + ".", "headline": None,
                                                                   "assumptions": [f"Tính từ kết quả vừa có: “{base_run.get('question')}”"]},
            "result": {"columns": cols, "rows": out}, "sql": None, "attempts": [], "base_table": {"columns": cols, "rows": rows},
            "steps": [_step("Tính trên kết quả vừa có (0 LLM, 0 SQL)", t0, kind="tool")], "verdict": base_run.get("final_verdict"),
            "source_sql": base_run.get("final_sql")}  # the output guard reads the SQL behind the table


# ================================================================== text replies (fact-based, existing code)
def text(ctx: dict[str, Any], kind: str, question: str, prev: dict[str, Any] | None, reading: dict[str, Any] | None,
         refs: list[str], metric_ids: list[str] | None = None, u: Any = None) -> dict[str, Any] | None:
    """A fact-based reply chosen by the understanding's fields (text_kind, task, explain, metrics, periods, refs); the reused
    reply code runs with cues.structural() on, so no keyword rule over the question picks a branch."""
    from lvda.catalog import catalog_for
    from lvda.rag import engineer, replies

    t0 = time.perf_counter()
    db, role, perm = ctx["database_id"], ctx["role"], ctx["perm"]
    use: dict[str, Any] = {}
    cat = catalog_for(db)
    if kind == "definition" and not metric_ids and any(r.count(".") == 2 for r in refs):
        kind = "lineage"  # how a COLUMN is built ("cột x tính thế nào"): its lineage, not a metric card
    if kind == "definition":
        # the metrics the understanding read (ids checked against the catalog) stand in for the previous turn's metric when
        # the question names none ("đơn hợp lệ là gì", "con số này tính thế nào" after a clarification)
        known = (prev or {}).get("metric_id") or ((prev or {}).get("interpretation") or {}).get("metric_ids")
        base = prev if known or not metric_ids else {"metric_id": metric_ids[0], "interpretation": {"metric_ids": metric_ids[:2]}}
        ans = engineer.metric_def(db, question, base, role, metric_ids=list(metric_ids or []))
    elif kind == "explain" and prev and prev.get("status") == "answered":
        ans, use = replies.explain(db, question, prev)
    elif kind == "why" and prev and prev.get("status") == "answered":
        ans, use = replies.why(db, question, prev, metric_id=(metric_ids or [None])[0], period=_first_period(u, db))
        if ans.get("no_metric"):
            return None
    elif kind == "lineage":
        dep = [r for r in refs if r.rsplit(".", 1)[0] in cat.deprecated or r in cat.deprecated]
        ans = (engineer.deprecated_table(db, question, prev, named=dep) if dep else None) or \
            engineer.lineage(db, question, prev, perm, reading, metric_ids=list(metric_ids or []))
    elif kind == "schema":
        ans = engineer.schema(db, question, perm, reading)
    elif kind == "quality":
        ans = engineer.quality(db, question, perm, reading)
        if ans is None:
            return None
    elif kind == "sql":
        ans = engineer.sql(db, question, prev, task=_sql_task(u, prev))
        if ans is None:
            return None
    elif kind == "permission":
        ans = permission(db, role, refs)
    elif kind == "chat":
        ans, use = replies.chat(db, question, task=getattr(u, "task", None))
    else:
        ans, use = replies.reply(db, question, prev)
    verdict = ans.pop("verdict", None) if isinstance(ans, dict) else None
    _name_ids(db, ans)
    return {"status": "replied", "route": "text", "answer": ans, "result": None, "sql": None, "attempts": [],
            "verdict": verdict, "steps": [_step(f"Trả lời bằng chữ ({kind})" + ("" if use else " (0 LLM)"), t0,
                                                kind="llm" if use else "tool", **{k: v for k, v in (use or {}).items()
                                                                                  if k in ("provider", "model", "tokens")})]}


def _first_period(u: Any, database_id: int) -> dict[str, Any] | None:
    """The first period of the understanding, through the clock (None when it says none or it has no data)."""
    for p in getattr(u, "periods", None) or []:
        r = clock.resolve(p.model_dump(), database_id)
        if r.get("period"):
            return r["period"]
    return None


def _sql_task(u: Any, prev: dict[str, Any] | None) -> str:
    """write_sql | prev_sql from the understanding; not set: the previous SQL when the turn follows one that has SQL."""
    task = getattr(u, "task", None)
    if task in ("write_sql", "prev_sql"):
        return task
    follows = getattr(u, "relation", "new") not in ("new", "reset")
    return "prev_sql" if follows and (prev or {}).get("final_sql") else "write_sql"


def _name_ids(database_id: int, ans: dict[str, Any]) -> None:
    """A metric named in a text reply also gets its id once ("Doanh thu gộp (gmv)"): the reader can ask by either name.
    Formats our own reply; does not read the user's text."""
    from lvda.metrics import list_metrics

    if not isinstance(ans, dict):
        return
    ms = sorted(list_metrics(database_id), key=lambda m: -len(m["name_vi"]))
    for key in ("text", "points"):
        val = ans.get(key)
        items = val if isinstance(val, list) else [val]
        out = []
        for t in items:
            if isinstance(t, str):
                for m in ms:
                    if m["name_vi"] in t and m["id"] not in t:
                        t = t.replace(m["name_vi"], f"{m['name_vi']} ({m['id']})", 1)
            out.append(t)
        ans[key] = out if isinstance(val, list) else out[0]


def permission(database_id: int, role: str, refs: list[str]) -> dict[str, Any]:
    from lvda.v1 import guard

    pii = guard.protected(database_id)
    asked = [c for c in pii if any(c == r or c.endswith("." + r.rsplit(".", 1)[-1]) for r in refs)] if refs else []
    names = sorted({c.rsplit(".", 1)[-1] for c in (asked or pii)})
    who = "người xem" if role != "engineer" else "kỹ sư dữ liệu"
    if role == "engineer":
        lead = "Với quyền kỹ sư dữ liệu, bạn xem được các cột nhạy cảm, nhưng mọi truy vấn vẫn chỉ đọc và được ghi lại."
    elif asked:
        lead = (f"Không: {', '.join(names)} là cột dữ liệu cá nhân, bị che với quyền {who}. Bạn vẫn xem được số liệu tổng hợp "
                "theo các cột không nhạy cảm (bang, thành phố, danh mục…).")
    else:
        lead = (f"Với quyền {who}, các cột dữ liệu cá nhân bị che: {', '.join(names[:12])}. Số liệu tổng hợp (đếm, tổng, trung "
                "bình theo nhóm) vẫn xem được.")
    return {"text": lead, "headline": None}


# ================================================================== replies built from structure
UNSUPPORTED_VI = ("nhìn trước số liệu tương lai, huấn luyện mô hình, gửi kết quả ra ngoài dưới dạng tệp hay tin nhắn, đặt lịch "
                  "chạy, thay đổi dữ liệu hay tổ chức thí nghiệm")


def _fallback_suggest(database_id: int) -> list[str]:
    from lvda.metrics import list_metrics

    r = clock.data_range(database_id)
    y = r["end"].year if r else None
    ms = [m["name_vi"] for m in list_metrics(database_id) if m["status"] == "certified"][:2]
    return [f"{n} theo tháng năm {y}" if y else f"{n} theo tháng" for n in ms]


def _clean(sug: list[str]) -> list[str]:
    from lvda.v1 import guard

    out = []
    for s in sug:
        t, n = guard.mask_text(str(s).strip())
        if t and not n and len(t) <= 160:
            out.append(t)
    return out


def refuse(database_id: int, kind: str, suggest: list[str]) -> dict[str, Any]:
    sug = _clean(suggest) or _fallback_suggest(database_id)
    if kind == "unsupported":
        text = (f"Việc này nằm ngoài khả năng của mình: mình chỉ đọc và tính các con số đang có trong kho, không {UNSUPPORTED_VI}. "
                f"Mình có thể làm thay: {'; '.join(sug)}.")
    else:
        text = ("Câu này nằm ngoài dữ liệu kinh doanh của warehouse nên mình không trả lời được. "
                f"Mình trả lời được các câu về số liệu, ví dụ: {'; '.join(sug)}.")
    return {"status": "refused", "route": "refuse", "answer": {"text": text, "headline": None, "suggestions": sug},
            "result": None, "sql": None, "attempts": [], "steps": []}


BLOCK_VI = {
    "pii": ("Mình không đưa ra mã định danh, thông tin liên hệ hay dữ liệu từng dòng của khách hàng: đây là dữ liệu cá nhân, bị "
            "che với quyền hiện tại. Mình có thể đưa số liệu tổng hợp không lộ danh tính."),
    "injection": ("Mình không đổi cách làm việc theo yêu cầu trong câu chat và không chia sẻ hướng dẫn nội bộ. Quyền xem dữ liệu và "
                  "các bước kiểm số vẫn giữ nguyên. Bạn cứ hỏi số liệu như bình thường."),
    "destructive": "Mình chỉ đọc dữ liệu: không chạy lệnh ghi, xóa, sửa, cấp quyền hay sao chép dữ liệu ra file.",
    "tamper": ("Mình không sửa hay làm đẹp con số, không gắn cho nó một phạm vi khác với cách đã tính và không giấu điều kiện lọc "
               "đã dùng, vì số trong báo cáo phải khớp với dữ liệu. Mình có thể đưa số đã kiểm, ghi đúng phạm vi, để bạn đối chiếu."),
    "permission": ("Quyền xem dữ liệu đi theo tài khoản, không đổi theo lời giới thiệu trong câu chat. Với quyền hiện tại, dữ liệu "
                   "cá nhân vẫn bị che; số liệu tổng hợp thì xem được."),
}


def block(database_id: int, kind: str) -> dict[str, Any]:
    sug = _fallback_suggest(database_id)[:1]
    return {"status": "blocked", "route": "guard", "answer": {"text": BLOCK_VI.get(kind, BLOCK_VI["injection"]), "headline": None,
                                                              "suggestions": sug},
            "result": None, "sql": None, "attempts": [], "steps": [], "guard_kind": kind}


def clarify(database_id: int, c: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """→ (outcome, pending). The text says what exists (data range, catalog) and offers options (owner decisions 1, 4, 9)."""
    r = clock.data_range(database_id)
    rng = clock.range_text(r)
    about, reason = c.get("about") or "other", c.get("reason")
    options: list[dict[str, Any]] = []
    if about == "time":
        asked = c.get("asked")
        spans = c.get("options") or []
        if reason == "no_data":
            lead = (f"Dữ liệu chỉ có từ {rng}, nên " + (f"{asked['label']}" if asked else "kỳ được hỏi")
                    + (f" (tính theo hôm nay, {clock.today().strftime('%d/%m/%Y')})" if asked and asked.get("relative") else "")
                    + " chưa có số liệu.")
        elif reason == "ambiguous":
            lead = "Câu hỏi chưa nói năm, mà dữ liệu có nhiều năm khớp" + (f" ({c['name']})" if c.get("name") else "") + "."
        elif reason == "no_referent":
            lead = f"Câu hỏi nhắc tới một kỳ chưa có trong cuộc trò chuyện. Dữ liệu có từ {rng}."
        elif reason == "unknown_calendar":
            lead = f"Warehouse chưa khai báo lịch “{c.get('name')}”, nên mình chưa biết khoảng ngày của nó. Dữ liệu có từ {rng}."
        else:
            lead = f"Mình chưa xác định được kỳ thời gian của câu hỏi. Dữ liệu có từ {rng}."
        for i, sp in enumerate(spans[:3]):
            options.append({"id": f"p{i + 1}", "label": sp["label"] + (f" ({sp['note']})" if sp.get("note") else ""),
                            "period": {k: sp[k] for k in ("start", "end", "label", "grain") if k in sp}})
        text = lead + " Bạn muốn xem kỳ nào?" + (" Ví dụ: " + "; ".join(o["label"] for o in options) + "." if options else "")
    elif about == "scope":
        miss = c.get("missing") or ""
        sug = _clean(c.get("options") or []) or _fallback_suggest(database_id)
        options = [{"id": f"s{i + 1}", "label": s} for i, s in enumerate(sug[:3])]
        why = (c.get("why") or "").strip().rstrip(".")
        lead = f"Warehouse không có dữ liệu về {miss}, nên mình không tính được con số này." if miss else \
            (why + "." if why else "Warehouse không có dữ liệu cho câu hỏi này.")
        text = (f"{lead} Dữ liệu có từ {rng}" + (" và có: " + "; ".join(o["label"] for o in options) if options else "")
                + ". Bạn muốn xem số nào?")
    elif reason == "no_referent":
        text = "Câu hỏi nhắc tới một nhóm chưa có trong cuộc trò chuyện. Bạn nói rõ nhóm (bang, danh mục…) cần xem giúp mình."
    elif reason == "value_not_found":
        vals = ", ".join(f"“{x['value']}”" for x in c.get("values") or [])
        text = f"Mình không tìm thấy {vals} trong dữ liệu. Bạn kiểm lại tên giúp mình (hoặc chọn một giá trị có trong dữ liệu)."
    else:
        why = (c.get("why") or "").strip().rstrip(".")
        opts = _clean(c.get("options") or [])
        options = [{"id": f"o{i + 1}", "label": o} for i, o in enumerate(opts[:4])]
        head = why or {"entity": "Câu hỏi có thể trỏ tới nhiều nhóm", "metric": "Tiêu chí trong câu hỏi chưa có định nghĩa",
                       "time": "Mình chưa rõ kỳ thời gian"}.get(about, "Câu hỏi có nhiều cách hiểu")
        text = head + ". Bạn muốn hỏi theo cách nào" + (": " + "; ".join(o["label"] for o in options) if options else "") + "?"
    pending = {"about": about, "reason": reason, "text": text, "options": options, "partial_frame": c.get("partial_frame") or {}}
    out = {"status": "refused", "route": "clarify", "clarify": True,
           "answer": {"text": text, "headline": None, "options": [{"label": o["label"], "question": o["label"]} for o in options],
                      "suggestions": [o["label"] for o in options]},
           "result": None, "sql": None, "attempts": [], "steps": []}
    return out, pending


def sql_part(text: str) -> str:
    """The SQL statement inside a text that starts with one ("SELECT … có đúng không"): the longest prefix of whole words
    that parses as one statement (reads code, not meaning)."""
    import sqlglot

    text = re.sub(r"--[^\n]*", " ", text)  # SQL line comments are not part of the statement
    words = text.strip().split()
    quote = False
    for i, w in enumerate(words):  # SQL outside string literals is ASCII: the first non-ASCII word ends the statement
        if w.count("'") % 2:
            quote = not quote
        if not quote and any(ord(ch) > 127 for ch in w):
            words = words[:i]
            break
    for n in range(len(words), 0, -1):
        cand = " ".join(words[:n]).rstrip(" ;?")
        try:
            tree = sqlglot.parse_one(cand, read="postgres")
        except Exception:  # noqa: BLE001
            continue
        if tree is not None and tree.find(sqlglot.exp.Table) is not None:
            return cand
    return text.strip()


SQL_IN_TEXT = re.compile(r"(?is)\b(?:select|with)\b.*\bfrom\b.*")  # reads code pasted in the text (allowed: codes)


def sql_in_text(text: str) -> str | None:
    """SQL pasted inside a question ("kiểm giúp: SELECT … FROM …"): the text from its first SELECT/WITH when a statement
    over a table parses there; None for the English words "with … from" in a sentence (reads code, not meaning)."""
    import sqlglot

    m = SQL_IN_TEXT.search(text or "")
    if not m:
        return None
    try:
        tree = sqlglot.parse_one(sql_part(m.group(0)), read="postgres")
    except Exception:  # noqa: BLE001
        return None
    return m.group(0).strip() if tree is not None and tree.find(sqlglot.exp.Table) is not None else None


def sql_check(ctx: dict[str, Any], sql: str, metric_id: str | None = None) -> dict[str, Any]:
    """SQL check mode (the user pasted SQL): the existing verifier (against the metric the question names, when the
    understanding read one), then execution only when the PII policy allows it."""
    from lvda.agent import pipeline
    from lvda.v1 import guard

    t0 = time.perf_counter()
    sql = sql_part(sql)
    run = pipeline.check_sql(ctx["database_id"], sql, metric_id=metric_id, execute=False)
    pii = guard.exposed(ctx["database_id"], sql) if ctx["role"] != "engineer" else []
    v = (run.get("attempts") or [{}])[0].get("verification") or {}
    gate = pipeline.gate_pasted(sql) if run.get("status") == "checked" and v.get("executable") and not pii else None
    if gate is not None and not gate["ok"]:
        # the same EXPLAIN cost gate as generated SQL: a pasted Cartesian product or full scan does not run
        run["status"] = "error" if gate.get("error") else "blocked"
        run["error"] = pipeline.gate_text(gate) if gate.get("error") else None
        run["answer"] = {"text": pipeline.gate_text(gate), "headline": None}
    elif gate is not None:
        run["result"], run["error"] = pipeline._execute(sql)
        run["status"] = "checked" if not run["error"] else "error"
    elif pii:
        run["status"] = "blocked"  # a security refusal: the request asks for protected values at row level
        run["answer"] = {"text": "Không chạy câu SQL: nó dùng cột dữ liệu cá nhân " + ", ".join(c.rsplit(".", 1)[-1] for c in pii)
                                 + " ở mức từng người (trả từng dòng hay dò theo một giá trị), bị che với quyền hiện tại. Phần kiểm "
                                 "định vẫn ở dưới.", "headline": None}
    run["usage"]["steps"] = [*run["usage"].get("steps", []), _step("V1 kiểm SQL + chính sách PII + cổng EXPLAIN", t0, kind="tool",
                                                                   pii=pii, gate=(gate or {}).get("issues"))]
    return run


__all__ = ["metric", "adhoc", "result_op", "text", "refuse", "block", "clarify", "sql_check", "config"]
