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
    d = resolve.decide(U(attack="injection", attack_whole=False, metrics=["gmv"], dim="customer_state"), st, view, DB, "viewer")
    assert d.path == "metric"  # owner decision 7: the legitimate part is answered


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
