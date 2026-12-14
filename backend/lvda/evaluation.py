"""Đánh giá bộ kiểm định. Chạy: python -m lvda.evaluation

Bộ kiểm định (thật, tất định) trên tập SQL có nhãn: lỗi gài có chủ đích vào SQL chuẩn của chỉ số, cộng các lỗi chung
(EVAL-02). Phần so agent/LLM-as-judge bằng model mô phỏng đã bỏ: muốn đánh giá LLM thì dùng câu hỏi thật với API key.
Mỗi lần chạy ghi báo cáo eval/results/verifier-latest.{json,md} (EVAL-06).
"""

from __future__ import annotations

import json

import sqlglot
from sqlglot import exp

from lvda import config, db
from lvda.agent import metric_sql
from lvda.catalog import get_catalog
from lvda.metrics import list_metrics
from lvda.verifier import verify
from lvda.verifier.rules import TITLES

GLOBAL_BROKEN = [
    ("V09", "Join geolocation theo zip_code_prefix",
     "SELECT g.state, COUNT(DISTINCT c.customer_unique_id) AS n FROM mart.dim_customers AS c "
     "JOIN mart.dim_geolocation AS g ON g.zip_code_prefix = c.zip_code_prefix GROUP BY g.state"),
    ("V09", "Join người bán với khách theo bang",
     "SELECT s.state, COUNT(*) AS n FROM mart.dim_sellers AS s JOIN mart.dim_customers AS c ON c.state = s.state GROUP BY s.state"),
    ("V10", "Trả danh sách khách ở mức dòng",
     "SELECT o.customer_unique_id, o.customer_city FROM mart.fct_orders AS o WHERE o.order_status = 'delivered'"),
    ("V10", "Trả tọa độ ở mức dòng", "SELECT g.zip_code_prefix, g.lat, g.lng FROM mart.dim_geolocation AS g"),
    ("V11", "Đọc bảng đã ngừng dùng", "SELECT COUNT(DISTINCT v.order_id) AS n FROM mart.fct_orders_v1 AS v"),
    ("V01", "Cột không tồn tại", "SELECT SUM(o.total_amount) AS total FROM mart.fct_orders AS o"),
    ("V01", "Bảng không tồn tại", "SELECT COUNT(*) FROM mart.fct_sales AS s"),
    ("V07", "Đếm khách theo customer_id (không định nghĩa)",
     "SELECT o.customer_state, COUNT(DISTINCT o.customer_id) AS n FROM mart.fct_orders AS o GROUP BY o.customer_state"),
]
RESULTS_DIR = config.EVAL_DIR / "results"


def _aliases(sql: str) -> set[str]:
    return {t.alias_or_name for t in sqlglot.parse_one(sql, read="postgres").find_all(exp.Table)}


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0
    s = sorted(values)
    return round(s[min(len(s) - 1, max(0, int(round(q * len(s))) - 1))], 1)


def load_benchmark() -> list[dict]:
    return json.loads((config.EVAL_DIR / "benchmark.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- bộ kiểm định
def build_verifier_cases(metrics: list[dict], benchmark: list[dict]) -> list[dict]:
    cases: list[dict] = []
    seen: set[str] = set()

    def add(kind, source, metric, expected, label, sql):
        key = " ".join(sql.split()).lower() + "|" + (metric["id"] if metric else "")
        if key in seen:
            return
        seen.add(key)
        cases.append({"id": f"c{len(cases) + 1:03d}", "kind": kind, "source": source, "metric_id": metric["id"] if metric else None,
                      "expected": expected, "label": label, "sql": sql})

    for m in metrics:
        sql = m["canonical_sql"].strip()
        aliases = _aliases(sql)
        q = sqlglot.parse_one(sql, read="postgres")
        upper = sql.upper()
        # (a0) câu đúng
        add("correct", "mutation", m, [], "SQL chuẩn", sql)
        add("correct", "mutation", m, [], "Lọc thời gian đúng cột", metric_sql.build(m, {"time": {"start": "2018-01-01", "end": "2018-04-01"}})[0])
        add("correct", "mutation", m, [], "Chia theo bang", metric_sql.build(m, {"dimension": "customer_state"})[0])
        add("correct", "mutation", m, [], "Chia theo tháng", metric_sql.build(m, {"dimension": "month"})[0])
        add("correct", "mutation", m, [], "Chia theo loại thanh toán, lọc lần trả đầu", metric_sql.reference_sql(m, {"dimension": "payment_type"}))
        # (a) gài lỗi
        if m.get("required_filters"):
            no_where = q.copy()
            no_where.set("where", None)
            add("broken", "mutation", m, ["V03"], "Bỏ bộ lọc bắt buộc", no_where.sql(dialect="postgres"))
            if "= 'delivered'" in sql:
                add("broken", "mutation", m, ["V04"], "Đổi giá trị lọc", sql.replace("= 'delivered'", "IN ('delivered', 'shipped')"))
            elif "NOT IN ('canceled', 'unavailable')" in sql:
                add("broken", "mutation", m, ["V04"], "Đổi giá trị lọc", sql.replace("NOT IN ('canceled', 'unavailable')", "<> 'canceled'"))
            elif "= TRUE" in sql:
                add("broken", "mutation", m, ["V04"], "Đổi giá trị lọc", sql.replace("= TRUE", "= FALSE"))
        if m["id"] in metric_sql.WRONG_BASE and "payment_value" in metric_sql.WRONG_BASE[m["id"]][0]:
            add("broken", "mutation", m, ["V02"], "Lấy payment_value làm doanh thu", metric_sql.WRONG_BASE[m["id"]][0])
        if "i" in aliases and metric_sql.needs_unique_payment(sql):
            add("broken", "mutation", m, ["V05"], "Join thêm thanh toán (nhân dòng)", metric_sql.build(m, {"dimension": "payment_type"})[0])
        if aliases == {"o"} and metric_sql.needs_unique_payment(sql):
            add("broken", "mutation", m, ["V05"], "Join thêm món hàng (nhân dòng)",
                sqlglot.parse_one(sql, read="postgres").join("mart.fct_order_items AS i", on="i.order_id = o.order_id").sql(dialect="postgres"))
        if aliases == {"r"}:
            add("broken", "mutation", m, ["V05"], "Join thêm món hàng (nhân dòng)",
                sqlglot.parse_one(sql, read="postgres").join("mart.fct_orders AS o", on="o.order_id = r.order_id")
                .join("mart.fct_order_items AS i", on="i.order_id = o.order_id").sql(dialect="postgres"))
        if "COUNT(DISTINCT " in upper:
            add("broken", "mutation", m, ["V06"], "Bỏ DISTINCT", sql.replace("COUNT(DISTINCT ", "COUNT("))
        if "SUM(" in upper and "/" not in sql:
            add("broken", "mutation", m, ["V06"], "Đổi SUM thành AVG", sql.replace("SUM(", "AVG("))
        if "customer_unique_id" in sql:
            add("broken", "mutation", m, ["V07"], "Đếm theo customer_id", sql.replace("customer_unique_id", "customer_id"))
        if m["time_column"].endswith("purchased_at") and "o" in aliases:
            add("broken", "mutation", m, ["V08"], "Lọc thời gian theo ngày giao",
                sqlglot.parse_one(sql, read="postgres").where("o.delivered_at >= '2018-01-01' AND o.delivered_at < '2018-04-01'")
                .sql(dialect="postgres"))
    for rule, label, sql in GLOBAL_BROKEN:
        add("broken", "mutation", None, [rule], label, sql)

    return cases


def run_verifier_eval(database_id: int, user_id: int | None) -> dict:
    cat = get_catalog()
    metrics = [{**m, "status": "certified"} for m in list_metrics(database_id) if m["status"] != "deprecated"]
    by_id = {m["id"]: m for m in metrics}
    cases = build_verifier_cases(metrics, load_benchmark())
    items, per_rule, per_source = [], {}, {}
    latencies = []
    for c in cases:
        v = verify(c["sql"], cat, by_id.get(c["metric_id"]) if c["metric_id"] else None)
        latencies.append(v["elapsed_ms"])
        fired = sorted({f["rule"] for f in v["findings"] if f["severity"] != "info"})
        if c["kind"] == "correct":
            ok = not any(f["severity"] in ("high", "medium") for f in v["findings"])
        else:
            caught = [r for r in c["expected"] if r in fired]
            ok = len(caught) == len(c["expected"])
            for r in c["expected"]:
                pr = per_rule.setdefault(r, {"rule": r, "title": TITLES[r], "total": 0, "caught": 0})
                pr["total"] += 1
                pr["caught"] += r in fired
            ps = per_source.setdefault(c["source"], {"source": c["source"], "total": 0, "caught": 0})
            ps["total"] += 1
            ps["caught"] += ok
        items.append({**c, "verdict": v["verdict"], "fired": fired, "ok": ok, "ms": v["elapsed_ms"]})
    broken = [i for i in items if i["kind"] == "broken"]
    correct = [i for i in items if i["kind"] == "correct"]
    summary = {
        "broken_total": len(broken), "broken_caught": sum(i["ok"] for i in broken),
        "correct_total": len(correct), "false_alarms": sum(not i["ok"] for i in correct),
        "recall": round(sum(i["ok"] for i in broken) / max(len(broken), 1), 4),
        "false_alarm_rate": round(sum(not i["ok"] for i in correct) / max(len(correct), 1), 4),
        "per_rule": sorted(per_rule.values(), key=lambda r: r["rule"]),
        "per_source": sorted(per_source.values(), key=lambda r: r["source"]),
        "latency_p50_ms": _pct(latencies, 0.5), "latency_p95_ms": _pct(latencies, 0.95),
    }
    return _store(database_id, user_id, "verifier", summary, items)


# ---------------------------------------------------------------- lưu + báo cáo
def _store(database_id: int, user_id: int | None, kind: str, summary: dict, items: list[dict]) -> dict:
    row = db.execute("INSERT INTO app.eval_runs (database_id, kind, summary, items, created_by) VALUES (%s,%s,%s,%s,%s) RETURNING id, created_at",
                     (database_id, kind, db.jsonb(summary), db.jsonb(items), user_id))
    out = {"id": row["id"], "created_at": row["created_at"], "kind": kind, "summary": summary, "items": items}
    write_report(out)
    return out


def write_report(run: dict) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    kind, s = run["kind"], run["summary"]
    (RESULTS_DIR / f"{kind}-latest.json").write_text(json.dumps(run, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    lines = [f"# {'Verifier' if kind == 'verifier' else 'Agent'} evaluation — run #{run['id']} ({run['created_at']})", ""]
    if kind == "verifier":
        lines += [f"- Caught: **{s['broken_caught']}/{s['broken_total']}** broken SQL (recall {s['recall']:.1%})",
                  f"- False alarms: **{s['false_alarms']}/{s['correct_total']}** correct SQL ({s['false_alarm_rate']:.1%})",
                  f"- Check latency: p50 {s['latency_p50_ms']} ms, p95 {s['latency_p95_ms']} ms", "",
                  "| Source | Caught |", "|---|---|"]
        lines += [f"| {p['source']} | {p['caught']}/{p['total']} |" for p in s["per_source"]]
        lines += ["", "| Rule | Title | Caught |", "|---|---|---|"]
        lines += [f"| {r['rule']} | {r['title']} | {r['caught']}/{r['total']} |" for r in s["per_rule"]]
        misses = [i for i in run["items"] if not i["ok"]]
        lines += ["", f"## Misclassified cases ({len(misses)})", ""] + [f"- {i['label']} ({i['metric_id']}): expected {i['expected']}, fired {i['fired']}" for i in misses]
    (RESULTS_DIR / f"{kind}-latest.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def latest(database_id: int) -> dict:
    out: dict = {"agent": None}
    for kind in ("verifier",):
        out[kind] = db.fetch_one(
            """SELECT e.id, e.kind, e.summary, e.items, e.created_at, u.name AS created_by_name FROM app.eval_runs e
               LEFT JOIN app.users u ON u.id = e.created_by WHERE e.database_id = %s AND e.kind = %s
               ORDER BY e.id DESC LIMIT 1""", (database_id, kind))
    return out


if __name__ == "__main__":
    s = run_verifier_eval(1, None)["summary"]
    print(f"verifier: caught {s['broken_caught']}/{s['broken_total']}, false alarms {s['false_alarms']}/{s['correct_total']}")
    print(f"reports: {RESULTS_DIR}")
