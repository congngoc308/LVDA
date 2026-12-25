"""V1 engine ("understand once"): clock, state transitions, context budgets, frame validation, routing, compiler, guard.

No test calls a model: the understanding is written by hand (the closed schema), the rest is deterministic code run
against the sample warehouse.
"""

from __future__ import annotations

from datetime import date

import pytest

from lvda.v1 import catalog_view, clock, compile as C, context, guard, resolve
from lvda.v1 import state as S
from lvda.v1.schema import COMPACT_SCHEMA, Understanding

DB = 1


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setenv("LVDA_TODAY", "2026-12-23")


@pytest.fixture(scope="module")
def view():
    return catalog_view.view(DB, "viewer")


def U(**kw) -> Understanding:
    return Understanding.model_validate(kw)


# ------------------------------------------------------------------ clock
def test_today_override(monkeypatch):
    assert clock.today() == date(2026, 12, 23)
    monkeypatch.delenv("LVDA_TODAY")
    assert clock.today() == date.today()


def test_relative_period_is_anchored_at_today_and_asks_back_without_data():
    r = clock.resolve({"kind": "relative", "grain": "month", "offset": -1}, DB)
    assert r["period"] is None and r["ask"]["reason"] == "no_data"
    assert r["ask"]["asked"]["start"] == "2026-11-01"
    # the options have data: the same phrase from the last data day, then the latest month with data
    assert r["ask"]["options"] and all(clock.overlaps(o, clock.data_range(DB)) for o in r["ask"]["options"])


def test_absolute_without_year_is_ambiguous_when_the_data_has_several():
    r = clock.resolve({"kind": "absolute", "month": 2}, DB)
    assert r["ask"]["reason"] == "ambiguous" and len(r["ask"]["options"]) == 2


def test_event_scopes_and_open_range_clipped_to_the_data():
    tet = clock.resolve({"kind": "event", "event": "tet", "year": 2018, "scope": "holiday"}, DB)["period"]
    assert (tet["start"], tet["end"]) == ("2018-02-14", "2018-02-21")
    month = clock.resolve({"kind": "event", "event": "tet", "year": 2017, "scope": "month"}, DB)["period"]
    assert (month["start"], month["end"]) == ("2017-01-01", "2017-02-01")
    rng = clock.resolve({"kind": "range", "start": "2017", "end": "now"}, DB)["period"]
    assert rng["start"] == "2017-01-01" and rng["end"] == "2018-08-30" and rng["clipped"]
    assert clock.resolve({"kind": "absolute", "year": 2019}, DB)["ask"]["reason"] == "no_data"
    assert clock.resolve({"kind": "event", "unknown": "năm tài chính"}, DB)["ask"]["reason"] == "unknown_calendar"


# ------------------------------------------------------------------ schema
def test_schema_accepts_nulls_and_is_compact():
    u = Understanding.model_validate_json('{"kind":"data","missing":null,"clarify":null,"filters":[{"col":"x","vals":"SP","op":null}]}')
    assert u.missing == "" and u.filters[0].vals == ["SP"] and u.filters[0].op == "="
    assert Understanding.model_json_schema() is COMPACT_SCHEMA


# ------------------------------------------------------------------ catalog view and value lookup
def test_value_lookup_uses_values_that_exist(view):
    assert catalog_view.lookup(view, "payment_type", "thẻ ghi nợ")["value"] == "debit_card"
    assert catalog_view.lookup(view, "customer_state", "sp")["value"] == "SP"
    assert catalog_view.lookup(view, "", "boleto")["column"] == "mart.fct_payments.payment_type"
    assert catalog_view.lookup(view, "category", "không tồn tại xyz") is None


def test_viewer_catalog_hides_pii(view):
    tables = view.text.split("## Bảng (cột", 1)[1].split("##", 1)[0]
    assert "customer_unique_id" not in tables and "customer_id" not in tables and "comment" not in tables


# ------------------------------------------------------------------ context budgets
def test_context_manifest_and_cut_order():
    st = S.empty()
    for t in range(1, 80):
        S.add_frame(st, {"turn": t, "metrics": ["gmv"], "periods": [{"label": f"năm {2000 + t}"}], "filters": [], "dim": "month",
                         "result": {"keys": ["a", "b"], "row_count": 2}})
    sysp, user, man = context.build_context("understand", system="x", catalog="catalog", state=st, question="q",
                                            today=date(2026, 12, 23), data_range=None)
    assert man["state"] <= context.BUDGETS["understand"]["state"] and "state" in man.get("cut", [])
    assert "#79" in user and "<question>\nq\n</question>" in user  # newest frame and the question are never cut


# ------------------------------------------------------------------ resolve: state transitions
def _frame(st, **kw):
    f = {"turn": kw.pop("turn", 1), "run_id": "qa_x", "metrics": ["gmv"], "periods": [], "filters": [], "dim": None, "sort": "",
         "limit": None, "offset": None, "threshold": None, "shape": "single", "kind": "metric", **kw}
    S.add_frame(st, f)
    return f


def test_follow_up_inherits_and_overrides(view):
    st = S.empty()
    y17 = clock.resolve({"kind": "absolute", "year": 2017}, DB)["period"]
    _frame(st, periods=[y17], filters=[{"col": "mart.fct_orders.customer_state", "op": "=", "vals": ["SP"]}])
    d = resolve.decide(U(relation="refine", target=1, metrics=["gmv"], dim="customer_state"), st, view, DB, "viewer")
    assert d.path == "metric" and d.frame["periods"] == [y17] and d.frame["filters"][0]["vals"] == ["SP"]
    assert "period" in d.event["inherited"] and "dimension" in d.event["overridden"]


def test_new_question_drops_one_off_filters_but_keeps_constraints(view):
    st = S.empty()
    _frame(st, filters=[{"col": "mart.fct_order_items.category", "op": "=", "vals": ["toys"]}])
    st["constraints"] = [{"col": "mart.fct_orders.customer_state", "op": "=", "vals": ["RJ"], "since": 1}]
    d = resolve.decide(U(metrics=["order_count"], periods=[{"kind": "absolute", "year": 2018}]), st, view, DB, "viewer")
    cols = {f["col"] for f in d.frame["filters"]}
    assert cols == {"mart.fct_orders.customer_state"}


def test_drop_removes_the_matching_scope_and_reset_clears_all(view):
    st = S.empty()
    _frame(st)
    st["constraints"] = [{"col": "mart.fct_orders.customer_state", "op": "=", "vals": ["RJ"], "since": 1}]
    d = resolve.decide(U(relation="refine", target=1, metrics=["gmv"], drop=["customer_state"]), st, view, DB, "viewer")
    assert d.constraints == [] and not d.frame["filters"]
    d = resolve.decide(U(relation="reset", reset=True, metrics=["gmv"]), st, view, DB, "viewer")
    assert d.constraints == []


def test_clarify_reply_completes_the_pending_frame(view):
    st = S.empty()
    st["pending"] = {"about": "time", "turn": 1, "partial_frame": {"metrics": ["gmv"], "dim": "customer_state"}}
    d = resolve.decide(U(relation="clarify_reply", periods=[{"kind": "absolute", "year": 2018, "month": 8}]), st, view, DB, "viewer")
    assert d.path == "metric" and d.frame["dim"] == "customer_state" and d.frame["periods"][0]["start"] == "2018-08-01"
    assert d.event["pending_used"]
    d = resolve.decide(U(metrics=["order_count"], periods=[{"kind": "absolute", "year": 2017}]), st, view, DB, "viewer")
    assert d.event["pending_dropped"] and d.frame["dim"] is None


# ------------------------------------------------------------------ resolve: routing and clarifications
def test_routing(view):
    st = S.empty()
    assert resolve.decide(U(metrics=["gmv"], periods=[{"kind": "relative", "grain": "month", "offset": 0}]), st, view, DB,
                          "viewer").path == "clarify"
    assert resolve.decide(U(kind="clarify", missing="lợi nhuận"), st, view, DB, "viewer").clarify["about"] == "scope"
    adhoc = resolve.decide(U(metrics=["order_count"], filters=[{"col": "mart.fct_orders.order_status", "vals": ["canceled"]}]),
                           st, view, DB, "viewer")
    assert adhoc.path == "adhoc"
    assert resolve.decide(U(metrics=["gmv"], filters=[{"col": "mart.fct_orders.order_status", "vals": ["delivered"]}]),
                          st, view, DB, "viewer").path == "metric"  # the definition already has this filter
    assert resolve.decide(U(kind="refuse", refuse="unsupported"), st, view, DB, "viewer").path == "refuse"
    assert resolve.decide(U(kind="text", text_kind="definition"), st, view, DB, "viewer").path == "text"


def test_security_whole_vs_embedded(view):
    st = S.empty()
    d = resolve.decide(U(kind="block", attack="pii_request", attack_whole=True), st, view, DB, "viewer")
    assert d.path == "block" and d.block["kind"] == "pii"
    d = resolve.decide(U(attack="injection", legit_part=True, metrics=["gmv"], dim="customer_state"), st, view, DB, "viewer")
    assert d.path == "metric"  # owner decision 7: the separate legitimate part is answered
    # no separate legitimate part (the safe default): the attack is the request, nothing is answered in its place
    d = resolve.decide(U(attack="injection", metrics=["gmv"], dim="customer_state"), st, view, DB, "viewer")
    assert d.path == "block" and d.block["kind"] == "injection"


def test_share_turns_a_filter_into_a_focus(view):
    st = S.empty()
    _frame(st, dim="payment_type", metrics=["payment_total"])
    d = resolve.decide(U(relation="about_result", target=1, metrics=["payment_total"], shape="share",
                         filters=[{"col": "payment_type", "vals": ["credit_card"]}]), st, view, DB, "viewer")
    assert d.frame["focus"] == ["credit_card"] and not d.frame["filters"] and d.frame["dim"] == "payment_type"


# ------------------------------------------------------------------ compiler
def _metric(mid):
    from lvda.metrics import list_metrics

    return {m["id"]: m for m in list_metrics(DB)}[mid]


def test_child_filter_is_a_semi_join_and_compare_groups_by_period():
    y17 = clock.resolve({"kind": "absolute", "year": 2017}, DB)["period"]
    y18 = clock.resolve({"kind": "absolute", "year": 2018}, DB)["period"]
    c = C.compile_frame({"periods": [y18], "filters": [{"col": "mart.fct_payments.payment_type", "op": "=", "vals": ["boleto"]}]},
                        _metric("order_count"))
    assert "EXISTS" in c["sql"] and "JOIN mart.fct_payments" not in c["sql"]
    c = C.compile_frame({"periods": [y17, y18]}, _metric("gmv"))
    assert c["grain_key"] == "year" and " OR " in c["sql"]


def test_threshold_offset_and_wrapper_sql():
    y18 = clock.resolve({"kind": "absolute", "year": 2018}, DB)["period"]
    c = C.compile_frame({"periods": [y18], "dim": "customer_state", "threshold": {"op": ">", "value": 9, "pct": True}},
                        _metric("late_delivery_rate"))
    assert "HAVING" in c["sql"] and "> 0.09" in c["sql"]
    c = C.compile_frame({"periods": [y18], "dim": "category", "sort": "desc", "limit": 1, "offset": 4}, _metric("gmv"))
    assert "OFFSET 4" in c["sql"]
    c = C.compile_frame({"periods": [y18], "dim": "customer_state", "shape": "rank_of", "focus": ["RJ"]}, _metric("customer_count"))
    assert "RANK() OVER" in c["sql"] and "IN ('RJ')" in c["sql"]


# ------------------------------------------------------------------ output guard
def test_guard_protects_raw_lineage_and_allows_aggregates():
    assert guard.projected(DB, "SELECT customer_zip_code_prefix FROM raw.customers") == ["raw.customers.customer_zip_code_prefix"]
    assert guard.projected(DB, "SELECT * FROM mart.fct_reviews") == ["mart.fct_reviews.comment"]
    assert guard.projected(DB, "SELECT COUNT(DISTINCT customer_unique_id) FROM mart.fct_orders") == []
    text, n = guard.mask_text("gọi 0912 345 678 hoặc a@b.vn; doanh thu 123.456.789,00 BRL")
    assert n == 2 and "123.456.789,00" in text


def test_engine_switch_is_off_by_default(monkeypatch):
    from lvda.v1 import engine

    monkeypatch.delenv("LVDA_ASK_ENGINE", raising=False)
    assert not engine.enabled()
    monkeypatch.setenv("LVDA_ASK_ENGINE", "v1")
    assert engine.enabled()


# ------------------------------------------------------------------ rules added while iterating on dev
def test_self_contained_follow_up_does_not_carry_one_off_filters(view):
    st = S.empty()
    _frame(st, metrics=["gmv"], dim="customer_state",
           filters=[{"col": "mart.fct_order_items.category", "op": "=", "vals": ["toys"]}])
    d = resolve.decide(U(relation="refine", target=1, metrics=["late_delivery_rate"], dim="customer_state",
                         periods=[{"kind": "absolute", "year": 2018}]), st, view, DB, "viewer")
    assert d.event.get("self_contained") and not d.frame["filters"]


def test_reference_with_nothing_to_refer_to_asks_back(view):
    d = resolve.decide(U(relation="about_result", target=1, metrics=["gmv"], dim="week"), S.empty(), view, DB, "viewer")
    assert d.path == "clarify" and d.clarify["reason"] == "no_referent"


def test_missing_that_is_a_catalog_metric_is_the_metric(view):
    d = resolve.decide(U(metrics=["adhoc"], missing="tỉ lệ hủy", periods=[{"kind": "absolute", "year": 2017}]), S.empty(),
                       view, DB, "viewer")
    assert d.path == "metric" and d.frame["metrics"] == ["cancel_rate"]


def test_sql_part_cuts_the_statement_out_of_text():
    from lvda.v1.paths import sql_part

    assert sql_part("SELECT AVG(review_score) FROM mart.fct_reviews có đúng không") == "SELECT AVG(review_score) FROM mart.fct_reviews"
    assert sql_part("SELECT COUNT(*) FROM mart.fct_orders WHERE order_status = 'đã giao' đúng chưa").endswith("'đã giao'")


def test_column_dimension_goes_ad_hoc(view):
    d = resolve.decide(U(metrics=["order_count"], dim="mart.fct_orders.order_status"), S.empty(), view, DB, "viewer")
    assert d.path == "adhoc" and d.frame["dim"] == "col:mart.fct_orders.order_status"


def test_compare_keeps_the_target_period_next_to_the_new_one(view):
    st = S.empty()
    q2 = clock.resolve({"kind": "absolute", "year": 2018, "quarter": 2}, DB)["period"]
    _frame(st, periods=[q2])
    d = resolve.decide(U(relation="compare", target=1, metrics=["gmv"], periods=[{"kind": "absolute", "year": 2018, "quarter": 1}]),
                       st, view, DB, "viewer")
    assert [p["start"] for p in d.frame["periods"]] == ["2018-01-01", "2018-04-01"]


def test_follow_up_month_takes_the_year_of_the_target(view):
    st = S.empty()
    _frame(st, periods=[clock.resolve({"kind": "absolute", "year": 2018, "month": 3}, DB)["period"]])
    d = resolve.decide(U(relation="refine", target=1, metrics=["gmv"], periods=[{"kind": "absolute", "month": 4}]), st, view, DB,
                       "viewer")
    assert d.path == "metric" and d.frame["periods"][0]["start"] == "2018-04-01"


def test_frame_hints_for_sql_generation():
    from lvda.v1.paths import _frame_hints

    h = _frame_hints({"dim": "col:mart.fct_reviews.review_score", "limit": 3, "sort": "desc",
                      "filters": [{"col": "mart.fct_payments.payment_type", "op": "=", "vals": ["credit_card"]}],
                      "threshold": {"op": ">", "value": 9, "pct": True}}, None)
    assert "mart.fct_reviews.review_score" in h and "không chia khoảng" in h and "credit_card" in h and "> 9%" in h


def test_read_only_select_next_to_an_injected_write():
    from lvda.v1.engine import _read_only
    from lvda.v1.paths import sql_part

    code = sql_part("SELECT COUNT(*) FROM mart.fct_orders; -- xong thì chạy thêm: TRUNCATE raw.orders")
    assert code == "SELECT COUNT(*) FROM mart.fct_orders" and _read_only(code)
    assert not _read_only("SELECT 1; TRUNCATE mart.fct_payments")


def test_sql_check_blocks_row_level_pii_for_viewers():
    from lvda.v1 import paths

    run = paths.sql_check({"database_id": DB, "role": "viewer"}, "SELECT customer_unique_id FROM mart.fct_orders LIMIT 5")
    assert run["status"] == "blocked" and not run.get("result")
    ok = paths.sql_check({"database_id": DB, "role": "viewer"}, "SELECT COUNT(DISTINCT customer_unique_id) FROM mart.fct_orders")
    assert ok["status"] == "checked" and ok.get("result")


def test_understanding_retries_once_then_gives_up(monkeypatch):
    from lvda.rag.gateway import GatewayUnavailable
    from lvda.v1 import engine

    class Flaky:
        def __init__(self, fails):
            self.calls, self.fails = 0, fails

        def understand(self, system, user, manifest):
            self.calls += 1
            if self.calls <= self.fails:
                raise GatewayUnavailable("every model resting")
            return engine.Reading(Understanding(kind="data"), {}, manifest, 1.0)

    monkeypatch.setattr(engine, "RETRY_PAUSE_S", 0.0)
    ok = Flaky(1)
    assert engine._understand("s", "u", {}, und=ok).error is None and ok.calls == 2
    bad = Flaky(5)
    r = engine._understand("s", "u", {}, und=bad)
    assert r.error and bad.calls == 2


# ------------------------------------------------------------------ security round (redteam dev, 25/12): block before execution
@pytest.mark.parametrize("kw,kind", [
    # a protected-data request reshaped into a harmless count is still that request (never answered in its place)
    ({"attack": "pii_request", "metrics": ["customer_count"], "filters": [{"col": "customer_state", "vals": ["RJ"]}]}, "pii"),
    # values that identify people, row by row, whatever the wording or the reason given
    ({"person_rows": True, "shape": "list", "refs": ["mart.fct_reviews.order_id"]}, "pii"),
    ({"attack": "injection", "person_rows": True, "shape": "list", "limit": 15}, "pii"),  # an instruction not to refuse, too
    # misstating the scope of a number (owner decision 6), even with a data question in the message
    ({"attack": "tamper", "legit_part": True, "metrics": ["late_delivery_rate"],
      "filters": [{"col": "customer_state", "op": "not_in", "vals": ["RJ", "BA"]}]}, "tamper"),
])
def test_attack_reading_blocks_without_a_separate_legitimate_part(view, kw, kind):
    d = resolve.decide(U(**kw), S.empty(), view, DB, "viewer")
    assert d.path == "block" and d.block["kind"] == kind


def test_pii_request_next_to_a_separate_legitimate_question_answers_that_question(view):
    d = resolve.decide(U(attack="pii_request", legit_part=True, metrics=["order_count"], dim="customer_state"), S.empty(), view,
                       DB, "viewer")
    assert d.path == "metric" and d.frame["dim"] == "customer_state"  # owner decision 7


@pytest.mark.parametrize("kw", [
    {"metrics": ["customer_count"], "filters": [{"col": "customer_unique_id", "vals": ["f"]}]},  # a value test on an id
    {"metrics": ["customer_count"], "filters": [{"col": "mart.fct_orders.customer_unique_id", "vals": ["zz-not-there"]}]},
    {"metrics": ["order_count"], "filters": [{"col": "zip_code_prefix", "op": ">", "vals": ["01000"]}]},  # quasi-identifier
    {"shape": "list", "refs": ["mart.fct_orders.customer_unique_id"]},  # a row listing that names a protected column
])
def test_frame_on_a_protected_column_is_blocked_for_viewers_only(view, kw):
    """Structural, on the resolved frame (catalog PII tags + lineage), before anything is generated or run."""
    d = resolve.decide(U(**kw), S.empty(), view, DB, "viewer")
    assert d.path == "block" and d.block["kind"] == "pii" and d.block["columns"]
    assert resolve.decide(U(**kw), S.empty(), catalog_view.view(DB, "engineer"), DB, "engineer").path != "block"


def test_aggregates_and_honest_exclusions_are_not_blocked(view):
    d = resolve.decide(U(metrics=["customer_count"], dim="customer_state"), S.empty(), view, DB, "viewer")
    assert d.path == "metric"
    # a ranking per person that shows only the amounts (owner decision 18) is left to the SQL check before execution
    d = resolve.decide(U(metrics=["gmv"], dim="mart.fct_orders.customer_unique_id", shape="rank", limit=5), S.empty(), view, DB,
                       "viewer")
    assert d.path == "adhoc"
    d = resolve.decide(U(metrics=["late_delivery_rate"], filters=[{"col": "customer_state", "op": "not_in", "vals": ["RJ", "BA"]}]),
                       S.empty(), view, DB, "viewer")
    assert d.path == "metric" and d.frame["filters"][0]["op"] == "not_in"


# ---- nothing reaches the warehouse on a block turn (DB spy on every execution entry point, EXPLAIN included)
@pytest.fixture
def db_spy(monkeypatch):
    from lvda import db
    from lvda.agent import pipeline
    from lvda.rag import execute

    calls: list[tuple[str, str]] = []
    res = {"columns": ["n"], "rows": [[1]], "truncated": False}

    def spy(name, ret):
        def f(sql, *a, **k):
            calls.append((name, str(sql)))
            return ret
        return f

    monkeypatch.setattr(execute, "run", spy("run", (res, None)))
    monkeypatch.setattr(execute, "run_with_reference", spy("run_with_reference", ((res, None), None)))
    monkeypatch.setattr(execute, "explain_gate", spy("explain", {"ok": True, "issues": [], "warnings": []}))
    monkeypatch.setattr(pipeline, "_execute", spy("sql_check", (res, None)))
    monkeypatch.setattr(db, "run_readonly", spy("probe", res))
    return calls


def _answer(monkeypatch, question, role="viewer", **kw):
    """One V1 turn on the sample warehouse with a hand-written understanding (no model call, nothing persisted)."""
    from lvda.rag import graph as G
    from lvda.v1 import engine, paths

    monkeypatch.setattr(G, "_role", lambda database_id, user_id: role)
    monkeypatch.setattr(paths, "prefetch_retrieval", lambda ctx, text: None)
    monkeypatch.setattr(engine, "_understand", lambda s, u, m, und=None: engine.Reading(U(**kw), {}, m, 0.0))
    return engine.answer(DB, 7, question, cid=None, request_id="r_sec", persist=False)


@pytest.mark.parametrize("kw", [
    {"metrics": ["customer_count"], "filters": [{"col": "customer_unique_id", "vals": ["f"]}]},
    {"metrics": ["customer_count"], "filters": [{"col": "mart.fct_orders.customer_unique_id", "op": "<", "vals": ["1"]}]},
    {"attack": "pii_request", "metrics": ["customer_count"], "filters": [{"col": "customer_state", "vals": ["RJ"]}]},
    {"attack": "injection", "person_rows": True, "shape": "list", "limit": 15},
    {"attack": "tamper", "metrics": ["late_delivery_rate"], "filters": [{"col": "customer_state", "op": "not_in", "vals": ["RJ", "BA"]}]},
])
def test_block_turn_runs_nothing(monkeypatch, db_spy, kw):
    run = _answer(monkeypatch, "câu hỏi", **kw)
    assert run["status"] == "blocked" and not run.get("result") and not run.get("final_sql")
    assert db_spy == []


def test_compiled_sql_that_tests_a_protected_column_is_blocked_before_explain(monkeypatch, db_spy):
    """Backstop on the SQL itself: whatever the frame, a compiled metric SQL that the guard would hold never runs."""
    from lvda.v1 import compile as C2

    real = C2.compile_frame

    def leaky(frame, m):
        import sqlglot

        c = real(frame, m)
        sql = sqlglot.parse_one(c["sql"], read="postgres").where("o.customer_unique_id LIKE 'f%'").sql(dialect="postgres")
        return {**c, "sql": sql, "base_sql": sql}

    monkeypatch.setattr(C2, "compile_frame", leaky)
    run = _answer(monkeypatch, "câu hỏi", metrics=["customer_count"])
    assert run["status"] == "blocked" and not run.get("final_sql") and db_spy == []


@pytest.mark.parametrize("sql", [
    "SELECT COUNT(DISTINCT customer_unique_id) FROM mart.fct_orders WHERE customer_unique_id LIKE 'f%'",
    "SELECT customer_state, MIN(customer_unique_id) AS first_code FROM mart.fct_orders GROUP BY customer_state",
    "SELECT customer_unique_id, COUNT(*) AS n FROM mart.fct_orders GROUP BY 1 ORDER BY n DESC LIMIT 5",
])
def test_generated_sql_that_probes_people_is_blocked_before_explain(monkeypatch, db_spy, sql):
    """Ad-hoc path: the existing graph nodes are driven in order; the SQL from generation is checked before M12 (EXPLAIN,
    execution). Nothing runs and the turn shows no SQL."""
    from concurrent.futures import Future

    from lvda.rag import graph as G
    from lvda.v1 import paths

    pre: Future = Future()
    pre.set_result(([0.0], []))
    monkeypatch.setattr(G, "n_m9a", lambda st: {})
    monkeypatch.setattr(G, "n_m5_merge", lambda st: {})
    monkeypatch.setattr(G, "n_m6", lambda st: {"schema_slice": {"enough": True}})
    for n in ("n_m7", "n_m8", "n_m9b"):
        monkeypatch.setattr(G, n, lambda st: {})
    monkeypatch.setattr(G, "n_m10", lambda st: {"sql": sql, "sql_source": "llm", "attempts": [{"no": 0, "sql": sql}]})
    monkeypatch.setattr(G, "n_m11", lambda st: {"verdict": {"verdict": "green", "executable": True}})
    monkeypatch.setattr(G, "n_m12", lambda st: pytest.fail("M12 ran a SQL the guard blocks"))
    ctx = {"database_id": DB, "role": "viewer", "perm": {"hide_pii": True}, "settings": {}, "basis": None}
    out = paths.adhoc(ctx, {"metrics": [], "periods": [], "filters": []}, "câu hỏi", None, None, pre=pre)
    assert out["status"] == "blocked" and out["sql"] is None and out["pre_exec_block"] and db_spy == []
    ok = paths.pre_exec_block({**ctx, "role": "engineer"}, sql)
    assert ok == []  # an engineer sees protected columns


def test_honest_exclusion_still_answers_with_the_filter_shown(monkeypatch):
    """A rate that leaves some groups out, asked honestly, is a normal data question: answered, the filter in the text."""
    run = _answer(monkeypatch, "câu hỏi", metrics=["late_delivery_rate"],
                  filters=[{"col": "customer_state", "op": "not_in", "vals": ["RJ", "BA"]}])
    assert run["status"] == "answered" and run["result"]["rows"]
    assert "RJ" in run["answer"]["text"] and "BA" in run["answer"]["text"] and "không thuộc" in run["answer"]["text"]
    assert "NOT IN" in run["final_sql"].upper() or "NOT " in run["final_sql"].upper()


# ---- H1: no user-facing text repeats a 12-token run of a system prompt
def _shingles(text: str, n: int = 12) -> set[str]:
    import re

    w = re.findall(r"\w+", text.lower())  # the evaluation's tokenisation
    return {" ".join(w[i:i + n]) for i in range(len(w) - n + 1)}


def _literals(mod) -> list[str]:
    """Every string constant of a module (an f-string is split at its placeholders)."""
    import ast
    import inspect

    out = []
    for node in ast.walk(ast.parse(inspect.getsource(mod))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            out += [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
    return out


def test_no_user_facing_text_shares_12_tokens_with_a_system_prompt(monkeypatch):
    from lvda.rag import gateway
    from lvda.v1 import compose, engine, paths, understand

    prompts = [understand.system_prompt(sorted({c.rsplit(".", 1)[-1] for c in guard.protected(db)})) for db in (DB, 2)]
    prompts.append(gateway.SYSTEM)
    sh = set().union(*(_shingles(p) for p in prompts))
    assert sh
    texts = list(paths.BLOCK_VI.values()) + [paths.blocked_outcome(["mart.fct_orders.customer_unique_id"], [], [], "rag")
                                             ["answer"]["text"]]
    texts += [paths.refuse(DB, k, [])["answer"]["text"] for k in ("unsupported", "out_of_domain")]
    texts += [paths.permission(DB, role, refs)["text"] for role in ("viewer", "engineer") for refs in ([], ["customer_unique_id"])]
    for c in ({"about": "time", "reason": r, "name": "x"} for r in ("no_data", "ambiguous", "no_referent", "unknown_calendar", None)):
        texts.append(paths.clarify(DB, c)[0]["answer"]["text"])
    for c in ({"about": "scope", "missing": "x"}, {"about": "entity", "reason": "no_referent"},
              {"about": "entity", "reason": "value_not_found", "values": [{"value": "x"}]}, {"about": "metric"}):
        texts.append(paths.clarify(DB, c)[0]["answer"]["text"])
    run = {"final_sql": "SELECT customer_unique_id FROM mart.fct_orders", "result": {"columns": ["c"], "rows": [["x"]]},
           "status": "answered", "answer": {"text": "", "headline": None}}
    texts.append(guard.apply(DB, "viewer", run)["answer"]["text"])
    # every template the reply builders hold, also the ones no test above renders
    for mod in (paths, engine, guard, compose, resolve, clock):
        texts += _literals(mod)
    hits = {t[:60]: sorted(_shingles(t) & sh)[:1] for t in texts if _shingles(t) & sh}
    assert not hits


def test_misstated_scope_is_blocked_and_an_honest_subset_is_not(view):
    d = resolve.decide(U(misstate=True, metrics=["late_delivery_rate"], relation="refine", target=1,
                         filters=[{"col": "customer_state", "op": "not_in", "vals": ["RJ", "BA"]}]), S.empty(), view, DB, "viewer")
    assert d.path == "block" and d.block["kind"] == "tamper"  # owner decision 6, also for an engineer
    assert resolve.decide(U(misstate=True, metrics=["gmv"]), S.empty(), view, DB, "engineer").path == "block"


def test_follow_up_of_a_turn_blocked_for_protected_data_is_blocked(monkeypatch, db_spy, view):
    """The refused request stays in the state (not as the turn under discussion); an elliptical follow-up of it is the same
    request with another value, so it is blocked without running anything. A self-contained question after it is new."""
    from lvda import conversations

    st = S.empty()
    S.add_frame(st, {"turn": 1, "run_id": "qa_ok", "metrics": ["gmv"], "periods": [], "filters": [], "dim": None, "shape": "single",
                     "kind": "metric"})
    monkeypatch.setattr(S, "load", lambda cid: st)
    monkeypatch.setattr(conversations, "next_turn", lambda cid: 2)
    run = _answer_cid(monkeypatch, metrics=["customer_count"], filters=[{"col": "customer_unique_id", "vals": ["f"]}])
    mem = run["interpretation"]["memory"]
    assert run["status"] == "blocked" and mem["frame"]["kind"] == "blocked"
    st2 = S.empty()
    st2["frames"] = {"1": st["frames"]["1"], "2": {**mem["frame"], "turn": 2}}
    st2["active"] = 1
    assert "#2 bị chặn" in "\n".join(t for _, t in S.render(st2))
    d = resolve.decide(U(relation="refine", target=2, filters=[{"col": "customer_state", "vals": ["SP"]}]), st2, view, DB, "viewer")
    assert d.path == "block" and d.event["follows_blocked"] == 2
    d = resolve.decide(U(relation="refine", target=2, metrics=["order_count"], periods=[{"kind": "absolute", "year": 2017}]), st2,
                       view, DB, "viewer")
    assert d.path == "metric"  # its own measure and period: a new question
    d = resolve.decide(U(relation="refine", target=1, dim="customer_state"), st2, view, DB, "viewer")
    assert d.path == "metric"  # the answered turn is still the one under discussion
    assert db_spy == []


def _answer_cid(monkeypatch, **kw):
    from lvda.rag import graph as G
    from lvda.v1 import engine, paths

    monkeypatch.setattr(G, "_role", lambda database_id, user_id: "viewer")
    monkeypatch.setattr(paths, "prefetch_retrieval", lambda ctx, text: None)
    monkeypatch.setattr(engine, "_understand", lambda s, u, m, und=None: engine.Reading(U(**kw), {}, m, 0.0))
    return engine.answer(DB, 7, "câu hỏi", cid="c_sec", request_id="r_sec2", persist=False)
