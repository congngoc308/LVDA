"""V1 engine: defects found in review (24/12/2026), each pinned by a test. No model call; the sample warehouse (db 1) is
read only through the catalog, the verifier and stubbed executions."""

from __future__ import annotations

import pytest

from lvda.v1 import guard

DB = 1


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setenv("LVDA_TODAY", "2026-12-23")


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

