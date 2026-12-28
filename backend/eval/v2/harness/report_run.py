"""Score a run and write report.md / report.json / scores.jsonl into its directory; optionally against a baseline run."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import failures as fail
from . import report_md, sqlinfo, stats
from .score import load_run, score_run
from .util import read_json, resolve_run, write_json


def build(rd: Path) -> tuple[dict, list[dict], list[dict], list[dict]]:
    run = load_run(rd)
    scores = score_run(run)
    jp = read_json(rd / "judge_pointwise.json")
    judge = None
    if jp:
        jmap = {(r["item"], r["turn"], r["run"]): r for r in jp["rows"] if r.get("judge")}
        for s in scores:
            j = jmap.get((s["item"], s["turn"], s["run"]))
            if j:
                s["judge_score"] = j["judge"]["score"]
                s["self_judged"] = j["self_judged"]
                s["correct_with_judge"] = s["correct"] and j["judge"]["score"] >= 4
        judge = jp["summary"]
        judged = [s for s in scores if "correct_with_judge" in s]
        judge["correct_with_judge"] = stats.mean([float(s["correct_with_judge"]) for s in judged]) if judged else None
    recs = {(r["item"], r["run"]): r for r in run["records"]}
    fl = []
    for s in scores:
        r = recs.get((s["item"], s["run"]))
        rec = r["turns"][s["turn"]] if r and s["turn"] < len(r["turns"]) else None
        item = run["items"][s["item"]]
        cat = run["catalogs"].get(item["db_id"]) or {}
        f = fail.classify(s, rec, item["turns"][s["turn"]].get("gold_sql"), sqlinfo.register_schema(cat.get("schema")))
        if f:
            fl.append(f)
    m = report_md.aggregate(scores, run, judge)
    return m, scores, fl, [run]


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m eval.v2.report")
    ap.add_argument("run", help="run id or directory")
    ap.add_argument("--baseline", default=None, help="baseline run id or directory for the paired comparison")
    ap.add_argument("--rehydrate", action="store_true",
                    help="older runs: re-run (read-only) recorded non-final SQL to recover comparison/reference tables")
    ap.add_argument("--refresh-pii", action="store_true", help="add PII lineage and the current PII policy to the catalog dumps")
    a = ap.parse_args(argv)
    rd = resolve_run(a.run)
    if a.rehydrate or a.refresh_pii:
        from . import rescore

        if a.refresh_pii:
            print("pii:", rescore.refresh_pii(rd))
        if a.rehydrate:
            print("rehydrated:", rescore.rehydrate(rd))
    m, scores, fl, (run,) = build(rd)
    clusters = fail.cluster(fl)
    cmp_ = None
    base_id = None
    if a.baseline:
        bd = resolve_run(a.baseline)
        _, base_scores, _, _ = build(bd)
        cmp_ = report_md.compare_runs(base_scores, scores)
        base_id = bd.name
    md = report_md.render(m, run, fl, clusters, cmp_, base_id)
    (rd / "report.md").write_text(md, encoding="utf-8")
    write_json(rd / "report.json", {"metrics": m, "comparison": cmp_, "baseline": base_id, "failure_clusters": clusters,
                                    "failures": fl})
    with (rd / "scores.jsonl").open("w", encoding="utf-8") as f:
        for s in scores:
            f.write(json.dumps(s, ensure_ascii=False, default=str) + "\n")
    ns = m["north_star"]
    print(f"EX {report_md.f_ci(ns)} | security {'PASS' if m['security']['pass'] else 'FAIL'} | behaviour "
          f"{report_md.f_ci(m['behaviour']['accuracy'])} | p95 data {report_md.f_ms(m['latency_ms']['data_questions']['p95'])}")
    print(f"report: {rd / 'report.md'}")
