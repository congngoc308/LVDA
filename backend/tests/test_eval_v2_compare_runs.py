"""Paired comparison of a run against a pooled baseline."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness.compare_runs import compare, render  # noqa: E402


def s(item, turn, run, ex, unavail=False, cat="tra_so", ds="olist_dev", expect="answer"):
    return {"item": item, "turn": turn, "run": run, "item_hash": "h" + item, "expect": expect, "ex": ex, "llm_unavailable": unavail,
            "category": cat, "tags": ["typo"], "dataset": ds, "q": f"q {item}", "behaviour": "answer" if ex else "refuse",
            "latency_ms": 1000, "nodes": {"M10": 500.0}, "llm_calls": 1, "jev_calls": 2, "tokens": 100, "ex_detail": {"reason": "values"}}


def test_pairs_flips_and_gateway_filter():
    base = [s(f"i{n}", 0, r, True) for n in range(10) for r in range(3)] + [s("x", 0, r, r < 2, ds="retail_dev") for r in range(3)]
    run = [s(f"i{n}", 0, 0, n >= 4, unavail=n < 2) for n in range(10)] + [s("x", 0, 0, False, ds="retail_dev")]
    run.append(s("only", 0, 0, True))
    c = compare(base, run)
    assert c["pairs_answer"] == 11 and c["run_only"] == 1
    assert c["all"]["mcnemar"]["regressed"] == 5 and c["all"]["mcnemar"]["improved"] == 0
    assert c["excluding_llm_unavailable"]["pairs"] == 9
    assert len(c["flips"]["right_to_wrong"]) == 5 and c["all"]["delta"] < 0 < c["all"]["base_ex"]
    assert c["by_dataset_ci"]["retail_dev"]["pairs"] == 1
    assert "right" in render("abl", ["base"], c).lower()


def test_item_version_and_expectation_must_match():
    base = [s("a", 0, 0, True)]
    run = [{**s("a", 0, 0, True), "item_hash": "other"}]
    assert compare(base, run)["pairs_all"] == 0
    run = [s("a", 0, 0, True, expect="clarify")]
    assert compare(base, run)["pairs_all"] == 0
