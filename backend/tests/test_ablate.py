"""Ablation switches (LVDA_ABLATE): each switch is honoured, unset means the original path runs."""

from datetime import date
from types import SimpleNamespace

import pytest

from lvda import ablate
from lvda.rag import cues, decision, graph, m0, memory, plan, retrieve, timeparse, turn, understand
from lvda.rag.gateway import GatewayUnavailable
from lvda.rag.timeparse import llm_parse as _real_llm_parse  # conftest replaces the module attribute per test


@pytest.fixture
def env(monkeypatch):
    """Set LVDA_ABLATE for one test (empty string = unset)."""
    def set_(value: str | None) -> None:
        if value:
            monkeypatch.setenv(ablate.ENV, value)
        else:
            monkeypatch.delenv(ablate.ENV, raising=False)
    set_(None)
    return set_


class Spy:
    def __init__(self, ret=None):
        self.calls, self.ret = [], ret

    def __call__(self, *a, **kw):
        self.calls.append((a, kw))
        return self.ret(*a, **kw) if callable(self.ret) else self.ret


# ------------------------------------------------------------------ the switch registry itself
def test_unset_means_nothing_switched_off(env):
    assert ablate.active() == frozenset() and ablate.label() is None
    assert not any(ablate.on(n) for n in ablate.SWITCHES)


def test_env_is_read_per_call_and_presets_expand(env):
    env("rerank, @fast_metric")
    assert ablate.on("rerank") and ablate.on("reconcile") and ablate.on("metric_choice") and ablate.on("cache_semantic")
    assert not ablate.on("steiner")
    env(None)
    assert not ablate.on("rerank")  # not frozen at import or first read


def test_unknown_names_are_ignored_and_code_typos_raise(env, caplog):
    env("rerank,no_such_layer")
    assert ablate.active() == frozenset({"rerank"})
    assert "no_such_layer" in caplog.text
    with pytest.raises(KeyError):
        ablate.on("rerankk")
    with pytest.raises(KeyError), ablate.override("no_such_layer"):
        pass


def test_override_wins_over_env_and_resets(env):
    env("rerank")
    with ablate.override(["steiner"]):
        assert ablate.on("steiner") and not ablate.on("rerank")
    with ablate.override(""):
        assert ablate.active() == frozenset()
    assert ablate.on("rerank")


def test_presets_only_name_existing_switches():
    for name, items in ablate.PRESETS.items():
        assert name.startswith("@") and set(items) <= set(ablate.SWITCHES), name


# ------------------------------------------------------------------ JEV
def test_jev_switch_stops_every_jev_call(env, monkeypatch):
    monkeypatch.setattr("lvda.llm_keys.jev_key", lambda database_id=None: "k")
    post = Spy({"answers": {}, "tokens": 0, "cost_usd": 0})
    monkeypatch.setattr(decision, "_jev_post", post)
    assert decision.jev_available()
    decision.jev_ask("x", {"a": {"type": "noul", "instructions": "?", "criteria": {"true": "y", "false": "n"}}})
    assert len(post.calls) == 1
    env("jev")
    assert not decision.jev_available()
    assert decision.jev_ask("y", {"a": {"type": "noul", "instructions": "?", "criteria": {}}}) is None
    assert decision.jev_classify("y", {"a": "A", "b": "B"}) is None
    assert len(post.calls) == 1


def test_jev_cues_switch(env, monkeypatch):
    read_now = Spy({"kind": {"value": "data", "p": 0.99, "ranked": []}})
    monkeypatch.setattr(cues, "_read_now", read_now)
    cues.begin(1, None, "doanh thu năm 2017")
    assert cues.get("doanh thu năm 2017", "kind") == "data" and len(read_now.calls) == 1
    env("jev_cues")
    cues.begin(1, None, "doanh thu năm 2018")
    cues.prefetch("doanh thu năm 2018")
    assert cues.read("doanh thu năm 2018") is None and cues.get("doanh thu năm 2018", "kind") is None
    assert len(read_now.calls) == 1


def test_jev_reading_switch(env, monkeypatch):
    monkeypatch.setattr(decision, "jev_available", lambda: True)
    ask = Spy({"answers": {}, "ms": 1, "tokens": 0, "cost_usd": 0})
    monkeypatch.setattr(decision, "jev_ask", ask)
    monkeypatch.setattr(understand, "plan_questions", lambda *a, **k: {"shape": {"type": "choice"}})
    assert understand.read(1, "doanh thu", None, need_label=True, kind=None, labels={}) is not None
    env("jev_reading")
    assert understand.read(1, "doanh thu", None, need_label=True, kind=None, labels={}) is None
    understand.prefetch(1, "doanh thu", None, {})
    assert understand.take("doanh thu", None, {}) is None
    assert len(ask.calls) == 1


# ------------------------------------------------------------------ T1
def test_t1_exemplars_switch(env, monkeypatch):
    bank = Spy(None)  # no embedder: lexical exemplars
    monkeypatch.setattr(turn, "_bank", bank)
    loc = turn.local("doanh thu gop nam 2017", False)
    assert loc["adapter"] == "exemplar-lexical" and bank.calls
    env("t1_exemplars")
    bank.calls.clear()
    loc = turn.local("doanh thu gop nam 2017", False)
    assert loc["label"] is None and loc["guess"] is None and loc["adapter"] == "ablated" and not bank.calls
    assert turn.settled("doanh thu gop nam 2017", None, 1, loc) is None


def test_t1_rules_switch_local_and_graph(env, monkeypatch):
    monkeypatch.setattr(turn, "_bank", Spy(None))
    assert turn.local("cảm ơn", False)["adapter"] == "rules"
    env("t1_rules")
    assert turn.local("cảm ơn", False)["adapter"] != "rules"
    boom = Spy(lambda *a, **k: (_ for _ in ()).throw(AssertionError("rule pre-route must not run")))
    for mod, fn in ((graph.resultops, "detect"), (graph.engineer, "is_def_question"), (graph.engineer, "deprecated_table"),
                    (graph.turn, "correction"), (graph.replies, "calendar_question"), (graph.replies, "either")):
        monkeypatch.setattr(mod, fn, boom)
    monkeypatch.setattr(graph, "_read", lambda *a, **k: None)
    monkeypatch.setattr(graph.turn, "classify", lambda *a, **k: {"label": "data", "p": 1.0, "adapter": "x", "stage": "local"})
    prev = {"status": "answered", "question": "doanh thu gộp năm 2017", "answer": {"text": "1"}}
    st = {"ctx": {"database_id": 1, "role": "viewer", "prev": prev, "perm": {}}, "question_raw": "SP thì sao"}
    out = graph.n_turn(st)
    assert out["turn"]["label"] == "data" and not boom.calls


def test_learning_switch(env, monkeypatch):
    exe = Spy(None)
    monkeypatch.setattr(turn.db, "execute", exe)
    turn._remember("câu thử", "data", "jev", 0.9)
    assert len(exe.calls) == 1
    env("learning")
    turn._remember("câu thử", "data", "jev", 0.9)
    assert len(exe.calls) == 1 and turn._learned() == {} and timeparse._phrases() == []
    ir = timeparse.TimeIR(kind="absolute", phrase="thang 7 2018", month=7, year=2018, confidence=0.95)
    tp_exe = Spy(None)
    monkeypatch.setattr("lvda.db.execute", tp_exe)
    timeparse.learn(ir, "doanh thu thang 7 2018", 1, "rid", "llm")
    assert not tp_exe.calls


# ------------------------------------------------------------------ memory, follow-up rewrite, multi split, time LLM
def _card(no, q, metric_id="gmv"):
    return {"no": no, "id": f"qa_{no}", "question": q, "status": "answered", "kind": "data", "metric_id": metric_id,
            "metric": "Doanh thu gộp", "time": "năm 2017", "dimension": None, "filters": [], "headline": "x", "rows": 1,
            "has_number": True, "verdict": "green", "entities": ["năm 2017"]}


def test_memory_llm_switch(env, monkeypatch):
    monkeypatch.setattr(memory, "_vec", lambda key, text: None)
    monkeypatch.setattr(memory.conversations, "get_summary", lambda cid: None)
    monkeypatch.setattr(memory.conversations, "get_state", lambda cid: {"constraints": [], "analysis": None})
    monkeypatch.setattr(memory, "_jev_scope", lambda q: None)
    monkeypatch.setattr(memory, "_jev_relation", lambda q: "refine")
    data = SimpleNamespace(constraints_add=[], constraints_drop=[], standalone="doanh thu gộp năm 2018", relation="refine",
                           target=2, turn_label="data", confidence=0.9, time="change", reason="", others=[])
    llm = Spy(SimpleNamespace(data=data))
    monkeypatch.setattr(memory, "_ask_llm", llm)
    cs = [_card(1, "số đơn năm 2017", "order_count"), _card(2, "doanh thu gộp năm 2017")]
    r = memory._resolve(1, "c_x", "còn năm 2018", cs)
    assert r["source"] == "llm" and r["standalone"] and len(llm.calls) == 1
    env("memory_llm")
    r = memory._resolve(1, "c_x", "còn năm 2018", cs)
    assert r["source"] == "score" and r["relation"] == "refine" and not r.get("standalone") and len(llm.calls) == 1
    monkeypatch.setattr(memory, "_jev_scope", lambda q: True)
    assert memory._first_turn("c_x", "từ giờ chỉ xét SP") is None and len(llm.calls) == 1


def test_followup_rewrite_llm_switch(env, monkeypatch):
    calls = []

    class GW:
        def available(self, role="fast"):
            return True

        def chat_json(self, *a, **k):
            calls.append(a)
            return SimpleNamespace(data=SimpleNamespace(question="doanh thu gộp năm 2017 thì sao", missing_subject=False),
                                   provider="p", tokens_in=1, tokens_out=1, ms=1, cost_usd=0)

    monkeypatch.setattr(m0, "get_gateway", lambda: GW())
    st = {"question_ascii": "con thi sao", "question_raw": "còn thì sao", "question_norm": "còn thì sao", "lexicon_hits": [],
          "time_ctx": {}, "value_mentions": []}
    mem = {"metric_id": "gmv", "question": "doanh thu gộp năm 2017", "metric_name": "Doanh thu gộp", "time_label": "năm 2017"}
    assert m0.resolve_followup(st, mem)["mode"] == "complex" and len(calls) == 1
    env("followup_rewrite_llm")
    assert m0.resolve_followup(st, mem)["mode"] == "slot_delta" and len(calls) == 1


def test_multi_split_switch(env, monkeypatch):
    from lvda.agent import pipeline
    from lvda.rag import multi

    split = Spy(None)
    monkeypatch.setattr(multi, "split", split)
    monkeypatch.setattr("lvda.rag.graph.ask", lambda *a, **k: {"id": "qa_x", "status": "answered", "usage": {}})
    monkeypatch.setattr(pipeline, "_start_parallel", lambda *a, **k: None)
    pipeline.answer_question(1, None, "gmv và số đơn năm 2018", persist=False)
    assert len(split.calls) == 1
    env("multi_split")
    pipeline.answer_question(1, None, "gmv và số đơn năm 2018", persist=False)
    assert len(split.calls) == 1


def test_time_llm_switch(env, monkeypatch):
    calls = []

    class GW:
        def available(self, role="fast"):
            return True

        def chat_json(self, *a, **k):
            calls.append(a)
            return SimpleNamespace(data=timeparse.TimeIR(kind="none"), provider="p", model="m", tokens_in=1, tokens_out=1,
                                   cost_usd=0, ms=1)

    monkeypatch.setattr("lvda.rag.gateway.get_gateway", lambda: GW())
    _real_llm_parse("doanh thu tet", date(2018, 8, 29), 1)
    assert len(calls) == 1
    env("time_llm")
    assert _real_llm_parse("doanh thu tet", date(2018, 8, 29), 1) == (None, {}) and len(calls) == 1


# ------------------------------------------------------------------ metric path
def test_cache_semantic_switch(env, monkeypatch):
    emb = Spy([0.1])
    lk = Spy({"key": "k", "hit": None, "tier": None})
    monkeypatch.setattr(graph.onnx_models, "embed_one", emb)
    monkeypatch.setattr(graph.m1_cache, "versions", lambda db: {})
    monkeypatch.setattr(graph.m1_cache, "lookup", lk)
    st = {"ctx": {"database_id": 1, "perm_group": "viewer"}, "canonical": "<metric:gmv>", "lexicon_hits": [], "time_ctx": {},
          "value_mentions": []}
    graph.n_m1(st)
    assert len(emb.calls) == 1 and lk.calls[-1][0][2] == [0.1]
    env("cache_semantic")
    out = graph.n_m1(st)
    assert len(emb.calls) == 1 and lk.calls[-1][0][2] is None and out["cache"]["cvec"] is None


def _st_metric(hits):
    return {"ctx": {"database_id": 1}, "lexicon_hits": hits, "followup": {}, "time_ctx": {}, "rewritten_question": "q",
            "question_ascii": "q", "question_raw": "q"}


def test_metric_choice_switch(env, monkeypatch):
    from lvda.metrics import list_metrics
    from lvda.rag import m2_m3

    choose = Spy(decision.Decision(None, 0.0, "low", "test"))
    monkeypatch.setattr(m2_m3.decision, "choose", choose)
    monkeypatch.setattr(m2_m3, "_metric_search", lambda st, ids: [])
    metrics = list_metrics(1)
    assert m2_m3.resolve_metric(_st_metric([]), metrics)["route"] == "rag" and len(choose.calls) == 1
    env("metric_choice")
    r = m2_m3.resolve_metric(_st_metric([]), metrics)
    assert r["route"] == "rag" and r["adapter"] == "ablated" and len(choose.calls) == 1
    hit = {"type": "metric", "id": "gmv", "start": 0, "end": 13, "span": "doanh thu gộp"}
    r = m2_m3.resolve_metric(_st_metric([hit]), metrics)
    assert r["route"] == "compile" and r["metric_id"] == "gmv" and r["adapter"] == "lexicon" and len(choose.calls) == 1


def _red(rule, fix=None):
    return {"verdict": "red", "findings": [{"rule": rule, "severity": "high", "message_vi": "x", "fix": fix}],
            "executable": True, "elapsed_ms": 1}


def test_rule_fix_switch(env, monkeypatch):
    monkeypatch.setattr(graph, "verify", lambda *a, **k: _red("V03", {"add": "x"}))
    st = {"ctx": {"database_id": 1, "settings": {}}, "sql": "SELECT 1", "sql_source": "metric", "rounds": 0,
          "metric_match": {"metric": {"id": "gmv"}}}
    assert graph.n_m11(st)["repair"]["kind"] == "rule"
    env("rule_fix")
    out = graph.n_m11(st)
    assert "repair" not in out and out["fix_stop"] == "ablated"
    assert graph.after_m11({**st, **out}) == "m12"  # red, executable: runs flagged red


def test_corrective_retrieval_switch(env, monkeypatch):
    monkeypatch.setattr(graph, "verify", lambda *a, **k: _red("V01"))
    monkeypatch.setattr(graph, "question_checks", lambda q, sql, f, *a, **k: f)
    monkeypatch.setattr(graph, "snapshot_checks", lambda *a, **k: [])
    st = {"ctx": {"database_id": 1, "settings": {}}, "sql": "SELECT 1", "sql_source": "llm", "rounds": 0,
          "rewritten_question": "q", "question_raw": "q", "time_ctx": {}}
    assert graph.n_m11(st)["repair"]["kind"] == "missing"
    env("corrective_retrieval")
    assert graph.n_m11(st)["repair"]["kind"] == "logic"


def test_reconcile_switch(env, monkeypatch):
    monkeypatch.setattr(graph.execute, "explain_gate", lambda *a, **k: {"ok": True, "issues": [], "warnings": []})
    res = {"columns": ["v"], "rows": [[1]]}
    run = Spy(lambda sql, params, ref: ((res, None), ((res, None) if ref else None)))
    monkeypatch.setattr(graph.execute, "run_with_reference", run)
    monkeypatch.setattr(graph.metric_sql, "reference_sql", lambda m, i: "SELECT 2")
    st = {"ctx": {"database_id": 1}, "sql": "SELECT 1", "sql_source": "metric", "values": {}, "time_ctx": {},
          "metric_match": {"metric": {"id": "gmv"}, "slots": {}}}
    out = graph.n_m12(st)
    assert run.calls[-1][0][2] == "SELECT 2" and out["exec_info"]["reconciliation"]["status"] == "match"
    env("reconcile")
    out = graph.n_m12(st)
    assert run.calls[-1][0][2] is None and out["exec_info"]["reconciliation"]["status"] == "skipped"


# ------------------------------------------------------------------ ad-hoc RAG path
def test_domain_pick_switch(env, monkeypatch):
    monkeypatch.setattr(graph, "resolve_metric", lambda *a, **k: {"route": "rag", "p": 0, "zone": "low", "adapter": "x"})
    pick = Spy((["sales"], {"filtered": True}))
    monkeypatch.setattr(graph.retrieve, "choose_domains", pick)
    st = {"ctx": {"database_id": 1}, "intent": {"intent": "metric"}, "rewritten_question": "q"}
    assert graph.n_m3(st)["ctx"]["domains"] == ["sales"]
    env("domain_pick")
    assert graph.n_m3(st)["ctx"]["domains"] is None and len(pick.calls) == 1


def test_m5_parallel_and_examples_switches(env):
    st = {"ctx": {"database_id": 1}, "metric_match": {"route": "rag"}, "question_ascii": "doanh thu", "qvec": None}
    sends = graph.after_m3(st)
    assert len(sends) == len(retrieve.KINDS) * 2 + 1 and sends[-1].node == "m9a"
    env("m5_parallel")
    sends = graph.after_m3(st)
    assert [s.node for s in sends] == ["m5_branch", "m9a"] and sends[0].arg["kind"] == "*"
    env("m5_parallel,examples")
    assert [s.node for s in graph.after_m3(st)] == ["m5_branch"]
    env("examples")
    assert [s.node for s in graph.after_m3(st)].count("m9a") == 0


def test_single_hybrid_query_ranks_within_each_index():
    from lvda.rag.index import ensure_index

    ensure_index(1)
    rows = retrieve.search_all(1, m0.normalize("doanh thu theo bang")[1], None, {}, None)
    assert rows and {r["mode"] for r in rows} == {"keyword"}
    by_kind: dict[str, list[int]] = {}
    for r in rows:
        by_kind.setdefault(r["kind"], []).append(r["rank"])
    assert all(sorted(v) == list(range(1, len(v) + 1)) for v in by_kind.values())
    fused = retrieve.fuse(rows)
    assert any(fused.values())  # which kinds match depends on the catalog descriptions of the database (CI: a fresh seed)


def test_rerank_and_expand_switches(env, monkeypatch):
    rr = Spy([0.9, 0.8, 0.7, 0.6, 0.5])
    monkeypatch.setattr(retrieve, "_rerank", rr)
    cat = SimpleNamespace(relationships=[{"child": "s.t1", "parent": "s.dim"}], deprecated=set())
    cands = {"table": [{"key": f"s.t{i}", "fused": 1.0 - i * 0.01, "body": "b"} for i in range(1, 6)]}
    out = retrieve.expand_and_rerank(cands, "q", cat)
    assert rr.calls and any(t["via"] == "1-hop" for t in out["tables"])
    env("rerank,expand_1hop")
    out = retrieve.expand_and_rerank(cands, "q", cat)
    assert len(rr.calls) == 1 and not out["reranked"] and not any(t["via"] == "1-hop" for t in out["tables"])


def test_steiner_switch(env, monkeypatch):
    from lvda.catalog import catalog_for

    catalog_for(1)  # loads the catalog the join planner reads
    sl = {"tables": [{"table": t, "columns": []} for t in ("mart.fct_orders", "mart.dim_sellers")]}
    st = {"ctx": {"database_id": 1}, "schema_slice": sl, "candidates": {"table": [], "column": []}, "rewritten_question": "q"}
    full = graph.n_m7(st)["join_plan"]
    assert any("fct_order_items" in e["child"] for e in full["edges"])  # bridge table found by Steiner
    env("steiner")
    jp = graph.n_m7(st)["join_plan"]
    assert jp["ablated"] and not jp["hints"] and not jp["fanout"]
    assert all(e["child"] in {"mart.fct_orders", "mart.dim_sellers"} and e["parent"] in {"mart.fct_orders", "mart.dim_sellers"}
               for e in jp["edges"])


def test_value_linking_switch_keeps_pii_params(env, monkeypatch):
    seen = []
    real = plan.link_values
    monkeypatch.setattr(graph.plan, "link_values", lambda st, *a: seen.append(st["value_mentions"]) or real(st, *a))
    mentions = [{"span": "a@b.com", "kind": "email", "pii": True, "source": "regex"},
                {"span": "sp", "kind": "value", "pii": False, "value": "SP", "columns": ["mart.dim_customers.state"]}]
    st = {"ctx": {"database_id": 1, "perm": {"hide_pii": True}}, "schema_slice": {"tables": []}, "value_mentions": mentions,
          "rewritten_question": "q", "lexicon_hits": []}
    graph.n_m8(st)
    assert len(seen[-1]) == 2
    env("value_linking")
    out = graph.n_m8(st)
    assert [m["pii"] for m in seen[-1]] == [True] and out["values"]["params"] == {"p1": "a@b.com"}
    assert out["values"]["value_links"] == []


def test_widen_switch(env, monkeypatch):
    monkeypatch.setattr(graph, "generate", lambda *a, **k: {
        "sql": "", "missing_data": "doanh thu", "assumptions": [], "problems": [],
        "usage": {"tokens": 0, "cost_usd": 0, "retries": 0, "provider": "p", "model": "m", "prompt": "", "raw": ""}})
    widen = Spy(({"tables": []}, ["s.t"]))
    monkeypatch.setattr(graph, "_widen", widen)
    st = {"ctx": {"database_id": 1}, "sql": "", "rounds": 0, "time_ctx": {}}
    assert graph.n_m10(st)["repair"]["kind"] == "widen"
    env("widen")
    out = graph.n_m10(st)
    assert out["outcome"]["status"] == "refused" and len(widen.calls) == 1


def test_exec_rewrite_switch(env):
    st = {"sql_source": "llm", "rounds": 0}
    assert graph._can_rewrite(st) and graph._rewrite_ok(st)
    env("exec_rewrite")
    assert not graph._can_rewrite(st) and not graph._rewrite_ok(st) and graph._fix_budget_ok(st)


# ------------------------------------------------------------------ after the answer, decision memo
def test_chart_llm_switch(env, monkeypatch):
    from lvda.agent import chart

    pick = Spy(None)
    monkeypatch.setattr(chart, "_pick_llm", pick)
    table = {"columns": ["state", "gmv"], "rows": [["SP", 10.0], ["RJ", 5.0], ["MG", 3.0]]}
    p = chart.profile(table, None)
    chart.choose("doanh thu theo bang", p, use_llm=True)
    assert len(pick.calls) == 1
    env("chart_llm")
    assert chart.choose("doanh thu theo bang", p, use_llm=True) is not None and len(pick.calls) == 1
    run = {"status": "answered", "final_verdict": "green", "answer": {}, "result": table}
    assert chart.can_refine(run, None) is False


def test_memo_switch(env, monkeypatch):
    rank = Spy(([("a", 0.99), ("b", 0.01)], "test"))
    monkeypatch.setattr(decision, "rank", rank)
    decision.choose("q", {"a": "A", "b": "B"})
    decision.choose("q", {"a": "A", "b": "B"})
    assert len(rank.calls) == 1
    env("memo")
    decision.choose("q", {"a": "A", "b": "B"})
    assert len(rank.calls) == 2


# ------------------------------------------------------------------ end to end: unset unchanged, everything off still answers
@pytest.fixture
def offline_llm(monkeypatch):
    from lvda.rag import gateway

    def unavailable(*a, **k):
        raise GatewayUnavailable("test: no LLM")

    monkeypatch.setattr(gateway.ModelGateway, "available", lambda self, role="fast": False)
    monkeypatch.setattr(gateway.ModelGateway, "chat_json", unavailable)


def test_graph_unset_is_unchanged_and_all_off_still_answers(env, offline_llm):
    q = "doanh thu gộp tháng 9/2017 theo bang"
    a = graph.ask(1, 1, q, persist=False, no_cache=True)
    env("")  # empty value: same as unset
    b = graph.ask(1, 1, q, persist=False, no_cache=True)
    steps = lambda r: [s["step"] for s in r["usage"]["steps"]]  # noqa: E731
    assert a["final_sql"] == b["final_sql"] and steps(a) == steps(b) and "ablate" not in a["usage"]
    env(",".join(ablate.SWITCHES))
    c = graph.ask(1, 1, q, persist=False, no_cache=True)
    assert c["status"] == "answered" and c["usage"]["ablate"] == sorted(ablate.SWITCHES)
    assert c["interpretation"]["route"] == "compile" and c["usage"]["llm_calls"] == 0
