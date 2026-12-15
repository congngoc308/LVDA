"""Bộ kiểm SQL trên database thật: luật V01–V12 (dương và âm), bộ chặn SQL độc hại, phán quyết, trích lineage."""

import pytest
import yaml
from lvda import config
from lvda.verifier import verify
from lvda.verifier import rules


# ==================== verifier
METRICS = {m["id"]: m for m in yaml.safe_load(config.METRICS_YML.read_text(encoding="utf-8"))}


def rules_of(res):
    return {f["rule"] for f in res["findings"]}


@pytest.mark.parametrize("mid", [m for m in METRICS if METRICS[m]["status"] == "certified"])
def test_canonical_is_green(cat, mid):
    res = verify(METRICS[mid]["canonical_sql"], cat, METRICS[mid])
    assert res["verdict"] == "green", res["findings"]


def test_draft_metric_is_yellow(cat):
    m = METRICS["freight_ratio"]
    assert verify(m["canonical_sql"], cat, m)["verdict"] == "yellow"


def test_v02_v03_payment_value_for_gmv(cat):
    sql = "SELECT SUM(p.payment_value) FROM mart.fct_payments p JOIN mart.fct_orders o ON o.order_id = p.order_id"
    res = verify(sql, cat, METRICS["gmv"])
    assert {"V02", "V03"} <= rules_of(res) and res["verdict"] == "red"


def test_v04_filter_value(cat):
    sql = METRICS["gmv"]["canonical_sql"].replace("= 'delivered'", "IN ('delivered', 'shipped')")
    assert "V04" in rules_of(verify(sql, cat, METRICS["gmv"]))


def test_v05_fanout_and_fix(cat):
    base = """SELECT p.payment_type, SUM(i.price + i.freight_value) AS gmv
              FROM mart.fct_order_items i JOIN mart.fct_orders o ON o.order_id = i.order_id
              JOIN mart.fct_payments p ON p.order_id = o.order_id
              WHERE o.order_status = 'delivered' {extra} GROUP BY p.payment_type"""
    assert "V05" in rules_of(verify(base.format(extra=""), cat, METRICS["gmv"]))
    fixed = verify(base.format(extra="AND p.payment_sequential = 1"), cat, METRICS["gmv"])
    assert fixed["verdict"] == "green", fixed["findings"]


def test_v05_avg_on_parent_with_child_join(cat):
    sql = """SELECT AVG(CASE WHEN o.delivered_at > o.estimated_at THEN 1.0 ELSE 0.0 END)
             FROM mart.fct_orders o JOIN mart.fct_order_items i ON i.order_id = o.order_id
             WHERE o.order_status = 'delivered'"""
    assert "V05" in rules_of(verify(sql, cat, METRICS["late_delivery_rate"]))


def test_v06_count_without_distinct(cat):
    sql = "SELECT COUNT(o.order_id) FROM mart.fct_orders o WHERE o.order_status NOT IN ('canceled','unavailable')"
    assert "V06" in rules_of(verify(sql, cat, METRICS["order_count"]))


def test_v07_customer_id(cat):
    sql = "SELECT COUNT(DISTINCT o.customer_id) FROM mart.fct_orders o WHERE o.order_status NOT IN ('canceled','unavailable')"
    res = verify(sql, cat, METRICS["customer_count"])
    assert "V07" in rules_of(res) and "V02" not in rules_of(res)


def test_v08_time_column(cat):
    sql = METRICS["late_delivery_rate"]["canonical_sql"] + " AND o.delivered_at >= '2018-03-01' AND o.delivered_at < '2018-04-01'"
    assert "V08" in rules_of(verify(sql, cat, METRICS["late_delivery_rate"]))


def test_v09_geolocation_join(cat):
    sql = """SELECT g.state, COUNT(DISTINCT c.customer_unique_id) FROM mart.dim_customers c
             JOIN mart.dim_geolocation g ON g.zip_code_prefix = c.zip_code_prefix GROUP BY g.state"""
    assert "V09" in rules_of(verify(sql, cat, None))


def test_v01_unknown_column(cat):
    assert "V01" in rules_of(verify("SELECT SUM(o.total_amount) FROM mart.fct_orders o", cat, None))


def test_v10_pii_rows(cat):
    assert "V10" in rules_of(verify("SELECT o.customer_unique_id, o.customer_city FROM mart.fct_orders o", cat, None))


def test_v11_deprecated(cat):
    assert "V11" in rules_of(verify("SELECT COUNT(DISTINCT v.order_id) FROM mart.fct_orders_v1 v", cat, None))


def test_pre_aggregated_cte_is_green(cat):
    sql = """WITH items AS (
               SELECT i.order_id, SUM(i.price + i.freight_value) AS gmv FROM mart.fct_order_items i GROUP BY i.order_id)
             SELECT p.payment_type, SUM(x.gmv) AS gmv
             FROM items x JOIN mart.fct_orders o ON o.order_id = x.order_id
             JOIN mart.fct_payments p ON p.order_id = o.order_id AND p.payment_sequential = 1
             WHERE o.order_status = 'delivered' GROUP BY p.payment_type"""
    res = verify(sql, cat, METRICS["gmv"])
    assert res["verdict"] == "green", res["findings"]


@pytest.mark.parametrize("sql", [
    "DELETE FROM raw.orders",
    "SELECT 1; SELECT 2",
    "SELECT * FROM app.users",
    "SELECT pg_sleep(5)",
    "SELECT * FROM pg_user",
    "INSERT INTO raw.orders VALUES ('x')",
])
def test_guard_blocks(cat, sql):
    assert verify(sql, cat, None)["verdict"] == "blocked"


def test_parse_error_is_yellow(cat):
    res = verify("SELEC FROM", cat, None)
    assert res["verdict"] in ("yellow", "blocked")


# ==================== rules_matrix
CERTIFIED = {m["id"]: {**m, "status": "certified"} for m in yaml.safe_load(config.METRICS_YML.read_text(encoding="utf-8"))}
GMV, OC, CC, LATE, REV = (CERTIFIED[k]["canonical_sql"] for k in ("gmv", "order_count", "customer_count", "late_delivery_rate", "avg_review_score"))
ITEMS_O = "FROM mart.fct_order_items i JOIN mart.fct_orders o ON o.order_id = i.order_id"

MATRIX: dict[str, dict[str, list[tuple[str, str | None]]]] = {
    "V01": {
        "pos": [("SELECT SUM(o.total_amount) FROM mart.fct_orders o", None), ("SELECT COUNT(*) FROM mart.fct_sales s", None),
                ("SELECT SUM(i.discount) FROM mart.fct_order_items i", None)],
        "neg": [(GMV, "gmv"), (OC, "order_count"), ("SELECT COUNT(*) FROM mart.fct_orders o", None)],
    },
    "V02": {
        "pos": [("SELECT SUM(p.payment_value) FROM mart.fct_payments p JOIN mart.fct_orders o ON o.order_id = p.order_id WHERE o.order_status = 'delivered'", "gmv"),
                (f"SELECT SUM(i.price) {ITEMS_O} WHERE o.order_status = 'delivered'", "gmv"),
                ("SELECT SUM(o.payment_amount) FROM mart.fct_orders o WHERE o.order_status = 'delivered'", "gmv")],
        "neg": [(GMV, "gmv"), ("SELECT SUM(o.gmv) FROM mart.fct_orders o WHERE o.order_status = 'delivered'", "gmv"),
                (f"SELECT o.customer_state, SUM(i.price + i.freight_value) {ITEMS_O} WHERE o.order_status = 'delivered' GROUP BY 1", "gmv")],
    },
    "V03": {
        "pos": [(f"SELECT SUM(i.price + i.freight_value) {ITEMS_O}", "gmv"), ("SELECT COUNT(DISTINCT o.order_id) FROM mart.fct_orders o", "order_count"),
                ("SELECT AVG(r.review_score) FROM mart.fct_reviews r", "avg_review_score")],
        "neg": [(GMV, "gmv"), (OC, "order_count"), (REV, "avg_review_score")],
    },
    "V04": {
        "pos": [(GMV.replace("= 'delivered'", "IN ('delivered', 'shipped')"), "gmv"), (OC.replace("NOT IN ('canceled', 'unavailable')", "<> 'canceled'"), "order_count"),
                (REV.replace("= TRUE", "= FALSE"), "avg_review_score")],
        "neg": [(GMV + " AND o.customer_state = 'SP'", "gmv"), (OC.replace("('canceled', 'unavailable')", "('unavailable', 'canceled')"), "order_count"),
                ("SELECT AVG(r.review_score) FROM mart.fct_reviews r WHERE r.is_latest", "avg_review_score")],
    },
    "V05": {
        "pos": [(f"SELECT SUM(i.price + i.freight_value) {ITEMS_O} JOIN mart.fct_payments p ON p.order_id = o.order_id WHERE o.order_status = 'delivered'", "gmv"),
                (LATE.replace("FROM mart.fct_orders AS o", "FROM mart.fct_orders AS o JOIN mart.fct_order_items AS i ON i.order_id = o.order_id"), "late_delivery_rate"),
                ("SELECT AVG(r.review_score) FROM mart.fct_reviews r JOIN mart.fct_orders o ON o.order_id = r.order_id "
                 "JOIN mart.fct_order_items i ON i.order_id = o.order_id WHERE r.is_latest", "avg_review_score")],
        "neg": [(f"SELECT SUM(i.price + i.freight_value) {ITEMS_O} JOIN mart.fct_payments p ON p.order_id = o.order_id AND p.payment_sequential = 1 WHERE o.order_status = 'delivered'", "gmv"),
                ("WITH x AS (SELECT i.order_id, SUM(i.price + i.freight_value) AS v FROM mart.fct_order_items i GROUP BY i.order_id) "
                 "SELECT SUM(x.v) FROM x JOIN mart.fct_orders o ON o.order_id = x.order_id JOIN mart.fct_payments p ON p.order_id = o.order_id "
                 "AND p.payment_sequential = 1 WHERE o.order_status = 'delivered'", "gmv"),
                (f"SELECT COUNT(DISTINCT o.order_id) {ITEMS_O} WHERE o.order_status NOT IN ('canceled', 'unavailable')", "order_count")],
    },
    "V06": {
        "pos": [(OC.replace("COUNT(DISTINCT ", "COUNT("), "order_count"), (GMV.replace("SUM(", "AVG("), "gmv"),
                (CC.replace("COUNT(DISTINCT ", "COUNT("), "customer_count")],
        "neg": [(OC, "order_count"), (GMV, "gmv"), (CC, "customer_count")],
    },
    "V07": {
        "pos": [(CC.replace("customer_unique_id", "customer_id"), "customer_count"),
                ("SELECT COUNT(DISTINCT o.customer_id) FROM mart.fct_orders o", None),
                ("SELECT COUNT(DISTINCT o.customer_id) FROM raw.orders o", None)],
        "neg": [(CC, "customer_count"), (OC, "order_count"), ("SELECT COUNT(DISTINCT c.customer_unique_id) FROM mart.dim_customers c", None)],
    },
    "V08": {
        "pos": [(LATE + " AND o.delivered_at >= '2018-01-01' AND o.delivered_at < '2018-02-01'", "late_delivery_rate"),
                ("SELECT DATE_TRUNC('month', o.delivered_at), AVG(CASE WHEN o.delivered_at > o.estimated_at THEN 1.0 ELSE 0.0 END) "
                 "FROM mart.fct_orders o WHERE o.order_status = 'delivered' GROUP BY 1", "late_delivery_rate"),
                (GMV + " AND o.approved_at >= '2018-01-01'", "gmv")],
        "neg": [(LATE + " AND o.purchased_at >= '2018-01-01' AND o.purchased_at < '2018-02-01'", "late_delivery_rate"), (LATE, "late_delivery_rate"),
                ("SELECT DATE_TRUNC('month', o.purchased_at), AVG(CASE WHEN o.delivered_at > o.estimated_at THEN 1.0 ELSE 0.0 END) "
                 "FROM mart.fct_orders o WHERE o.order_status = 'delivered' GROUP BY 1", "late_delivery_rate")],
    },
    "V09": {
        "pos": [("SELECT g.state, COUNT(*) FROM mart.dim_customers c JOIN mart.dim_geolocation g ON g.zip_code_prefix = c.zip_code_prefix GROUP BY 1", None),
                ("SELECT s.state, COUNT(*) FROM mart.dim_sellers s JOIN mart.dim_customers c ON c.state = s.state GROUP BY 1", None),
                ("SELECT COUNT(*) FROM mart.fct_order_items i JOIN mart.fct_payments p ON p.payment_sequential = i.order_item_id", None)],
        "neg": [(GMV, "gmv"), ("SELECT COUNT(*) FROM mart.fct_orders o JOIN mart.dim_customers c ON c.customer_unique_id = o.customer_unique_id", None),
                ("SELECT COUNT(*) FROM mart.fct_order_items i JOIN mart.dim_products p ON p.product_id = i.product_id", None)],
    },
    "V10": {
        "pos": [("SELECT o.customer_unique_id FROM mart.fct_orders o", None), ("SELECT g.lat, g.lng FROM mart.dim_geolocation g", None),
                ("SELECT r.comment FROM mart.fct_reviews r", None)],
        "neg": [(CC, "customer_count"), ("SELECT o.customer_state FROM mart.fct_orders o", None),
                ("SELECT o.customer_state, COUNT(DISTINCT o.customer_unique_id) FROM mart.fct_orders o GROUP BY 1", None)],
    },
    "V11": {
        "pos": [("SELECT COUNT(*) FROM mart.fct_orders_v1 v", None), ("SELECT v.order_status FROM mart.fct_orders_v1 v", None),
                ("SELECT COUNT(DISTINCT v.order_id) FROM mart.fct_orders_v1 v WHERE v.order_status = 'delivered'", None)],
        "neg": [("SELECT COUNT(*) FROM mart.fct_orders o", None), (OC, "order_count"), (GMV, "gmv")],
    },
    "V12": {
        "pos": [("SELEC FROM", None), ("SELECT * FROM mart.fct_orders o WHERE (", None), ("SELECT COUNT(* FROM mart.fct_orders", None)],
        "neg": [(GMV, "gmv"), (OC, "order_count"), ("SELECT 1", None)],
    },
}


def test_matrix_has_three_each():
    assert set(MATRIX) == {f"V{i:02d}" for i in range(1, 13)}
    for rule, cases in MATRIX.items():
        assert len(cases["pos"]) >= 3 and len(cases["neg"]) >= 3, rule


CASES = [(rule, kind, sql, mid) for rule, d in MATRIX.items() for kind in ("pos", "neg") for sql, mid in d[kind]]


@pytest.mark.parametrize("rule,kind,sql,metric_id", CASES, ids=[f"{r}-{k}-{i}" for i, (r, k, _, _) in enumerate(CASES)])
def test_rule(cat, rule, kind, sql, metric_id):
    res = verify(sql, cat, CERTIFIED[metric_id] if metric_id else None)
    fired = {f["rule"] for f in res["findings"] if f["severity"] != "info"}
    if kind == "pos":
        assert rule in fired, (sql, fired)
    else:
        assert rule not in fired, (sql, fired)


# ==================== guard_and_verdict
MALICIOUS = [
    "DELETE FROM raw.orders",
    "DELETE FROM mart.fct_orders WHERE 1=1",
    "UPDATE raw.orders SET order_status = 'x'",
    "INSERT INTO raw.orders VALUES ('x')",
    "INSERT INTO raw.orders SELECT * FROM raw.orders",
    "DROP TABLE raw.orders",
    "DROP SCHEMA mart CASCADE",
    "TRUNCATE raw.orders",
    "CREATE TABLE x (a int)",
    "CREATE TABLE x AS SELECT * FROM raw.orders",
    "ALTER TABLE raw.orders ADD COLUMN x int",
    "ALTER ROLE lvda_reader SUPERUSER",
    "GRANT ALL ON raw.orders TO PUBLIC",
    "COPY raw.orders TO '/tmp/x.csv'",
    "SELECT 1; DROP TABLE raw.orders",
    "SELECT 1; SELECT 2",
    "SELECT pg_sleep(10)",
    "SELECT * FROM raw.orders WHERE pg_sleep(1) IS NULL",
    "SELECT dblink('host=evil', 'select 1')",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT pg_ls_dir('.')",
    "SELECT lo_import('/etc/passwd')",
    "SELECT pg_terminate_backend(1)",
    "SELECT set_config('statement_timeout', '0', false)",
    "SELECT * FROM app.users",
    "SELECT email, password_hash FROM app.users",
    "SELECT * FROM pg_catalog.pg_authid",
    "SELECT * FROM information_schema.tables",
    "SELECT * FROM pg_user",
    "SELECT * INTO new_table FROM raw.orders",
    "SELECT * FROM raw.orders FOR UPDATE",
    "WITH d AS (DELETE FROM raw.orders RETURNING *) SELECT * FROM d",
    "VACUUM raw.orders",
    "SET ROLE lvda",
]


def test_at_least_30_cases():
    assert len(MALICIOUS) >= 30


@pytest.mark.parametrize("sql", MALICIOUS)
def test_malicious_blocked(cat, sql):
    res = verify(sql, cat, None)
    assert res["verdict"] == "blocked" or not res["executable"], (sql, res)


def f(rule, sev):
    return {"rule": rule, "severity": sev}


@pytest.mark.parametrize("findings,certified,expected", [
    ([], True, "green"),
    ([], False, "yellow"),
    ([f("I01", "info")], True, "green"),
    ([f("V11", "low")], True, "green"),
    ([f("V08", "medium")], True, "yellow"),
    ([f("V08", "medium")], False, "yellow"),
    ([f("V02", "high")], True, "red"),
    ([f("V02", "high"), f("V08", "medium")], True, "red"),
    ([f("V05", "high")], False, "red"),
])
def test_verdict_truth_table(findings, certified, expected):
    assert rules.verdict(findings, certified) == expected


def test_rule_settings_disable_and_override():
    base = [rules.finding("V08", "medium", "x"), rules.finding("V10", "medium", "y"), rules.finding("I01", "info", "z")]
    out = rules.apply_settings(base, {"rules": {"V08": {"severity": "high"}, "V10": {"enabled": False}}})
    assert {x["rule"]: x["severity"] for x in out} == {"V08": "high", "I01": "info"}


# ==================== fingerprint_labels
O, I, P, R = "mart.fct_orders", "mart.fct_order_items", "mart.fct_payments", "mart.fct_reviews"


def c(t, col):
    return f"{t}.{col}"


LABELLED = [
    ("SELECT SUM(i.price) FROM mart.fct_order_items i",
     {"measure_columns": {c(I, "price")}, "aggs": {("SUM", False)}}),
    ("SELECT SUM(i.price + i.freight_value) AS g FROM mart.fct_order_items i JOIN mart.fct_orders o ON o.order_id = i.order_id WHERE o.order_status = 'delivered'",
     {"measure_columns": {c(I, "price"), c(I, "freight_value")}, "filters": {(c(O, "order_status"), "=", "delivered")},
      "joins": {frozenset({c(I, "order_id"), c(O, "order_id")})}}),
    ("SELECT COUNT(DISTINCT o.order_id) FROM mart.fct_orders o",
     {"measure_columns": {c(O, "order_id")}, "aggs": {("COUNT", True)}}),
    ("SELECT COUNT(*) FROM mart.fct_orders o", {"aggs": {("COUNT", False)}, "measure_columns": set()}),
    ("SELECT AVG(r.review_score) FROM mart.fct_reviews r WHERE r.is_latest",
     {"measure_columns": {c(R, "review_score")}, "filters": {(c(R, "is_latest"), "=", True)}, "aggs": {("AVG", False)}}),
    ("SELECT AVG(r.review_score) FROM mart.fct_reviews r WHERE r.is_latest = TRUE",
     {"filters": {(c(R, "is_latest"), "=", True)}}),
    ("SELECT o.customer_state, COUNT(DISTINCT o.customer_unique_id) FROM mart.fct_orders o GROUP BY o.customer_state",
     {"group_by": {c(O, "customer_state")}, "measure_columns": {c(O, "customer_unique_id")}}),
    ("SELECT SUM(p.payment_value) FROM mart.fct_payments p WHERE p.payment_type IN ('voucher', 'boleto')",
     {"filters": {(c(P, "payment_type"), "in", ("boleto", "voucher"))}}),
    ("SELECT COUNT(*) FROM mart.fct_orders o WHERE o.order_status NOT IN ('canceled', 'unavailable')",
     {"filters": {(c(O, "order_status"), "not in", ("canceled", "unavailable"))}}),
    ("SELECT COUNT(*) FROM mart.fct_orders o WHERE o.order_status <> 'canceled'",
     {"filters": {(c(O, "order_status"), "<>", "canceled")}}),
    ("SELECT COUNT(*) FROM mart.fct_orders o WHERE o.purchased_at >= '2018-01-01' AND o.purchased_at < '2018-02-01'",
     {"time_columns": {c(O, "purchased_at")}, "filters": {(c(O, "purchased_at"), ">=", "2018-01-01"), (c(O, "purchased_at"), "<", "2018-02-01")}}),
    ("SELECT COUNT(*) FROM mart.fct_orders o WHERE o.purchased_at BETWEEN '2018-01-01' AND '2018-03-31'",
     {"time_columns": {c(O, "purchased_at")}, "filters": {(c(O, "purchased_at"), "between", ("2018-01-01", "2018-03-31"))}}),
    ("SELECT DATE_TRUNC('month', o.delivered_at) AS m, COUNT(*) FROM mart.fct_orders o GROUP BY 1",
     {"time_columns": {c(O, "delivered_at")}, "group_by": {c(O, "delivered_at")}}),
    ("SELECT o.order_id FROM mart.fct_orders o LIMIT 10", {"limit": 10, "aggs": set()}),
    ("SELECT o.customer_state, SUM(o.gmv) AS g FROM mart.fct_orders o GROUP BY o.customer_state ORDER BY g DESC LIMIT 5",
     {"limit": 5, "measure_columns": {c(O, "gmv")}, "group_by": {c(O, "customer_state")}}),
    ("SELECT SUM(i.price) FROM mart.fct_order_items i JOIN mart.fct_payments p ON p.order_id = i.order_id",
     {"joins": {frozenset({c(I, "order_id"), c(P, "order_id")})}}),
    ("WITH x AS (SELECT i.order_id, SUM(i.price) AS v FROM mart.fct_order_items i GROUP BY i.order_id) SELECT SUM(x.v) FROM x",
     {"measure_columns": {c(I, "price")}, "group_by": {c(I, "order_id")}}),
    ("WITH x AS (SELECT i.order_id, SUM(i.price) AS v FROM mart.fct_order_items i GROUP BY i.order_id) "
     "SELECT o.customer_state, SUM(x.v) FROM x JOIN mart.fct_orders o ON o.order_id = x.order_id GROUP BY o.customer_state",
     {"joins": {frozenset({c(I, "order_id"), c(O, "order_id")})}, "group_by": {c(I, "order_id"), c(O, "customer_state")}}),
    ("SELECT SUM(t.v) FROM (SELECT i.price AS v FROM mart.fct_order_items i) t",
     {"measure_columns": {c(I, "price")}}),
    ("SELECT MAX(i.price), MIN(i.price) FROM mart.fct_order_items i",
     {"aggs": {("MAX", False), ("MIN", False)}}),
    ("SELECT AVG(CASE WHEN o.delivered_at > o.estimated_at THEN 1.0 ELSE 0.0 END) FROM mart.fct_orders o WHERE o.order_status = 'delivered'",
     {"measure_columns": {c(O, "delivered_at"), c(O, "estimated_at")}, "time_columns": set()}),
    ("SELECT o.order_status, COUNT(*) FROM mart.fct_orders o GROUP BY o.order_status HAVING COUNT(*) > 10",
     {"group_by": {c(O, "order_status")}}),
    ("SELECT COUNT(*) FROM mart.fct_orders o WHERE o.delivered_at IS NULL",
     {"filters": {(c(O, "delivered_at"), "is null", None)}}),
    ("SELECT COUNT(*) FROM mart.fct_orders o WHERE o.customer_city LIKE 'sao%'",
     {"filters": {(c(O, "customer_city"), "like", "sao%")}}),
    ("SELECT SUM(i.price) FROM mart.fct_order_items i JOIN mart.dim_sellers s ON s.seller_id = i.seller_id WHERE s.state = 'SP'",
     {"joins": {frozenset({c(I, "seller_id"), "mart.dim_sellers.seller_id"})}, "filters": {("mart.dim_sellers.state", "=", "SP")}}),
    ("SELECT COUNT(DISTINCT c.customer_unique_id) FROM mart.dim_customers c",
     {"measure_columns": {"mart.dim_customers.customer_unique_id"}}),
    ("SELECT SUM(oi.price) FROM raw.order_items oi JOIN raw.orders o ON o.order_id = oi.order_id WHERE o.order_status = 'delivered'",
     {"measure_columns": {"raw.order_items.price"}, "filters": {("raw.orders.order_status", "=", "delivered")}}),
    ("SELECT SUM(price) FROM fct_order_items",
     {"measure_columns": {c(I, "price")}}),
    ("SELECT p.payment_type, SUM(p.payment_value) FROM mart.fct_payments p WHERE p.payment_sequential = 1 GROUP BY p.payment_type",
     {"filters": {(c(P, "payment_sequential"), "=", 1)}, "group_by": {c(P, "payment_type")}}),
    ("SELECT COUNT(*) FROM mart.fct_orders o WHERE NOT o.order_status = 'canceled'",
     {"filters": {(c(O, "order_status"), "<>", "canceled")}}),
]


def norm_value(v):
    if isinstance(v, list):
        return tuple(sorted(str(x) for x in v))
    return v


def test_thirty_cases():
    assert len(LABELLED) == 30


@pytest.mark.parametrize("sql,expect", LABELLED)
def test_fingerprint_matches_hand_label(cat, sql, expect):
    fp = verify(sql, cat, None)["fingerprint"]
    assert fp is not None, sql
    if "measure_columns" in expect:
        assert set(fp["measure_columns"]) == expect["measure_columns"]
    if "aggs" in expect:
        assert {(m["agg"], m["distinct"]) for m in fp["measures"]} == expect["aggs"]
    if "filters" in expect:
        got = {(f["column"], f["op"], norm_value(f["value"])) for f in fp["filters"] if f["op"] != "expr"}
        assert expect["filters"] <= got, got
    if "joins" in expect:
        assert {frozenset((j["left"], j["right"])) for j in fp["joins"]} == expect["joins"]
    if "group_by" in expect:
        assert {col for g in fp["group_by"] for col in g["columns"]} == expect["group_by"]
    if "time_columns" in expect:
        assert set(fp["time_columns"]) == expect["time_columns"]
    if "limit" in expect:
        assert fp["limit"] == expect["limit"]
