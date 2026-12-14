"""Hỏi trên warehouse không phải Olist mẫu: không khóa chat, luật phạm vi theo dữ liệu, gợi ý lưu chỉ số."""

import pytest

from lvda import db
from lvda.agent import metric_sql
from lvda.catalog import is_catalog_only
from lvda.hints import draft_yaml, shape_of
from lvda.rag.m2_m3 import route


@pytest.fixture(scope="module")
def custom_id() -> int:
    row = db.fetch_one("SELECT id FROM app.databases WHERE settings ? 'warehouse' ORDER BY id LIMIT 1")
    assert row and is_catalog_only(row["id"])
    return row["id"]


def _st(dbid: int, ascii_q: str) -> dict:
    return {"ctx": {"database_id": dbid}, "question_ascii": ascii_q, "rewritten_question": ascii_q, "lexicon_hits": [],
            "time_ctx": {}, "followup": {}, "threshold": None}


def test_olist_scope_rules_only_on_sample(custom_id):
    # Olist mẫu: năm ngoài khoảng dữ liệu thật bị từ chối ngay ở M2 (khoảng đọc từ warehouse, không viết cứng)
    r0 = route({**_st(1, "doanh thu nam 2030"), "lexicon_hits": []})
    assert r0["intent"] == "out_of_scope" and "2030" in r0["reason"]
    # chủ đề không còn bị chặn theo từ khóa: “chi phí vận chuyển” có cột freight_value, M10 quyết trên schema thật
    assert route({**_st(1, "chi phi van chuyen nam 2018"), "lexicon_hits": []})["reason"] is None
    # warehouse khác: khoảng năm là của chính warehouse đó, không phải của Olist
    from lvda.profile import data_range

    r = route(_st(custom_id, "loi nhuan nam 2030"))
    rng = data_range(custom_id)
    assert "2016" not in (r.get("reason") or "") or (rng and rng["start"].year <= 2016)
    if rng and rng["start"].year <= 2030 <= rng["end"].year:
        assert r["adapter"] != "rules" or r["intent"] != "out_of_scope"


def _run(sql: str, measures: list, filters: list, times: list, tables: list) -> dict:
    fp = {"measures": measures, "filters": filters, "time_columns": times, "tables": tables}
    return {"input_kind": "question", "status": "answered", "metric": None, "question": "Doanh thu năm 2025?", "final_sql": sql,
            "attempts": [{"verification": {"fingerprint": fp}}]}


def test_same_calculation_shares_shape_across_periods():
    m = [{"agg": "SUM", "distinct": False, "columns": ["s.orders.total"]}]
    t = ["s.orders.created_at"]
    a = _run("", m, [{"column": "s.orders.created_at", "op": ">=", "value": "2025-01-01", "clause": "where"}], t, ["s.orders"])
    b = _run("", m, [{"column": "s.orders.created_at", "op": ">=", "value": "2024-03-01", "clause": "where"}], t, ["s.orders"])
    c = _run("", m, [{"column": "s.orders.status", "op": "=", "value": "paid", "clause": "where"}], t, ["s.orders"])
    assert shape_of(a) == shape_of(b) != shape_of(c)
    assert shape_of({**a, "metric": {"id": "x"}}) is None  # đã đi qua chỉ số chuẩn thì không gợi ý


def test_draft_drops_period_and_breakdown(custom_id):
    sql = ("SELECT DATE_TRUNC('month', o.created_at) AS thang, SUM(o.total) AS doanh_thu FROM s.orders AS o "
           "WHERE o.created_at >= '2025-01-01' AND o.status = 'paid' GROUP BY 1 ORDER BY 1 LIMIT 12")
    run = _run(sql, [{"agg": "SUM", "distinct": False, "columns": ["s.orders.total"]}], [], ["s.orders.created_at"], ["s.orders"])
    y = draft_yaml(custom_id, run)
    assert "time_column: s.orders.created_at" in y and "\nname_vi: Doanh thu\n" in y and "id: doanh_thu\n" in y
    body = y.split("canonical_sql:")[1]
    assert "SUM(o.total)" in body and "status = 'paid'" in body
    assert "created_at >=" not in body and "GROUP BY" not in body and "LIMIT" not in body and "thang" not in body


def test_metric_time_filter_uses_own_alias():
    metric = {"id": "rev", "canonical_sql": "SELECT SUM(x.total) AS rev FROM s.orders AS x", "time_column": "s.orders.created_at"}
    sql, _ = metric_sql.build(metric, {"time": {"start": "2025-01-01", "end": "2026-01-01"}, "dimension": "month"})
    assert "x.created_at >= '2025-01-01'" in sql and "DATE_TRUNC('MONTH', X.CREATED_AT)" in sql.upper()
    assert "mart.fct_orders" not in sql


def test_starters_come_from_this_warehouse(custom_id):
    from lvda.catalog import catalog_for
    from lvda.starters import starters
    from lvda.verifier import verify

    s = starters(custom_id)
    cat = catalog_for(custom_id)
    assert s["questions"] and all("mart." not in q["q"] for q in s["questions"])
    for x in s["sqls"]:  # mỗi câu SQL gợi ý đúng là bị bộ kiểm bắt, đúng luật ghi trên nhãn
        v = verify(x["sql"], cat)
        assert x["tag"] in {f["rule"] for f in v["findings"]} and v["verdict"] in ("red", "yellow")
