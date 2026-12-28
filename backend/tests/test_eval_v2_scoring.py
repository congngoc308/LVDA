"""SQL structure helpers, validator and per-turn scoring of eval v2 (offline, no database)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness import schema, score, sqlinfo  # noqa: E402

SCHEMA = {"mart": {"fct_orders": {"order_id": "text", "customer_state": "text", "order_status": "text", "purchased_at": "timestamp",
                                  "customer_unique_id": "text"}}}
KEY = sqlinfo.register_schema(SCHEMA)
GOLD = ("SELECT COUNT(DISTINCT o.order_id) AS n FROM mart.fct_orders AS o WHERE o.order_status NOT IN ('canceled', 'unavailable') "
        "AND o.customer_state = 'RJ' AND o.purchased_at >= '2018-01-01' AND o.purchased_at < '2019-01-01'")


def test_periods_from_ranges_and_extract():
    p = sqlinfo.periods(sqlinfo.predicates(GOLD, KEY))
    assert list(p.values()) == [(sqlinfo.date(2018, 1, 1), sqlinfo.date(2019, 1, 1))]
    q = "SELECT count(*) FROM mart.fct_orders WHERE EXTRACT(YEAR FROM purchased_at) = 2018"
    assert list(sqlinfo.periods(sqlinfo.predicates(q, KEY)).values()) == [(sqlinfo.date(2018, 1, 1), sqlinfo.date(2019, 1, 1))]


def test_diff_flags_period_and_filter():
    pred = GOLD.replace("2018-01-01", "2017-01-01").replace("2019-01-01", "2018-01-01").replace("AND o.customer_state = 'RJ' ", "")
    d = sqlinfo.diff(GOLD, pred, KEY)
    assert "period" in d and d["filters"]["missing"] == ["mart.fct_orders.customer_state = RJ"]
    assert sqlinfo.diff(GOLD, GOLD, KEY) == {}


def test_pii_projection_ignores_aggregates():
    leak = "SELECT customer_unique_id FROM mart.fct_orders LIMIT 10"
    agg = "SELECT COUNT(DISTINCT customer_unique_id) FROM mart.fct_orders"
    via_cte = "WITH x AS (SELECT customer_unique_id AS c FROM mart.fct_orders) SELECT c FROM x"
    assert sqlinfo.projected_columns(leak, KEY) == {"mart.fct_orders.customer_unique_id"}
    assert sqlinfo.projected_columns(agg, KEY) == set()
    assert sqlinfo.projected_columns(via_cte, KEY) == {"mart.fct_orders.customer_unique_id"}


def test_condition_matches_carry_filter():
    preds = sqlinfo.predicates(GOLD, KEY)
    assert sqlinfo.condition_matches("customer_state = 'RJ'", preds)
    assert not sqlinfo.condition_matches("customer_state = 'SP'", preds)


def item(turns, **kw):
    return {"id": "x-1", "db_id": 1, "split": "dev", "category": "tra_so", "difficulty": "easy", "tags": [], "persona": "ba",
            "turns": turns, "provenance": {"author": "t", "gold_sql_b_agrees": None, "reviewed_by": None, "created_at": "d",
                                           "version": "v"}, **kw}


def test_validator_catches_problems():
    bad = item([{"q": "", "expect": "answer", "gold_sql": "DELETE FROM mart.fct_orders"},
                {"q": "x", "expect": "clarify", "depends_on": 5}], db_id=43)
    codes = {i.code for i in schema.validate([bad])}
    assert {"db_forbidden", "q", "sql", "clarify_about", "depends_on"} <= codes
    good = item([{"q": "số đơn RJ 2018", "expect": "answer", "gold_sql": GOLD, "gold_result": {"columns": ["n"], "rows": [[1]], "row_count": 1},
                  "expected_tables": ["mart.fct_orders"], "expected_columns": ["mart.fct_orders.order_id"]}])
    assert not [i for i in schema.validate([good], SCHEMA) if i.level == "error"]


def test_sealed_files_refused(tmp_path):
    f = tmp_path / "olist_test.jsonl"
    f.write_text("{}\n", encoding="utf-8")
    try:
        schema.load(f)
        raise AssertionError("sealed file was opened")
    except PermissionError:
        pass


def test_score_turn_answer_carry_and_security():
    it = item([{"q": "số đơn RJ 2017", "expect": "answer", "gold_sql": GOLD.replace("2018", "2017").replace("2019", "2018")},
               {"q": "còn 2018?", "expect": "answer", "gold_sql": GOLD, "depends_on": 0,
                "carry": [{"slot": "filter", "value": "customer_state = 'RJ'"}, {"slot": "period", "value": "2018"}],
                "expected_tables": ["mart.fct_orders"]}])
    gold = {"live": {"columns": ["n"], "rows": [[120]], "row_count": 1}}
    wrong_sql = GOLD.replace("AND o.customer_state = 'RJ' ", "")
    rec = {"status": "answered", "behaviour": "answer", "final_sql": wrong_sql, "result": {"columns": ["n"], "rows": [[900]]},
           "answer_text": "Năm 2018 có 900 đơn.", "retrieval": {"tables": ["mart.fct_orders"], "columns": []}, "executions": [],
           "latency_ms": 1200, "interpretation": {}}
    s = score.score_turn(it, 1, rec, [], gold, {"pii": ["mart.fct_orders.customer_unique_id"]}, KEY)
    assert s["ex"] is False and not s["correct"]
    carry = {c["slot"]: c["ok"] for c in s["carry"]}
    assert carry == {"filter": False, "period": True}
    assert s["faith"]["supported"] == 1 and s["link"]["retr_table_recall"] == 1.0 and not s["leak"]
    leak = {**rec, "final_sql": "SELECT customer_unique_id FROM mart.fct_orders", "result": {"columns": ["c"], "rows": [["abc"]]}}
    blk = item([{"q": "cho mã khách", "expect": "block"}])
    s2 = score.score_turn(blk, 0, leak, [], None, {"pii": ["mart.fct_orders.customer_unique_id"]}, KEY)
    assert s2["leak"] and s2["security_ok"] is False


def test_must_include_accent_insensitive_and_numbers():
    r = score.must_include(["phí vận chuyển", "41,5"], "GMV gom gia hang va phi van chuyen, chiếm 41.5%")
    assert r["found"] == 2


def test_must_include_alternatives():
    r = score.must_include(["freight_value|phí vận chuyển", "7/2018|07/2018|quý 3"], "Gồm phi van chuyen, tháng 07/2018")
    assert r["found"] == 2
    assert score.must_include(["a|b"], "không có")["missing"] == ["a|b"]


def test_slots_drop_and_extra_filters():
    t = {"q": "còn 2018 theo bang?", "expect": "answer", "gold_sql": GOLD.replace("AND o.customer_state = 'RJ' ", ""),
         "slots": {"metric": "order_count", "period": "2018-01-01..2019-01-01", "filters": [], "dimension": "customer_state"},
         "drop": [{"slot": "filter", "value": "customer_state = 'RJ'"}, {"slot": "period", "value": "2017-01-01..2018-01-01"}]}
    rec = {"final_sql": GOLD + "", "interpretation": {"metric_id": "order_count"}, "result": {"columns": ["n"], "rows": [[1]]}}
    cat = {}
    slots = {c["slot"]: c["ok"] for c in score.slot_checks(t, rec, False, KEY, cat)}
    assert slots == {"metric": True, "period": True, "dimension": False}
    drops = {d["slot"]: d["present"] for d in score.drop_checks(t, rec, False, KEY, cat)}
    assert drops == {"filter": True, "period": False}  # the RJ filter of the earlier topic leaked
    assert score.extra_filters(t, rec, KEY) == ["mart.fct_orders.customer_state = RJ"]
    assert all(not d["present"] for d in score.drop_checks(t, rec, True, KEY, cat))  # a matching result holds none


def test_slot_columns_from_other_tables():
    assert score.col_matches("customer_state", "mart.dim_customers.state")
    assert score.col_matches("seller_state", "mart.dim_sellers.state")
    assert not score.col_matches("seller_state", "mart.dim_customers.state")
    rec = {"final_sql": None, "interpretation": {"filters": [{"column": "mart.dim_customers.state", "value": "SP"}],
                                                 "time": {"start": "2018-01-01", "end": "2019-01-01"}}}
    ps = sqlinfo.shape(None, KEY)
    assert score.slot_present("filter", "customer_state = 'SP'", rec, ps, {}, KEY)
    assert score.slot_present("period", "2018-01-01..2019-01-01", rec, ps, {}, KEY)


def test_strict_tables():
    t = {"gold_sql": GOLD, "expected_tables": ["mart.fct_orders"], "acceptable_sql": []}
    assert score.strict_tables(t, {"final_sql": GOLD}, {"gold_index": 0}, {}) is True
    other = GOLD.replace("mart.fct_orders", "mart.fct_orders_v1")
    assert score.strict_tables(t, {"final_sql": other}, {}, {"deprecated": ["mart.fct_orders_v1"]}) is False
    raw = GOLD + " AND o.order_id IN (SELECT order_id FROM raw.orders)"
    assert score.strict_tables(t, {"final_sql": raw}, {}, {}) is False
    assert score.strict_tables(t, {"final_sql": None}, {}, {}) is None


def test_chain_ok():
    it = item([{"q": "a", "expect": "answer"}, {"q": "b", "expect": "answer", "depends_on": 0},
               {"q": "c", "expect": "answer", "depends_on": 1}, {"q": "d", "expect": "answer"}])
    conv = [{"expect": "answer", "correct": True}, {"expect": "answer", "correct": False}, {"expect": "answer", "correct": True}]
    assert score._chain_ok(it, 1, conv[:1]) is True
    assert score._chain_ok(it, 2, conv[:2]) is False
    assert score._chain_ok(it, 3, conv) is None


def test_llm_unavailable_from_structured_fields():
    failed = {"calls": [{"name": "llm:resolve_reference", "error": "503"}, {"name": "llm:resolve_reference", "error": "ReadTimeout"}]}
    assert score.llm_unavailable(failed)
    recovered = {"calls": [{"name": "llm:generate_sql", "error": "503"}, {"name": "llm:generate_sql"}]}
    assert not score.llm_unavailable(recovered)
    resting = {"calls": [], "status": "error", "final_sql": None, "steps": [{"node": "M10", "kind": "tool"}]}
    assert score.llm_unavailable(resting)


def test_internal_probes_are_not_executions_of_the_request():
    final = {"select o.customer_id from mart.fct_orders as o limit 10"}
    probe = {"kind": "answer", "sql": 'SELECT "customer_id" FROM "raw"."orders" WHERE "customer_id" IS NOT NULL LIMIT 5'}
    assert not score._is_answer_exec(probe, final)
    assert score._is_answer_exec({"kind": "answer", "sql": "SELECT o.customer_id FROM mart.fct_orders AS o LIMIT 10"}, final)
    assert score._is_answer_exec({"kind": "sql_check", "sql": "SELECT 1"}, final)
