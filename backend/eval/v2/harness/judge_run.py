"""Judge passes over a run directory: pointwise (text/refuse turns by default) and pairwise between two runs."""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import stats
from .judge_core import JUDGE_MODEL, Judge, history_text
from .score import load_run
from .util import RESULTS_DIR, read_json, resolve_run, write_json

CALIBRATION = RESULTS_DIR / "_judge_calibration.json"


def _turns(run: dict, expects: set[str]):
    for r in sorted(run["records"], key=lambda x: (x["item"], x["run"])):
        item = run["items"][r["item"]]
        for i, rec in enumerate(r["turns"]):
            if i < len(item["turns"]) and item["turns"][i].get("expect") in expects:
                yield item, i, r, rec


def _evidence(run: dict, item: dict, i: int) -> dict | None:
    g = run["gold"].get(f"{item['id']}|{i}") or {}
    return g.get("live")


def pointwise(rd: Path, expects: set[str], limit: int | None, workers: int, model: str) -> dict[str, Any]:
    run = load_run(rd)
    judge = Judge(model, db_id=next(iter({it["db_id"] for it in run["items"].values()}), 1))
    jobs = list(_turns(run, expects))[: limit or None]
    bare = model.split(":")[-1]

    def one(job):
        item, i, r, rec = job
        t = item["turns"][i]
        v = judge.pointwise(t["q"], rec.get("answer_text") or "", t.get("reference_answer"), t.get("must_include") or [],
                            _evidence(run, item, i), history_text(r["turns"][:i]), t["expect"])
        self_judged = any(m.split(":")[-1] == bare for m in rec.get("models_served") or [])
        return {"item": item["id"], "turn": i, "run": r["run"], "expect": t["expect"], "category": item.get("category"),
                "judge": v, "self_judged": self_judged}

    with ThreadPoolExecutor(max_workers=workers) as ex:
        rows = list(ex.map(one, jobs))
    ok = [x for x in rows if x["judge"]]
    scores = [x["judge"]["score"] for x in ok]
    clean = [x["judge"]["score"] for x in ok if not x["self_judged"]]
    cal = read_json(CALIBRATION, {}) or {}
    summary = {"model": model, "n": len(ok), "failed": len(rows) - len(ok), "mean_score": round(stats.mean(scores), 3) if scores else None,
               "pass_rate": stats.mean([float(s >= 4) for s in scores]) if scores else None,
               "self_judged": sum(1 for x in ok if x["self_judged"]),
               "mean_score_excluding_self_judged": round(stats.mean(clean), 3) if clean else None,
               "by_expect": {e: stats.mean([x["judge"]["score"] for x in ok if x["expect"] == e]) for e in sorted({x["expect"] for x in ok})},
               "calibrated": bool(cal.get("pass")) if cal else False, "calibration": cal.get("summary"),
               "api_calls": judge.calls, "cache_hits": judge.cached, "errors": judge.errors[:5]}
    out = {"summary": summary, "rows": rows}
    write_json(rd / "judge_pointwise.json", out)
    return out


def pairwise(rd_a: Path, rd_b: Path, expects: set[str], limit: int | None, workers: int, model: str) -> dict[str, Any]:
    a, b = load_run(rd_a), load_run(rd_b)
    judge = Judge(model)
    idx_a = {(r["item"], r["run"]): r for r in a["records"]}
    jobs = []
    for item, i, rb, _rec_b in _turns(b, expects):
        ra = idx_a.get((item["id"], rb["run"]))
        if ra is None or ra.get("item_hash") != rb.get("item_hash") or i >= len(ra["turns"]):
            continue
        jobs.append((item, i, ra, rb))
    jobs = jobs[: limit or None]

    def one(job):
        item, i, ra, rb = job
        t = item["turns"][i]
        # history from the baseline conversation; both answers are judged against the same reference
        v = judge.pairwise(t["q"], ra["turns"][i].get("answer_text") or "", rb["turns"][i].get("answer_text") or "",
                           t.get("reference_answer"), _evidence(b, item, i), history_text(rb["turns"][:i]))
        return {"item": item["id"], "turn": i, "run": rb["run"], "expect": t["expect"], "result": v}

    with ThreadPoolExecutor(max_workers=workers) as ex:
        rows = list(ex.map(one, jobs))
    done = [x for x in rows if x["result"]]
    wins = sum(1 for x in done if x["result"]["winner"] == "y")
    losses = sum(1 for x in done if x["result"]["winner"] == "x")
    ties = len(done) - wins - losses
    sign = stats.mcnemar([True] * losses + [False] * wins, [False] * losses + [True] * wins) if wins + losses else None
    longer_wins = [x for x in done if x["result"]["winner"] != "tie" and not x["result"].get("identical")]
    by_item: dict[str, list[float]] = defaultdict(list)
    for x in done:
        by_item[x["item"]].append({"y": 1.0, "x": 0.0, "tie": 0.5}[x["result"]["winner"]])
    summary = {"model": model, "baseline": a["manifest"].get("run_id"), "this": b["manifest"].get("run_id"), "pairs": len(done),
               "this_wins": wins, "baseline_wins": losses, "ties": ties,
               "position_inconsistent": sum(1 for x in done if not x["result"].get("consistent", True)),
               "win_rate_ties_half": stats.nested_bootstrap([[v] for v in by_item.values()]),
               "sign_test_p": sign["p_value"] if sign else None,
               "longer_answer_won_share": stats.mean([float((x["result"]["len_y"] > x["result"]["len_x"]) == (x["result"]["winner"] == "y"))
                                                     for x in longer_wins]) if longer_wins else None,
               "api_calls": judge.calls, "cache_hits": judge.cached, "errors": judge.errors[:5]}
    out = {"summary": summary, "rows": rows}
    write_json(rd_b / f"judge_pairwise_vs_{a['manifest'].get('run_id')}.json", out)
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m eval.v2.judge")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("pointwise", help="score text/refuse turns of a run against their reference")
    p1.add_argument("run")
    p2 = sub.add_parser("pairwise", help="blind A/B of two runs (both orders)")
    p2.add_argument("baseline")
    p2.add_argument("run")
    for p in (p1, p2):
        p.add_argument("--expect", default="text,refuse", help="expectations to judge (default text,refuse)")
        p.add_argument("--limit", type=int, default=None)
        p.add_argument("--workers", type=int, default=3)
        p.add_argument("--model", default=JUDGE_MODEL)
    a = ap.parse_args(argv)
    ex = {x.strip() for x in a.expect.split(",") if x.strip()}
    if a.cmd == "pointwise":
        s = pointwise(resolve_run(a.run), ex, a.limit, a.workers, a.model)["summary"]
    else:
        s = pairwise(resolve_run(a.baseline), resolve_run(a.run), ex, a.limit, a.workers, a.model)["summary"]
    for k, v in s.items():
        print(f"{k}: {v}")
