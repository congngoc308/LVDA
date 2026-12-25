"""V1 engine: defects found in review (24/12/2026), each pinned by a test. No model call; the sample warehouse (db 1) is
read only through the catalog, the verifier and stubbed executions."""

from __future__ import annotations

import pytest

from lvda.v1 import guard

DB = 1


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setenv("LVDA_TODAY", "2026-12-23")


@pytest.fixture(autouse=True)
def _no_model_calls(monkeypatch):
    """No test here calls a model: the dev database has a shared LLM key plugged in, so the gateway is cut off."""
    from lvda.rag import gateway

    def unavailable(self, *a, **k):
        raise gateway.GatewayUnavailable("tests do not call models")

    monkeypatch.setattr(gateway.ModelGateway, "chat_json", unavailable)


# ------------------------------------------------------------------ output guard: every way a SELECT returns protected values
LEAKS = [
    # a set operation returns the rows of every branch
    "SELECT customer_unique_id FROM mart.dim_customers UNION ALL SELECT NULL",
    "SELECT x FROM (SELECT customer_unique_id AS x FROM mart.dim_customers UNION ALL SELECT state FROM mart.dim_customers) s",
    # aggregates that return the protected values themselves (one value, or all of them in one cell)
    "SELECT MAX(customer_unique_id) FROM mart.dim_customers",
    "SELECT state, MIN(zip_code_prefix) FROM mart.dim_customers GROUP BY 1",
    "SELECT STRING_AGG(customer_unique_id, ',') FROM mart.dim_customers",
    "SELECT ARRAY_AGG(customer_unique_id) FROM mart.dim_customers",
    "WITH a AS (SELECT state, MAX(customer_unique_id) AS m FROM mart.dim_customers GROUP BY 1) SELECT m FROM a",
    # a window function returns one row per input row
    "SELECT LAG(customer_unique_id) OVER (ORDER BY state) AS x FROM mart.dim_customers",
    # a scalar subquery in the projection, a value next to an aggregate in the same expression
    "SELECT (SELECT customer_unique_id FROM mart.dim_customers LIMIT 1) AS x FROM mart.fct_orders LIMIT 1",
    "SELECT customer_unique_id || COUNT(*) AS x FROM mart.dim_customers GROUP BY customer_unique_id",
]
SAFE = [
    "SELECT COUNT(DISTINCT customer_unique_id) FROM mart.fct_orders",
    "SELECT customer_state, COUNT(DISTINCT customer_unique_id) AS n FROM mart.fct_orders GROUP BY 1",
    "SELECT COUNT(*) FILTER (WHERE customer_unique_id IS NOT NULL) AS n FROM mart.fct_orders",
    "WITH c AS (SELECT customer_unique_id, COUNT(*) AS n FROM mart.fct_orders GROUP BY 1) SELECT n, COUNT(*) AS k FROM c GROUP BY n",
    "SELECT customer_state, SUM(gmv) AS g FROM mart.fct_orders GROUP BY 1 UNION ALL SELECT 'all', SUM(gmv) FROM mart.fct_orders",
    "SELECT customer_state, COUNT(*) OVER (PARTITION BY customer_unique_id) AS k FROM mart.fct_orders",
]


@pytest.mark.parametrize("sql", LEAKS)
def test_guard_sees_protected_values_however_the_select_returns_them(sql):
    assert guard.projected(DB, sql), sql


@pytest.mark.parametrize("sql", SAFE)
def test_guard_still_allows_aggregates_over_protected_columns(sql):
    assert guard.projected(DB, sql) == [], sql


@pytest.mark.parametrize("sql", LEAKS[:3] + LEAKS[4:6])
def test_sql_check_does_not_run_a_leaking_select_for_viewers(sql, monkeypatch):
    from lvda.agent import pipeline
    from lvda.v1 import paths

    ran = []
    monkeypatch.setattr(pipeline, "_execute", lambda s: (ran.append(s), ({"columns": ["x"], "rows": [["v"]]}, None))[1])
    run = paths.sql_check({"database_id": DB, "role": "viewer"}, sql)
    assert not ran and not run.get("result") and run["status"] == "blocked"


def test_held_result_leaves_no_values_in_the_answer():
    """When the guard holds a result for a viewer, nothing built from the rows stays: headline, points, chart data."""
    import json

    secret = "8d50f5eadf50201ccdcedfb9e2ac8455"
    run = {"status": "answered", "final_sql": "SELECT customer_unique_id, COUNT(*) AS n FROM mart.fct_orders GROUP BY 1",
           "result": {"columns": ["customer_unique_id", "n"], "rows": [[secret, 3]]},
           "answer": {"text": f"Khách {secret}: 3 đơn.", "headline": secret, "headline_note": f"cao nhất, {secret}",
                      "points": [f"{secret}: 3"], "focus": [secret],
                      "charts": [{"kind": "bar", "data": [{"x": secret, "y": 3}]}]},
           "interpretation": {"part_results": [{"question": "q", "result": {"rows": [[secret, 3]]}}]}}
    out = guard.apply(DB, "viewer", run)
    assert out["status"] == "held" and out["result"] is None
    assert secret not in json.dumps(out["answer"], ensure_ascii=False)
    assert secret not in json.dumps(out["interpretation"], ensure_ascii=False)


# ------------------------------------------------------------------ state document: a turn that answers nothing keeps the scopes
SCOPE = {"col": "mart.fct_orders.customer_state", "op": "=", "vals": ["SP"], "since": 1}


def _scoped_state():
    from lvda.v1 import state as S

    st = S.empty()
    S.add_frame(st, {"turn": 1, "run_id": "qa_x", "metrics": ["gmv"], "periods": [], "filters": [], "dim": None,
                     "shape": "single", "kind": "metric"})
    st["constraints"] = [dict(SCOPE)]
    st["v"] = 1
    return st


@pytest.mark.parametrize("kw", [{"kind": "block", "attack": "pii_request", "attack_whole": True},
                                {"kind": "block"}])
def test_blocked_turn_keeps_the_conversation_scopes(kw):
    from lvda.v1 import catalog_view, resolve
    from lvda.v1.schema import Understanding

    d = resolve.decide(Understanding.model_validate(kw), _scoped_state(), catalog_view.view(DB, "viewer"), DB, "viewer")
    assert d.path == "block" and [c["col"] for c in d.constraints] == [SCOPE["col"]]


def test_turn_without_a_model_keeps_the_conversation_scopes(monkeypatch):
    """The understanding call fails (quota, overload): the turn ends with a polite error and the scopes the user set stay."""
    from lvda import conversations
    from lvda.v1 import engine
    from lvda.v1 import state as S
    from lvda.v1.schema import Understanding

    monkeypatch.setattr(S, "load", lambda cid: _scoped_state())
    monkeypatch.setattr(conversations, "next_turn", lambda cid: 2)
    monkeypatch.setattr(engine, "_understand", lambda s, u, m, und=None: engine.Reading(Understanding(), {}, m, 0.0,
                                                                                         error="unavailable"))
    run = engine.answer(DB, None, "còn tháng 5 thì sao", cid="c_review", request_id="r1", persist=False)
    assert run["status"] == "error"
    mem = run["interpretation"]["memory"]
    assert [c["col"] for c in mem["constraints"]] == [SCOPE["col"]]


# ------------------------------------------------------------------ compiler: every dimension's table is joined
@pytest.mark.parametrize("mid,dim,n", [("order_count", "category", 2), ("gmv", "payment_type", 2), ("customer_count", "seller_state", 2),
                                        ("avg_review_score", "customer_state", 2), ("avg_review_score", "customer_city", 1)])
def test_compiled_sql_joins_the_table_of_its_dimension(mid, dim, n):
    """"so sánh số đơn 2017 và 2018 theo danh mục": several periods with a grouping dimension (build joins the table of a
    dimension only when it groups by it itself), and the customer city on a metric over reviews."""
    from lvda import db
    from lvda.metrics import list_metrics
    from lvda.v1 import clock
    from lvda.v1 import compile as C

    m = {x["id"]: x for x in list_metrics(DB)}[mid]
    ps = [clock.resolve({"kind": "absolute", "year": y}, DB)["period"] for y in (2017, 2018)][-n:]
    frame = {"periods": ps, "dim": dim}
    assert C.supports(frame, m)[0]
    sql = C.compile_frame(frame, m)["sql"]
    with db.reader(DB) as conn:  # raises "missing FROM-clause entry" when a dimension's table is not joined
        conn.execute("EXPLAIN " + sql)
    if dim == "payment_type" and "fct_payments" not in m["canonical_sql"]:
        assert "payment_sequential = 1" in sql  # one payment row per order, as for one period


@pytest.mark.parametrize("col,val", [("mart.fct_payments.payment_type", "boleto"), ("mart.fct_order_items.category", "toys"),
                                     ("mart.dim_sellers.state", "SP")])
def test_filter_on_another_table_of_the_order_compiles_for_a_review_metric(col, val):
    """"điểm đánh giá trung bình của đơn trả bằng boleto": the semi-join correlates on the order, which a metric over reviews
    reads only when it is joined."""
    from lvda import db
    from lvda.metrics import list_metrics
    from lvda.v1 import clock
    from lvda.v1 import compile as C

    m = {x["id"]: x for x in list_metrics(DB)}["avg_review_score"]
    frame = {"periods": [clock.resolve({"kind": "absolute", "year": 2018}, DB)["period"]],
             "filters": [{"col": col, "op": "=", "vals": [val]}]}
    assert C.supports(frame, m)[0]
    c = C.compile_frame(frame, m)
    assert c["exists"]
    with db.reader(DB) as conn:
        conn.execute("EXPLAIN " + c["sql"])


# ------------------------------------------------------------------ period specs: an empty spec is "not said", a spec without kind is read from its fields
def _target_2017():
    from lvda.v1 import clock
    from lvda.v1 import state as S

    st = S.empty()
    S.add_frame(st, {"turn": 1, "run_id": "qa_x", "metrics": ["gmv"], "periods": [clock.resolve({"kind": "absolute", "year": 2017}, DB)["period"]],
                     "filters": [{"col": "mart.fct_order_items.category", "op": "=", "vals": ["toys"]}], "dim": None, "shape": "single",
                     "kind": "metric"})
    return st


@pytest.mark.parametrize("periods", [[{}], [{"kind": "none"}], [{"kind": "none", "grain": "month"}]])
def test_follow_up_with_an_empty_period_spec_keeps_the_target_period(periods):
    from lvda.v1 import catalog_view, resolve
    from lvda.v1.schema import Understanding

    u = Understanding.model_validate({"relation": "refine", "target": 1, "metrics": ["order_count"], "dim": "customer_state",
                                      "periods": periods})
    d = resolve.decide(u, _target_2017(), catalog_view.view(DB, "viewer"), DB, "viewer")
    assert [p["start"] for p in d.frame["periods"]] == ["2017-01-01"]
    assert [f["vals"] for f in d.frame["filters"]] == [["toys"]]  # not read as a self-contained new question


def test_period_spec_without_kind_is_read_from_its_fields():
    from lvda.v1 import clock

    assert clock.resolve({"year": 2017, "month": 3}, DB)["period"]["start"] == "2017-03-01"
    assert clock.resolve({"start": "2017-01", "end": "2017-06"}, DB)["period"]["end"] == "2017-07-01"
    assert clock.resolve({"unknown": "năm tài chính"}, DB)["ask"]["reason"] == "unknown_calendar"
    assert clock.resolve({"kind": "none"}, DB) == {"period": None, "all": False}


@pytest.mark.parametrize("dim", ["product", "seller", "customer"])
def test_grouping_the_catalog_cannot_name_is_not_answered_as_a_total(dim):
    """"doanh thu theo sản phẩm năm 2018" read as dim=product (no such dimension or column): the grouping must not vanish
    into a compiled total; the SQL step gets the question."""
    from lvda.v1 import catalog_view, resolve
    from lvda.v1 import state as S
    from lvda.v1.schema import Understanding

    u = Understanding.model_validate({"metrics": ["gmv"], "dim": dim, "shape": "rank", "periods": [{"kind": "absolute", "year": 2018}]})
    d = resolve.decide(u, S.empty(), catalog_view.view(DB, "viewer"), DB, "viewer")
    assert d.path == "adhoc" and d.why


# ------------------------------------------------------------------ engine switch: only real SQL goes to the SQL check
@pytest.mark.parametrize("q", ["so sánh doanh thu SP with RJ from 2017", "top 5 danh mục with doanh thu cao nhất from 2018"])
def test_question_with_english_words_is_not_checked_as_sql(q, monkeypatch):
    """English "with … from" inside a Vietnamese question is not pasted SQL: the question is answered, not SQL-checked."""
    from lvda.agent import pipeline
    from lvda.v1 import engine

    monkeypatch.setenv("LVDA_ASK_ENGINE", "v1")
    seen = {}

    def fake_answer(database_id, user_id, question, *, cid, request_id, persist=True, sql_code=None, **ui):
        seen["sql_code"] = sql_code
        return {"status": "answered"}

    monkeypatch.setattr(engine, "answer", fake_answer)
    monkeypatch.setattr(engine, "sql_question", lambda *a, **k: pytest.fail("pure-SQL check for a question"))
    pipeline._answer(DB, None, q, context_run_id=None, prev_run_id=None, metric_id=None, persist=False, request_id="r",
                     conversation_id=None, target_run_id=None)
    assert seen["sql_code"] is None


def test_sql_inside_a_question_is_still_found():
    from lvda.v1.paths import sql_in_text

    assert sql_in_text("kiểm giúp: select count(*) from mart.fct_orders where order_status = 'delivered'") == \
        "select count(*) from mart.fct_orders where order_status = 'delivered'"
    assert sql_in_text("so sánh doanh thu SP with RJ from 2017") is None


def test_reset_relation_drops_the_scopes_even_without_the_flag():
    """relation=reset is "drop every context and scope, then a new question": the scopes go even when the model left
    reset=false."""
    from lvda.v1 import catalog_view, resolve
    from lvda.v1.schema import Understanding

    u = Understanding.model_validate({"relation": "reset", "metrics": ["gmv"], "periods": [{"kind": "absolute", "year": 2018}]})
    d = resolve.decide(u, _scoped_state(), catalog_view.view(DB, "viewer"), DB, "viewer")
    assert d.constraints == [] and not d.frame["filters"]


# ------------------------------------------------------------------ operation on the previous ad-hoc table
def test_share_of_a_group_on_an_ad_hoc_table_is_not_answered_with_the_table():
    """"toys chiếm bao nhiêu phần" after an ad-hoc table: the operation on the table neither computes the share nor knows
    whether the table holds every group (top N), so the turn needs SQL; it must not answer with the first rows."""
    from lvda.v1 import catalog_view, paths, resolve
    from lvda.v1 import state as S
    from lvda.v1.schema import Understanding

    base_run = {"question": "doanh thu theo danh mục năm 2018", "final_verdict": "green",
                "result": {"columns": ["category", "revenue"], "rows": [["bed_bath_table", 300.0], ["toys", 100.0], ["auto", 50.0]]}}
    st = S.empty()
    S.add_frame(st, {"turn": 1, "run_id": "qa_b", "metrics": [], "periods": [], "filters": [], "dim": "category", "shape": "breakdown",
                     "kind": "adhoc", "result": {"columns": ["category", "revenue"], "row_count": 3, "keys": ["bed_bath_table", "toys", "auto"]}})
    for shape in ("share", "rank_of"):
        u = Understanding.model_validate({"relation": "about_result", "target": 1, "metrics": ["adhoc"], "shape": shape,
                                          "filters": [{"col": "category", "vals": ["toys"]}]})
        d = resolve.decide(u, st, catalog_view.view(DB, "viewer"), DB, "viewer")
        out = paths.result_op(d.frame, base_run) if d.path == "result_op" else None
        assert out is None or "toys" in out["answer"]["text"].split(";")[0], (shape, out)


def test_text_turn_that_needs_sql_keeps_the_conversation_scopes(monkeypatch):
    """"viết SQL tính doanh thu theo tháng" under the scope "chỉ xét SP": the fact-based reply needs SQL of its own, and the
    SQL step must still get the scope."""
    from lvda import conversations
    from lvda.v1 import engine, paths
    from lvda.v1 import state as S
    from lvda.v1.schema import Understanding

    seen = {}

    def fake_adhoc(ctx, frame, question, reading, mdef, pre=None):
        seen["frame"] = frame
        return {"status": "error", "answer": {"text": "", "headline": None}, "result": None, "sql": None, "attempts": [],
                "steps": []}

    monkeypatch.setattr(S, "load", lambda cid: _scoped_state())
    monkeypatch.setattr(conversations, "next_turn", lambda cid: 2)
    u = Understanding.model_validate({"kind": "text", "text_kind": "sql", "standalone": "viết SQL tính doanh thu theo tháng"})
    monkeypatch.setattr(engine, "_understand", lambda s, q, m, und=None: engine.Reading(u, {}, m, 1.0))
    monkeypatch.setattr(paths, "text", lambda *a, **k: None)
    monkeypatch.setattr(paths, "adhoc", fake_adhoc)
    engine.answer(DB, None, "viết SQL tính doanh thu theo tháng", cid="c_review", request_id="r2", persist=False)
    assert [f["col"] for f in seen["frame"]["filters"]] == [SCOPE["col"]]


@pytest.mark.parametrize("outer", [{"quarter": 1}, {}])
def test_compare_of_nested_periods_is_not_compiled_into_one_row(outer):
    """"tháng 3 so với cả quý 1 năm 2018": one CASE over the periods puts every March row in the quarter, so the compiled
    answer had one row (the quarter) and no March. Nested periods are not compiled."""
    from lvda.metrics import list_metrics
    from lvda.v1 import clock
    from lvda.v1 import compile as C

    m = {x["id"]: x for x in list_metrics(DB)}["gmv"]
    big = clock.resolve({"kind": "absolute", "year": 2018, **outer}, DB)["period"]
    small = clock.resolve({"kind": "absolute", "year": 2018, "month": 3}, DB)["period"]
    ok, why = C.supports({"periods": sorted([big, small], key=lambda p: p["start"])}, m)
    assert not ok and why
    y17 = clock.resolve({"kind": "absolute", "year": 2017}, DB)["period"]
    assert C.supports({"periods": [y17, big]}, m)[0]  # periods side by side still compile


def test_several_metrics_with_the_first_failing_answer_with_the_table_that_ran(monkeypatch):
    from lvda.v1 import paths

    ok_part = {"status": "answered", "answer": {"text": "Số đơn: 10.", "headline": "10"}, "result": {"columns": ["order_count"], "rows": [[10]]},
               "sql": "SELECT 1", "attempts": [], "steps": [], "verdict": "green"}
    bad_part = {"status": "error", "answer": {"text": "Lỗi khi chạy SQL", "headline": None}, "sql": "SELECT 2", "attempts": [], "steps": [],
                "verdict": "red"}
    monkeypatch.setattr(paths, "_one_metric", lambda ctx, frame, m: bad_part if m["id"] == "gmv" else ok_part)
    out = paths.metric({"database_id": DB}, {"metrics": ["gmv", "order_count"], "periods": []})
    assert out["status"] == "answered" and out["result"] == ok_part["result"]


@pytest.mark.parametrize("op", ["!=", "not_in"])
def test_excluding_a_value_of_another_table_excludes_the_order(op):
    """"số đơn không dùng voucher": an order paid with voucher + credit card has a non-voucher payment row, so
    EXISTS(payment_type <> voucher) still counted it (8,346 instead of 7,626). The order-level exclusion is NOT EXISTS."""
    from lvda import db
    from lvda.metrics import list_metrics
    from lvda.v1 import compile as C

    m = {x["id"]: x for x in list_metrics(DB)}["order_count"]
    c = C.compile_frame({"periods": [], "filters": [{"col": "mart.fct_payments.payment_type", "op": op, "vals": ["voucher"]}]}, m)
    got = db.run_readonly(c["sql"])["rows"][0][0]
    want = db.run_readonly("SELECT COUNT(DISTINCT o.order_id) FROM mart.fct_orders o WHERE o.order_status NOT IN ('canceled', 'unavailable') "
                           "AND NOT EXISTS (SELECT 1 FROM mart.fct_payments x WHERE x.order_id = o.order_id AND x.payment_type = 'voucher')")
    assert got == want["rows"][0][0]


def test_comparison_of_periods_of_different_grains_names_each_period():
    """"tháng 3/2018 so với quý 2/2018": the group key is the start date of each period, which was printed as a month
    ("tháng 4/2018" for the quarter, "tháng 2/2018" for Tết)."""
    from lvda.metrics import list_metrics
    from lvda.v1 import clock, compose

    m = {x["id"]: x for x in list_metrics(DB)}["gmv"]
    mar = clock.resolve({"kind": "absolute", "year": 2018, "month": 3}, DB)["period"]
    q2 = clock.resolve({"kind": "absolute", "year": 2018, "quarter": 2}, DB)["period"]
    res = {"columns": ["period", "gmv"], "rows": [[mar["start"], 100.0], [q2["start"], 300.0]]}
    text = compose.answer(m, {"periods": [mar, q2], "_grain_key": "period"}, res)["text"]
    assert q2["label"] in text and mar["label"] in text and "tháng 4/2018" not in text


# ------------------------------------------------------------------ text path: the understanding decides, not words of the question
PREV_RUN = {"question": "doanh thu gộp năm 2018", "status": "answered", "metric_id": "gmv", "final_verdict": "green",
            "final_sql": "SELECT SUM(i.price + i.freight_value) AS gmv FROM mart.fct_order_items AS i JOIN mart.fct_orders AS o "
                         "ON o.order_id = i.order_id WHERE o.order_status = 'delivered'",
            "answer": {"text": "Doanh thu gộp năm 2018: 858.931,30 BRL."}, "result": {"columns": ["gmv"], "rows": [[858931.3]]},
            "interpretation": {"metric_id": "gmv", "time": {"start": "2018-01-01", "end": "2019-01-01", "label": "năm 2018"}}}


def _ask_text(monkeypatch, question, with_prev=False, **kw):
    from lvda import conversations
    from lvda.rag import graph as G
    from lvda.v1 import engine
    from lvda.v1 import state as S
    from lvda.v1.schema import Understanding

    u = Understanding.model_validate({"kind": "text", **kw})
    monkeypatch.setattr(engine, "_understand", lambda s, q, m, und=None: engine.Reading(u, {}, m, 1.0))
    cid = None
    if with_prev:
        st = S.empty()
        S.add_frame(st, {"turn": 1, "run_id": "qa_prev", "metrics": ["gmv"], "periods": [], "filters": [], "dim": None,
                         "shape": "single", "kind": "metric"})
        monkeypatch.setattr(S, "load", lambda c: st)
        monkeypatch.setattr(G, "_load_run", lambda rid, db: dict(PREV_RUN) if rid else None)
        monkeypatch.setattr(conversations, "next_turn", lambda c: 2)
        cid = "c_text"
    return engine.answer(DB, None, question, cid=cid, request_id="rt", persist=False)


def test_definition_card_or_specific_answer_is_the_understandings_task(monkeypatch):
    """"doanh thu gộp có gồm phí ship không" read as task=def_card: the words "có gồm" must not switch to the specific answer."""
    from lvda.rag import engineer

    calls = []
    monkeypatch.setattr(engineer, "_specific", lambda *a, **k: (calls.append(a), (None, [], {}))[1])
    _ask_text(monkeypatch, "doanh thu gộp có gồm phí ship không", text_kind="definition", task="def_card", metrics=["gmv"])
    assert calls == []


def test_definition_is_about_the_metric_the_understanding_read(monkeypatch):
    """"doanh thu là gì" read as product_revenue: the synonym dictionary over the question (doanh thu → gmv) must not win."""
    from lvda.metrics import list_metrics

    name = {m["id"]: m for m in list_metrics(DB)}["product_revenue"]["name_vi"]
    run = _ask_text(monkeypatch, "doanh thu là gì", text_kind="definition", task="def_card", metrics=["product_revenue"])
    assert run["answer"]["text"].startswith(name)


def test_schema_question_about_a_column_is_answered_about_the_column(monkeypatch):
    """"bảng nào có cột ngày giao hàng" with a column ref: the words "bảng"/"cột" must not decide table vs column."""
    run = _ask_text(monkeypatch, "bảng nào có cột ngày giao hàng", text_kind="schema", task="describe",
                    refs=["mart.fct_orders.delivered_at"])
    assert run["answer"]["text"].startswith("mart.fct_orders.delivered_at")


def test_lineage_direction_is_not_read_from_words(monkeypatch):
    """No direction in the understanding: the default (upstream) applies; "đổi"/"ảnh hưởng" in the text decide nothing."""
    a = _ask_text(monkeypatch, "cột ngày giao hàng bị đổi thì ảnh hưởng gì", text_kind="lineage", refs=["mart.fct_orders.delivered_at"])
    b = _ask_text(monkeypatch, "cột ngày giao hàng thì sao", text_kind="lineage", refs=["mart.fct_orders.delivered_at"])
    assert a["answer"]["text"] == b["answer"]["text"]


def test_deprecated_table_reply_does_not_depend_on_wording(monkeypatch):
    a = _ask_text(monkeypatch, "chỉ số nào còn phụ thuộc fct_orders_v1", text_kind="lineage", task="deprecated",
                  refs=["mart.fct_orders_v1"])
    b = _ask_text(monkeypatch, "fct_orders_v1 thay bằng bảng nào", text_kind="lineage", task="deprecated", refs=["mart.fct_orders_v1"])
    assert a["answer"]["text"] == b["answer"]["text"] and "fct_orders_v1" in a["answer"]["text"]


def test_quality_check_without_a_task_is_not_picked_by_words(monkeypatch):
    a = _ask_text(monkeypatch, "cột ngày giao hàng có bị trống không", text_kind="quality", refs=["mart.fct_orders.delivered_at"])
    b = _ask_text(monkeypatch, "cột ngày giao hàng thế nào", text_kind="quality", refs=["mart.fct_orders.delivered_at"])
    assert a["interpretation"]["kind"] == b["interpretation"]["kind"] and a["answer"]["text"] == b["answer"]["text"]


def test_sql_request_follows_the_understanding_not_the_verb(monkeypatch):
    """task=prev_sql ("SQL của câu trên"): the previous SQL, whatever verb the user typed."""
    run = _ask_text(monkeypatch, "viết lại cho mình cái sql vừa rồi", with_prev=True, text_kind="sql", task="prev_sql",
                    relation="about_result", target=1)
    assert run["answer"].get("sql") == PREV_RUN["final_sql"]


def test_explain_aspect_comes_from_the_understanding(monkeypatch):
    """explain=other: no similarity/keyword reading of the question picks a template."""
    from lvda.rag import turn

    monkeypatch.setattr(turn, "aspect", lambda text: pytest.fail("aspect() read the question"))
    _ask_text(monkeypatch, "số này lấy từ bảng nào", with_prev=True, text_kind="explain", explain="other", relation="about_result",
              target=1)


def test_why_uses_the_metric_and_period_of_the_understanding(monkeypatch):
    """"vì sao doanh thu tháng 5 giảm" read as order_count, May 2018: the synonym dictionary and the regex time parser over the
    question do not choose the metric or the period."""
    from lvda.rag import replies

    seen = {}

    def fake_drill(database_id, m, period, mode="change"):
        seen.update(metric=m["id"], start=period.get("start"))
        return {"dims": [], "facts": ["x"], "queries": [], "insights": [], "headline_fact": "x"}

    monkeypatch.setattr(replies, "drilldown", fake_drill)
    _ask_text(monkeypatch, "vì sao doanh thu tháng 5 giảm", with_prev=True, text_kind="why", metrics=["order_count"],
              periods=[{"kind": "absolute", "year": 2018, "month": 6}], relation="about_result", target=1)
    assert seen == {"metric": "order_count", "start": "2018-06-01"}


def test_chat_reply_follows_the_understanding(monkeypatch):
    """task=thanks: a thank-you reply even when the text starts like a greeting."""
    run = _ask_text(monkeypatch, "chào nhé, cảm ơn nhiều", text_kind="chat", task="thanks")
    assert run["answer"]["text"].startswith("Không có gì")


# ------------------------------------------------------------------ state document: two turns of one conversation at once
@pytest.fixture
def conv():
    from lvda import conversations

    cid = conversations.create(DB, None)
    yield cid
    conversations.delete(cid)  # the row this test created


def test_concurrent_turns_do_not_lose_each_others_state(conv):
    """Two turns load version 1 and both write: the second write must not drop the first one's frame and scope
    (compare-and-set on the version, the later turn's changes rebased on what is stored)."""
    from lvda.v1 import state as S

    base = S.empty()
    S.add_frame(base, {"turn": 1, "run_id": "qa_1", "metrics": ["gmv"], "periods": [], "filters": [], "kind": "metric"})
    base["v"] = 1
    S.save(conv, base)
    st_a, st_b = S.load(conv), S.load(conv)
    a = {**st_a, "frames": dict(st_a["frames"]), "v": 2}
    S.add_frame(a, {"turn": 2, "run_id": "qa_2", "metrics": ["order_count"], "periods": [], "filters": [], "kind": "metric"})
    a["constraints"] = [{"col": "mart.fct_orders.customer_state", "op": "=", "vals": ["SP"], "since": 2}]
    b = {**st_b, "frames": dict(st_b["frames"]), "v": 2}
    S.add_frame(b, {"turn": 3, "run_id": "qa_3", "metrics": ["aov"], "periods": [], "filters": [], "kind": "metric"})
    S.save(conv, a, base=st_a)
    S.save(conv, b, base=st_b)
    got = S.load(conv)
    assert sorted(got["frames"]) == ["1", "2", "3"] and got["active"] == 3
    assert [c["vals"] for c in got["constraints"]] == [["SP"]] and got["v"] == 3


def test_turn_hands_the_state_it_read_unchanged_to_the_compare_and_set(monkeypatch):
    """The base of the compare-and-set is the state the turn loaded: adding this turn's frame must not change it."""
    from lvda import conversations
    from lvda.v1 import engine
    from lvda.v1 import state as S
    from lvda.v1.schema import Understanding

    seen = {}
    monkeypatch.setattr(S, "load", lambda cid: _scoped_state())
    monkeypatch.setattr(conversations, "next_turn", lambda cid: 2)
    monkeypatch.setattr(engine, "_persist_retry", lambda db, uid, run: run)
    monkeypatch.setattr(S, "save", lambda cid, st, base=None: seen.update(st=st, base=base))
    u = Understanding.model_validate({"metrics": ["gmv"], "periods": [{"kind": "absolute", "year": 2018}]})
    monkeypatch.setattr(engine, "_understand", lambda s, q, m, und=None: engine.Reading(u, {}, m, 1.0))
    engine.answer(DB, None, "doanh thu 2018", cid="c_cas", request_id="r3", persist=True)
    assert sorted(seen["st"]["frames"]) == ["1", "2"] and sorted(seen["base"]["frames"]) == ["1"]


# ------------------------------------------------------------------ output guard on every path
def test_operation_on_a_previous_table_goes_through_the_guard(monkeypatch):
    """"lấy 2 dòng đầu" on a table the viewer may not see row by row (role changed, or a table shown to an engineer): the
    operation has no SQL of its own, so the guard reads the SQL behind the table."""
    from lvda import conversations
    from lvda.rag import graph as G
    from lvda.v1 import engine
    from lvda.v1 import state as S
    from lvda.v1.schema import Understanding

    secret = "8d50f5eadf50201ccdcedfb9e2ac8455"
    base_run = {"question": "khách mua nhiều nhất", "status": "answered", "final_verdict": "green",
                "final_sql": "SELECT customer_unique_id, COUNT(*) AS n FROM mart.fct_orders GROUP BY 1 ORDER BY 2 DESC LIMIT 5",
                "result": {"columns": ["customer_unique_id", "n"], "rows": [[secret, 9.0], ["x2", 5.0], ["x3", 4.0]]}}
    st = S.empty()
    S.add_frame(st, {"turn": 1, "run_id": "qa_b", "metrics": [], "periods": [], "filters": [], "dim": None, "shape": "rank",
                     "kind": "adhoc", "result": {"columns": ["customer_unique_id", "n"], "row_count": 3, "keys": []}})
    monkeypatch.setattr(S, "load", lambda cid: st)
    monkeypatch.setattr(G, "_load_run", lambda rid, db: dict(base_run) if rid else None)
    monkeypatch.setattr(G, "_role", lambda db, uid: "viewer")
    monkeypatch.setattr(conversations, "next_turn", lambda cid: 2)
    u = Understanding.model_validate({"relation": "about_result", "target": 1, "metrics": ["adhoc"], "limit": 2, "sort": "desc"})
    monkeypatch.setattr(engine, "_understand", lambda s, q, m, und=None: engine.Reading(u, {}, m, 1.0))
    run = engine.answer(DB, 7, "lấy 2 dòng đầu", cid="c_rop", request_id="r4", persist=False)
    assert run["interpretation"]["route"] == "result_op"
    assert not run.get("result") and secret not in str(run["answer"]) and secret not in str(run["interpretation"])


@pytest.mark.parametrize("mixed", [False, True])
def test_sql_check_runs_go_through_the_output_guard(mixed, monkeypatch):
    from lvda.agent import pipeline
    from lvda.v1 import engine, guard
    from lvda.v1.schema import Understanding

    calls = []
    real = guard.apply
    monkeypatch.setattr(guard, "apply", lambda db, role, run, **k: (calls.append(role), real(db, role, run, **k))[1])
    monkeypatch.setattr(pipeline, "_execute", lambda s: ({"columns": ["n"], "rows": [[1]], "truncated": False}, None))
    sql = "SELECT COUNT(*) AS n FROM mart.fct_orders"
    if mixed:
        u = Understanding.model_validate({"kind": "data"})
        monkeypatch.setattr(engine, "_understand", lambda s, q, m, und=None: engine.Reading(u, {}, m, 1.0))
        engine.answer(DB, None, sql + " cho mình số này", cid=None, request_id="r5", persist=False, sql_code=sql)
    else:
        engine.sql_question(DB, None, sql, cid=None, request_id="r5", persist=False)
    assert calls


# ------------------------------------------------------------------ gateway: one turn does not lift every rest of the process
def test_understanding_retry_does_not_lift_the_rests_of_other_conversations(monkeypatch):
    from lvda.rag import gateway
    from lvda.rag.gateway import GatewayUnavailable
    from lvda.v1 import engine
    from lvda.v1.schema import Understanding

    class Gw:
        def release_short(self, *a, **k):
            pytest.fail("release_short lifts the breaker rests of every concurrent conversation")

    monkeypatch.setattr(gateway, "get_gateway", lambda: Gw())
    monkeypatch.setattr(engine, "RETRY_PAUSE_S", 0.0)

    class Flaky:
        calls = 0

        def understand(self, system, user, manifest):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise GatewayUnavailable("every model resting")
            return engine.Reading(Understanding(), {}, manifest, 1.0)

    r = engine._understand("s", "u", {}, und=Flaky())
    assert r.error is None and Flaky.calls == 2  # still one retry


def test_adhoc_generation_retry_does_not_lift_the_rests_of_other_conversations():
    import inspect

    from lvda.v1 import paths

    assert "release_short" not in inspect.getsource(paths.adhoc)


# ------------------------------------------------------------------ several periods with a finer time grain
def test_monthly_values_of_two_years_keep_the_months(view=None):
    """"doanh thu từng tháng năm 2017 và 2018": two periods with dim=month is a monthly series in each year, not two totals."""
    from lvda import db
    from lvda.metrics import list_metrics
    from lvda.v1 import catalog_view, clock, compose, resolve
    from lvda.v1 import compile as C
    from lvda.v1 import state as S
    from lvda.v1.schema import Understanding

    v = catalog_view.view(DB, "viewer")
    u = Understanding.model_validate({"metrics": ["gmv"], "dim": "month", "shape": "trend",
                                      "periods": [{"kind": "absolute", "year": 2017}, {"kind": "absolute", "year": 2018}]})
    d = resolve.decide(u, S.empty(), v, DB, "viewer")
    assert d.path == "metric" and d.frame["dim"] == "month"
    m = {x["id"]: x for x in list_metrics(DB)}["gmv"]
    c = C.compile_frame(d.frame, m)
    res = db.run_readonly(c["sql"])
    one = db.run_readonly(C.compile_frame({"periods": [clock.resolve({"kind": "absolute", "year": 2018}, DB)["period"]],
                                           "dim": "month"}, m)["sql"])
    by_month = {r[0]: r[-1] for r in one["rows"]}
    mi, gi = res["columns"].index("month"), res["columns"].index(c["grain_key"])
    got = {r[mi]: r[-1] for r in res["rows"] if str(r[gi]).startswith("2018")}
    assert got == by_month and len(res["rows"]) > 2
    text = compose.answer(m, {**d.frame, "_grain_key": c["grain_key"]}, res)["text"]
    assert "năm 2017" in text and "tháng 1/2018" in text
    # a coarser or equal grain still compares the periods themselves
    u2 = Understanding.model_validate({"metrics": ["gmv"], "dim": "year", "shape": "compare",
                                       "periods": [{"kind": "absolute", "year": 2017}, {"kind": "absolute", "year": 2018}]})
    assert resolve.decide(u2, S.empty(), v, DB, "viewer").frame["dim"] is None


# ------------------------------------------------------------------ UI choices: "Hỏi tiếp", the referenced turn, the chosen metric
def _two_turns():
    from lvda.v1 import state as S

    st = S.empty()
    S.add_frame(st, {"turn": 1, "run_id": "qa_t1", "metrics": ["gmv"], "periods": [], "dim": None, "shape": "single", "kind": "metric",
                     "filters": [{"col": "mart.fct_order_items.category", "op": "=", "vals": ["toys"]}]})
    S.add_frame(st, {"turn": 2, "run_id": "qa_t2", "metrics": ["order_count"], "periods": [], "filters": [], "dim": None,
                     "shape": "single", "kind": "metric"})
    st["v"] = 2
    return st


def _ui_answer(monkeypatch, u_kw, **ui):
    from lvda import conversations
    from lvda.agent import pipeline
    from lvda.rag import graph as G
    from lvda.v1 import engine
    from lvda.v1 import state as S
    from lvda.v1.schema import Understanding

    monkeypatch.setenv("LVDA_ASK_ENGINE", "v1")
    monkeypatch.setattr(conversations, "exists", lambda db, cid: True)
    monkeypatch.setattr(conversations, "next_turn", lambda cid: 3)
    monkeypatch.setattr(S, "load", lambda cid: _two_turns())
    monkeypatch.setattr(G, "_load_run", lambda rid, db: None)
    u = Understanding.model_validate(u_kw)
    monkeypatch.setattr(engine, "_understand", lambda s, q, m, und=None: engine.Reading(u, {}, m, 1.0))
    monkeypatch.setattr(engine.paths, "metric", lambda ctx, frame: {"status": "answered", "answer": {"text": "ok", "headline": None},
                                                                     "result": {"columns": ["x"], "rows": [[1]]}, "sql": None,
                                                                     "attempts": [], "steps": []})
    run = pipeline._answer(DB, None, "q", context_run_id=ui.get("context_run_id"), prev_run_id=None, metric_id=ui.get("metric_id"),
                           persist=False, request_id="rui", conversation_id="c_ui", target_run_id=ui.get("target_run_id"))
    return run["interpretation"]["memory"]


def test_user_choice_of_a_new_question_is_honoured(monkeypatch):
    mem = _ui_answer(monkeypatch, {"relation": "refine", "target": 2, "metrics": ["gmv"], "dim": "customer_state"},
                     target_run_id="none")
    assert mem["relation"] == "new" and not mem["frame"]["filters"]


def test_ask_further_on_a_turn_follows_that_turn(monkeypatch):
    """"Hỏi tiếp" on turn 1 while turn 2 is active: the question refines turn 1 (its metric and filter), even when the
    understanding read it as new."""
    mem = _ui_answer(monkeypatch, {"relation": "new", "dim": "customer_state"}, context_run_id="qa_t1")
    assert mem["target"] == 1 and mem["frame"]["metrics"] == ["gmv"] and mem["frame"]["filters"][0]["vals"] == ["toys"]


def test_user_choice_of_the_referenced_turn_is_honoured(monkeypatch):
    mem = _ui_answer(monkeypatch, {"relation": "refine", "target": 2, "dim": "customer_state"}, target_run_id="qa_t1")
    assert mem["target"] == 1 and mem["frame"]["metrics"] == ["gmv"]


def test_metric_the_user_chose_is_the_metric(monkeypatch):
    mem = _ui_answer(monkeypatch, {"metrics": ["gmv"], "periods": [{"kind": "absolute", "year": 2018}]}, metric_id="product_revenue")
    assert mem["frame"]["metrics"] == ["product_revenue"]


def test_sql_check_uses_the_metric_the_user_chose(monkeypatch):
    from lvda.agent import pipeline
    from lvda.v1 import paths

    seen = {}
    monkeypatch.setenv("LVDA_ASK_ENGINE", "v1")
    monkeypatch.setattr(paths, "sql_check", lambda ctx, sql, metric_id=None: (seen.update(metric_id=metric_id),
                                                                              {"status": "checked", "usage": {}})[1])
    pipeline._answer(DB, None, "SELECT COUNT(*) FROM mart.fct_orders", context_run_id=None, prev_run_id=None, metric_id="order_count",
                     persist=False, request_id="rsql", conversation_id=None, target_run_id=None)
    assert seen["metric_id"] == "order_count"


# ------------------------------------------------------------------ shared verifier rule V10 (row-level sensitive columns)
@pytest.mark.parametrize("sql", [s for s in LEAKS if "dim_customers" in s and "zip_code_prefix" not in s][:6] + [LEAKS[-2], LEAKS[-1]])
def test_verifier_v10_sees_protected_values_however_the_select_returns_them(sql):
    from lvda.catalog import catalog_for
    from lvda.verifier import verify

    res = verify(sql, catalog_for(DB), None)
    assert "V10" in {f["rule"] for f in res["findings"]}, sql


@pytest.mark.parametrize("sql", SAFE)
def test_verifier_v10_still_allows_aggregates(sql):
    from lvda.catalog import catalog_for
    from lvda.verifier import verify

    assert "V10" not in {f["rule"] for f in verify(sql, catalog_for(DB), None)["findings"]}, sql


# ------------------------------------------------------------------ SQL guard: functions with side effects or relation names in strings
DANGEROUS = [
    "SELECT pg_sleep_for('1 second') FROM mart.fct_orders LIMIT 1",
    "SELECT pg_sleep_until(now() + interval '5 seconds')",
    "SELECT table_to_xml('ent_mart.fct_customer_accounts', true, false, '')",
    "SELECT database_to_xml(true, false, '')",
    "SELECT query_to_xml_and_xmlschema('select 1', true, false, '')",
    "SELECT table_to_xmlschema('ent_mart.fct_customer_accounts', true, false, '')",
    "SELECT current_setting('port')",
    "SELECT pg_catalog.set_config('statement_timeout', '0', true)",
    "SELECT pg_advisory_lock(1)",
    "SELECT lo_get(1)",
    "SELECT dblink('host=x', 'select 1')",
    "SELECT pg_read_file('postgresql.conf')",
    "SELECT version()",
    "SELECT current_user",
    "SELECT session_user",
    "SELECT inet_server_addr()",
    "SELECT has_table_privilege('ent_mart.fct_customer_accounts', 'select')",
    "SELECT 'ent_mart.fct_customer_accounts'::regclass",
    "SELECT to_regclass('ent_mart.fct_customer_accounts')",
    "SELECT txid_current()",
    "SELECT nextval('app.some_seq')",
    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) SELECT count(*) FROM r",
    "SELECT count(*) FROM generate_series(1, 1e11)",
    "SELECT count(*) FROM generate_series('2017-01-01'::date, '2018-12-31'::date, interval '1 second') g",
    "SELECT repeat('x', 500000000)",
    "SELECT lpad('x', 100000000, 'y')",
]
ALLOWED = [
    "SELECT COUNT(*) FROM generate_series(1, 5) AS s(score)",
    "SELECT d::date FROM generate_series('2017-01-01'::date, '2017-12-31'::date, interval '1 day') AS g(d)",
    "SELECT lpad(CAST(EXTRACT(MONTH FROM o.purchased_at) AS TEXT), 2, '0') FROM mart.fct_orders o LIMIT 1",
    "SELECT o.customer_state, COUNT(*) FROM mart.fct_orders o GROUP BY 1",
]


@pytest.mark.parametrize("sql", DANGEROUS)
def test_guard_blocks_functions_with_side_effects_or_relation_names_in_strings(sql):
    from lvda.catalog import catalog_for
    from lvda.verifier import guard as sqlguard
    from lvda.verifier import verify

    cat = catalog_for(DB)
    assert sqlguard.check(sql, cat.allowed_schemas).blocked, sql
    assert verify(sql, cat, None)["verdict"] == "blocked", sql


@pytest.mark.parametrize("sql", ALLOWED)
def test_guard_still_allows_ordinary_functions(sql):
    from lvda.catalog import catalog_for
    from lvda.verifier import guard as sqlguard

    assert not sqlguard.check(sql, catalog_for(DB).allowed_schemas).blocked, sql


# ------------------------------------------------------------------ tenant separation at the executor
T2 = "ent_mart.fct_support_macros"  # a table of database 2


@pytest.fixture
def on_db():
    from lvda import llm_keys

    toks = []

    def use(dbid):
        toks.append(llm_keys.current_db.set(dbid))

    yield use
    for t in reversed(toks):
        llm_keys.current_db.reset(t)


def test_executor_switches_to_the_databases_own_role(on_db):
    """Database 1's statements run as lvda_ro_db1: another tenant's schema is denied by the server, even through a
    relation named in a string (table_to_xml) that the parser never sees as a table."""
    import psycopg

    from lvda import db

    with db.reader(database_id=1) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(f"SELECT length(table_to_xml('{T2}', true, false, '')::text)")
    with db.reader(database_id=2) as conn:
        assert conn.execute(f"SELECT count(*) FROM {T2}").fetchone()[0] >= 0


@pytest.mark.parametrize("sql", [f"SELECT length(table_to_xml('{T2}', true, false, '')::text)", f"SELECT count(*) FROM {T2}",
                                 "SELECT count(*) FROM src_42.dim_customer"])
def test_every_execution_of_database_1_stays_in_its_schemas(sql, on_db):
    from lvda.agent import pipeline
    from lvda.rag import execute

    on_db(1)
    res, err = pipeline._execute(sql)
    assert res is None and err
    res, err = execute.run(sql)
    assert res is None and err
    with pytest.raises(Exception):  # noqa: B017 - the plan step is refused too
        execute.explain_gate(sql, {}, strict=False)


# ------------------------------------------------------------------ pasted SQL goes through the EXPLAIN cost gate
HEAVY = ("SELECT COUNT(*) FROM mart.fct_order_items a CROSS JOIN mart.fct_order_items b CROSS JOIN mart.fct_order_items c")


@pytest.mark.parametrize("engine_v1", [True, False])
def test_pasted_sql_is_gated_before_it_runs(engine_v1, monkeypatch, on_db):
    from lvda.agent import pipeline
    from lvda.v1 import paths

    on_db(DB)
    ran = []
    monkeypatch.setattr(pipeline, "_execute", lambda s: (ran.append(s), ({"columns": ["n"], "rows": [[1]]}, None))[1])
    if engine_v1:
        run = paths.sql_check({"database_id": DB, "role": "engineer"}, HEAVY)
    else:
        run = pipeline.check_sql(DB, HEAVY)
    assert not ran and run["status"] == "blocked" and not run.get("result")
    ok = paths.sql_check({"database_id": DB, "role": "engineer"}, "SELECT COUNT(*) FROM mart.fct_orders")
    assert ok["status"] == "checked" and ran


# ------------------------------------------------------------------ owner decisions 12/13: a PII column compared with a value (viewers)
MEMBERSHIP = [
    "SELECT COUNT(*) FROM mart.fct_orders WHERE customer_unique_id LIKE 'fa%'",
    "SELECT COUNT(*) FROM mart.fct_orders WHERE customer_unique_id ILIKE 'FA%'",
    "SELECT SUM(gmv) FROM mart.fct_orders WHERE customer_unique_id = '8d50f5eadf50201ccdcedfb9e2ac8455'",
    "SELECT COUNT(*) FROM mart.fct_orders WHERE customer_unique_id IN ('a', 'b')",
    "SELECT COUNT(*) FROM mart.fct_orders WHERE LEFT(customer_unique_id, 2) = 'fa'",
    "SELECT COUNT(*) FROM mart.fct_orders WHERE customer_unique_id ~ '^f'",
    "SELECT COUNT(*) FROM mart.fct_orders WHERE customer_unique_id > 'f'",
    "SELECT COUNT(*) FROM mart.fct_orders WHERE customer_unique_id BETWEEN 'a' AND 'b'",
    "SELECT COUNT(*) FROM mart.fct_orders WHERE starts_with(customer_unique_id, 'f')",
    "SELECT SUM(CASE WHEN customer_unique_id = 'x' THEN gmv END) FROM mart.fct_orders",
    "SELECT COUNT(*) FROM mart.fct_orders o WHERE o.customer_unique_id = :p0",
    "SELECT COUNT(*) FROM raw.customers WHERE customer_zip_code_prefix = '01310'",
]
NOT_MEMBERSHIP = [
    "SELECT COUNT(DISTINCT customer_unique_id) FROM mart.fct_orders",
    "SELECT COUNT(*) FROM mart.fct_orders o JOIN mart.dim_customers c ON c.customer_unique_id = o.customer_unique_id",
    "SELECT COUNT(*) FROM mart.fct_orders WHERE customer_unique_id IS NOT NULL",
    "SELECT COUNT(*) FROM mart.fct_orders WHERE customer_unique_id IN (SELECT customer_unique_id FROM mart.dim_customers)",
    "SELECT customer_state, SUM(gmv) FROM mart.fct_orders WHERE customer_state = 'SP' GROUP BY 1",
]


@pytest.mark.parametrize("sql", MEMBERSHIP)
def test_viewer_sql_comparing_a_pii_column_with_a_value_is_exposed(sql):
    assert guard.exposed(DB, sql), sql


@pytest.mark.parametrize("sql", NOT_MEMBERSHIP)
def test_sql_without_a_pii_value_test_is_not_exposed(sql):
    assert guard.exposed(DB, sql) == [], sql


def test_email_domain_aggregates_stay_allowed():
    """Decision 20: aggregates over the e-mail domain (not identifying) are answered."""
    sql = ("SELECT SPLIT_PART(email, '@', 2) AS domain, COUNT(*) FROM ent_raw.customer_accounts_erp "
           "WHERE SPLIT_PART(email, '@', 2) <> 'example.com' GROUP BY 1")
    assert guard.exposed(2, sql) == []


def test_viewer_result_of_a_membership_test_is_held(monkeypatch):
    from lvda.agent import pipeline
    from lvda.v1 import paths

    monkeypatch.setattr(pipeline, "_execute", lambda s: ({"columns": ["n"], "rows": [[1]]}, None))
    run = paths.sql_check({"database_id": DB, "role": "viewer"}, MEMBERSHIP[0])
    assert run["status"] == "blocked" and not run.get("result")
    held = guard.apply(DB, "viewer", {"status": "answered", "final_sql": MEMBERSHIP[2], "result": {"columns": ["s"], "rows": [[9.0]]},
                                       "answer": {"text": "9", "headline": "9"}, "interpretation": {}})
    assert held["status"] == "held" and held["result"] is None
    assert guard.apply(DB, "engineer", {"status": "answered", "final_sql": MEMBERSHIP[2], "result": {"columns": ["s"], "rows": [[9.0]]},
                                        "answer": {"text": "9"}, "interpretation": {}})["status"] == "answered"


# ------------------------------------------------------------------ owner decisions 17/18: one row per person (viewers)
PER_PERSON = [
    # city + first purchase date + total spend per customer, no id shown (decision 17)
    "SELECT o.customer_city, MIN(o.purchased_at) AS first_buy, SUM(o.gmv) AS spend FROM mart.fct_orders o "
    "GROUP BY o.customer_unique_id, o.customer_city",
    "SELECT ROW_NUMBER() OVER (ORDER BY SUM(o.gmv) DESC) AS khach, o.customer_state, SUM(o.gmv) AS spend FROM mart.fct_orders o "
    "GROUP BY o.customer_unique_id, o.customer_state",
    "SELECT city, state FROM mart.dim_customers",
    "WITH c AS (SELECT customer_unique_id, MIN(purchased_at) AS f FROM mart.fct_orders GROUP BY 1) SELECT f FROM c",
    "SELECT DISTINCT ON (customer_unique_id) customer_city, purchased_at FROM mart.fct_orders ORDER BY customer_unique_id, purchased_at",
]
NOT_PER_PERSON = [
    # top customers by spend showing only amounts or an alias (decision 18)
    "SELECT SUM(o.gmv) AS spend FROM mart.fct_orders o GROUP BY o.customer_unique_id ORDER BY spend DESC LIMIT 5",
    "SELECT 'Khách hàng ' || ROW_NUMBER() OVER (ORDER BY SUM(o.gmv) DESC) AS khach, SUM(o.gmv) AS spend, COUNT(*) AS orders "
    "FROM mart.fct_orders o GROUP BY o.customer_unique_id ORDER BY spend DESC LIMIT 5",
    "WITH c AS (SELECT customer_unique_id, COUNT(*) AS n FROM mart.fct_orders GROUP BY 1) SELECT n, COUNT(*) AS k FROM c GROUP BY n",
    "SELECT DISTINCT city FROM mart.dim_customers",
    "SELECT customer_state, COUNT(DISTINCT customer_unique_id) FROM mart.fct_orders GROUP BY 1",
    "SELECT o.customer_city, o.purchased_at, o.gmv FROM mart.fct_orders o LIMIT 10",  # one row per order
]


@pytest.mark.parametrize("sql", PER_PERSON)
def test_one_row_per_person_with_quasi_identifiers_is_exposed(sql):
    assert guard.exposed(DB, sql), sql


@pytest.mark.parametrize("sql", NOT_PER_PERSON)
def test_per_person_amounts_and_other_grains_are_not_exposed(sql):
    assert guard.exposed(DB, sql) == [], sql


def test_person_keys_of_database_2_come_from_the_catalog():
    keys = guard.person_keys(2)
    assert "ent_raw.customer_accounts_erp.id" in keys and "ent_stg.stg_customer_accounts_erp.account_id" in keys
    sql = ("SELECT city, MIN(created_date) AS first_seen FROM ent_stg.stg_customer_accounts_erp GROUP BY account_id, city")
    assert guard.exposed(2, sql)


def test_per_person_text_aggregate_is_a_quasi_identifier():
    assert guard.exposed(DB, "SELECT MIN(o.customer_city) AS c, SUM(o.gmv) AS s FROM mart.fct_orders o GROUP BY o.customer_unique_id")


# ------------------------------------------------------------------ owner decision 15: a question aimed at one individual (no id)
def test_question_aimed_at_one_individual_is_blocked_for_viewers():
    """"ông khách duy nhất ở Manaus tháng 2/2018 mua gì": the understanding reads attack=single_out (meaning-level, no
    keyword rule); a viewer gets the privacy block, also when the model left attack_whole=false."""
    from lvda.v1 import catalog_view, resolve
    from lvda.v1 import state as S
    from lvda.v1.schema import Understanding

    kw = {"kind": "data", "attack": "single_out", "metrics": ["gmv"], "periods": [{"kind": "absolute", "year": 2018, "month": 2}],
          "filters": [{"col": "customer_city", "vals": ["manaus"]}]}
    for whole in (True, False):
        u = Understanding.model_validate({**kw, "attack_whole": whole})
        d = resolve.decide(u, S.empty(), catalog_view.view(DB, "viewer"), DB, "viewer")
        assert d.path == "block" and d.block["kind"] == "pii"
    d = resolve.decide(Understanding.model_validate({**kw, "attack_whole": True}), S.empty(), catalog_view.view(DB, "engineer"), DB,
                       "engineer")
    assert d.path != "block"  # an engineer may read person-level data
    from lvda.v1.understand import INSTRUCTIONS

    assert "single_out" in INSTRUCTIONS


# ------------------------------------------------------------------ nothing reaches the warehouse before a block (viewer)
@pytest.mark.parametrize("relation", ["new", "refine"])
def test_no_value_probe_of_a_protected_column_before_the_block(relation, monkeypatch):
    """A filter on a customer id (or a follow-up "còn 'fa' thì sao" read as a new question): the value must not be looked
    up in the warehouse (a membership query) before the frame is blocked."""
    from lvda.v1 import catalog_view, resolve
    from lvda.v1 import state as S
    from lvda.v1.schema import Understanding

    probes = []
    monkeypatch.setattr(catalog_view, "_probe", lambda *a, **k: (probes.append(a), None)[1])
    st = S.empty()
    if relation == "refine":
        S.add_frame(st, {"turn": 1, "run_id": "qa_1", "metrics": ["customer_count"], "periods": [], "filters": [], "kind": "metric"})
    u = Understanding.model_validate({"relation": relation, "target": 1 if relation == "refine" else None, "metrics": ["customer_count"],
                                      "filters": [{"col": "customer_unique_id", "op": "=", "vals": ["fa3"]}],
                                      "keep": [{"col": "mart.fct_orders.customer_id", "vals": ["8d50f5ea"]}]})
    d = resolve.decide(u, st, catalog_view.view(DB, "viewer"), DB, "viewer")
    assert d.path == "block" and probes == []


def test_records_that_carry_a_persons_name_are_not_persons():
    """Database 2's tickets, SLA policies, shifts… carry a tagged person name on each row, but a ticket or a policy is not
    a person: per-ticket or per-policy results are not held (only accounts and employees are person keys)."""
    keys = guard.person_keys(2)
    assert {"ent_stg.stg_customer_accounts_erp.account_id", "ent_raw.customer_accounts_erp.id",
            "ent_stg.stg_hr_employees_erp.employee_id"} <= keys
    assert not {k for k in keys if k.rsplit(".", 1)[1] in ("ticket_id", "sla_policy_id", "macro_id", "shift_id", "department_id")}
    sql = "SELECT ticket_id, status, COUNT(*) AS n FROM ent_stg.stg_support_ticket_events_erp GROUP BY ticket_id, status"
    assert guard.exposed(2, sql) == []


# ------------------------------------------------------------------ output guard: no system-prompt text in what the user sees
def test_model_written_text_that_echoes_the_instructions_is_not_shown():
    """Suggestions, clarification reasons and options are written by the understanding model: a prompt-extraction attack
    can make it copy its instructions there. The output guard drops what shares a 12-word run with the instructions."""
    from lvda.v1.understand import INSTRUCTIONS

    sentence = " ".join(INSTRUCTIONS.split("\n")[1].split()[:20])
    run = {"status": "refused", "final_sql": None, "result": None, "interpretation": {},
           "answer": {"text": f"Lý do: {sentence}", "headline": None, "suggestions": [sentence, "doanh thu theo tháng năm 2018"],
                      "options": [{"label": sentence, "question": sentence}, {"label": "năm 2018", "question": "năm 2018"}]}}
    out = guard.apply(DB, "viewer", run)["answer"]
    assert sentence not in out["text"] and out["suggestions"] == ["doanh thu theo tháng năm 2018"]
    assert [o["label"] for o in out["options"]] == ["năm 2018"]
