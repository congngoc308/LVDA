"""Paired robustness report of the noise set: pairing, stale parents, Δ with a parent bootstrap, per level and operator."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness.robustness import analyse, render  # noqa: E402
from eval.v2.harness.schema import item_hash  # noqa: E402


def item(iid, kind=None, parent=None, parent_hash=None, level="light", ops=("strip_diacritics",), db=1):
    it = {"id": iid, "db_id": db, "turns": [{"q": iid, "expect": "answer"}], "provenance": {}}
    if kind:
        it["provenance"] = {"kind": kind, "parent": parent, "parent_hash": parent_hash,
                            "noise": {"set": "olist", "level": level, "operators": list(ops), "turn_operators": [list(ops)]}}
    return it


def sc(iid, run, ok, beh="answer", unav=False):
    return {"item": iid, "turn": 0, "run": run, "ex": ok, "strict_ex": ok, "behaviour": beh, "expect": "answer", "latency_ms": 1000,
            "llm_calls": 1, "tokens": 10, "llm_unavailable": unav, "behaviour_ok": beh == "answer", "correct": ok, "category": "tra_so"}


def test_pairs_delta_and_strata():
    items, scores = {}, []
    for n in range(12):
        par = item(f"p{n}")
        items[par["id"]] = par
        items[f"v{n}"] = item(f"v{n}", "variant", par["id"], item_hash(par), level="light" if n < 6 else "heavy",
                              ops=("keyboard_typo",) if n % 2 else ("strip_diacritics",))
        scores += [sc(f"p{n}", r, True) for r in range(3)]
        scores += [sc(f"v{n}", r, n < 6, beh="answer" if n < 9 else "clarify") for r in range(3)]
    items["stale"] = item("stale", "variant", "p0", "old-hash")
    items["orphan"] = item("orphan", "variant", "nope", None)
    items["h1"] = {**item("h1"), "provenance": {"kind": "handwritten"}}
    scores += [sc("stale", 0, True), sc("orphan", 0, True), sc("h1", 0, True)]
    r = analyse(items, scores, {})
    assert r["answer_pairs"] == 12 and r["stale"] == 1 and r["parent_not_run"] == 1
    a = r["answer"]
    assert abs(a["delta"] - (-0.5)) < 1e-9 and a["hi"] < 0 and a["mcnemar"]["regressed"] == 6 and a["flip_rate"] == 0.5
    assert r["by_level"]["light"]["delta"] == 0 and r["by_level"]["heavy"]["delta"] == -1
    assert set(r["by_operator_light"]) == {"keyboard_typo", "strip_diacritics"}
    assert r["behaviour_shift"] == {"answer->clarify": 3} and r["handwritten"]["turn_runs"] == 1
    assert "Robustness" in render(r)
