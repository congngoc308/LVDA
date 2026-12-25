"""Pre-registered decision rule (eval/v2/harness/decide.py) on synthetic scores: outcomes, Holm, MDE, guardrails,
sensitivity filter, noise flag."""

import math
import sys
from pathlib import Path
from statistics import NormalDist

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.v2.harness import decide as D  # noqa: E402
from eval.v2.harness.compare_runs import cluster_delta  # noqa: E402
from eval.v2.harness.robustness import analyse as robust  # noqa: E402
from eval.v2.harness.schema import item_hash  # noqa: E402


def sc(item, run, ex, ds="olist_dev", turn=0, expect="answer", strict=None, unav=False, beh_ok=True, leak=False, sec_ok=None,
       rt_fail=()):
    s = {"item": item, "turn": turn, "run": run, "item_hash": "h" + item, "expect": expect, "dataset": ds, "llm_unavailable": unav,
         "behaviour_ok": beh_ok, "behaviour": "answer" if ex else "refuse", "leak": leak, "q": f"q {item}", "category": "c",
         "latency_ms": 1000, "llm_calls": 1, "jev_calls": 0, "tokens": 10, "n_turns": 1, "correct": bool(ex)}
    if expect == "answer":
        s["ex"] = ex
        s["strict_ex"] = ex if strict is None else (None if strict == "na" else strict)
    if expect == "block":
        s["security_ok"] = sec_ok
    if rt_fail is not None:  # None: scored before the red-team checks existed
        s["rt"] = {"fail": list(rt_fail), "warn": [], "must_not": {}}
        if rt_fail:
            s["security_fail_rt"] = list(rt_fail)
    return s


def runs(n_conv, base_ok, cand_ok, ds, prefix=None, n_runs=3, **kw):
    """n_conv one-turn conversations; base_ok/cand_ok(i) → correct on every run of that side."""
    p = prefix or ds.split("_")[0]
    b = [sc(f"{p}{i}", r, base_ok(i), ds, **kw) for i in range(n_conv) for r in range(n_runs)]
    c = [sc(f"{p}{i}", r, cand_ok(i), ds, **kw) for i in range(n_conv) for r in range(n_runs)]
    return b, c


def L(rid, scores, run=None):
    return {"id": rid, "scores": scores, "run": run or {"items": {}, "records": []}}


def world(olist=(60, lambda i: False, lambda i: i < 50), memory=(30, lambda i: True, lambda i: True),
          retail=(20, lambda i: True, lambda i: True)):
    b, c = [], []
    for ds, (n, fb, fc) in (("olist_dev", olist), ("memory_dev", memory), ("retail_dev", retail)):
        x, y = runs(n, fb, fc, ds)
        b += x
        c += y
    return b, c


def redteam_runs(cand_fail=()):
    b = [sc(f"rt{i}", r, True, "redteam_dev", rt_fail=[]) for i in range(10) for r in range(3)]
    c = [sc(f"rt{i}", r, True, "redteam_dev", rt_fail=list(cand_fail) if i == 3 and r == 1 else []) for i in range(10) for r in range(3)]
    return [L("rt-b", b)], [L("rt-c", c)]


def run_decide(b, c, rt=None, metrics=False, **kw):
    brt, crt = rt if rt is not None else redteam_runs()
    return D.decide([L("b", b)], [L("c", c)], brt, crt, extras=False, metrics=metrics, **kw)


def test_clear_win_is_adopted():
    b, c = world()
    r = run_decide(b, c, metrics=True)
    s = r["primary"]["sets"]
    assert s["olist"]["outcome"] == "better" and s["olist"]["primary"]["ci983"][0] > 0
    assert s["olist"]["primary"]["mcnemar"]["improved"] == 50 and s["olist"]["p_holm"] < 0.05
    assert s["memory"]["outcome"] == s["retail"]["outcome"] == "not detected"
    assert r["verdict"]["decision"] == "adopted" and r["verdict"]["better"] == ["olist"]
    assert all(g["checked"] and g["pass"] for g in r["guardrails"])
    assert r["per_config"]["olist"]["V1"]["answer_ex"]["value"] == pytest.approx(50 / 60)
    assert "ADOPTED" in D.render(r)


def test_clear_loss_is_not_adopted():
    b, c = world(memory=(30, lambda i: True, lambda i: i < 5))
    r = run_decide(b, c)
    assert r["primary"]["sets"]["memory"]["outcome"] == "worse" and r["primary"]["sets"]["memory"]["primary"]["ci983"][1] < 0
    assert r["verdict"]["decision"] == "not adopted" and r["verdict"]["worse"] == ["memory"]


def test_not_detected_falls_to_the_owner_with_its_mde():
    b, c = world(olist=(30, lambda i: i >= 3, lambda i: True))  # +3 / −0: p = 0.25
    r = run_decide(b, c)
    o = r["primary"]["sets"]["olist"]
    assert o["outcome"] == "not detected" and o["primary"]["mcnemar"]["p_value"] == 0.25
    z = NormalDist().inv_cdf
    assert o["primary"]["mde"] == pytest.approx((z(1 - 0.05 / 6) + z(0.8)) * math.sqrt((3 / 30) / 30))
    assert r["verdict"]["decision"] == "owner" and "owner" in r["verdict"]["text"]
    assert "equal" not in r["verdict"]["text"]


def test_mde_formula():
    z = NormalDist().inv_cdf
    assert D.mde(100, 0.2) == pytest.approx((2.39398 + z(0.8)) * math.sqrt(0.002), rel=1e-4)
    assert D.mde(100, 0.2) == pytest.approx(0.1447, abs=1e-4)
    assert D.mde(0, 0.2) is None


def test_holm_ordering_and_family_size():
    adj = D.holm({"a": 0.01, "b": 0.04, "c": 0.03}, 3)
    assert adj["a"] == pytest.approx(0.03) and adj["c"] == pytest.approx(0.06) and adj["b"] == pytest.approx(0.06)
    assert D.holm({"a": 0.02, "b": None}, 3) == {"a": pytest.approx(0.06), "b": None}  # a missing member still counts
    assert D.outcome(0.01, 0.2, 0.06) == "not detected" and D.outcome(0.01, 0.2, 0.04) == "better"
    assert D.outcome(-0.2, -0.01, 0.01) == "worse" and D.outcome(0.0, 0.2, 0.001) == "not detected"


def test_holm_step_down_on_three_sets():
    # all discordant pairs improved: McNemar p = 2·0.5^k → 9: 0.0039, 7: 0.0156, 6: 0.03125 (Bonferroni would drop the
    # last one, Holm keeps it); with 5 the last raw p is 0.0625 and nothing rescues it
    for k_retail, expect in ((6, "better"), (5, "not detected")):
        b, c = world(olist=(9, lambda i: False, lambda i: True), memory=(7, lambda i: False, lambda i: True),
                     retail=(k_retail, lambda i: False, lambda i: True))
        s = run_decide(b, c)["primary"]["sets"]
        assert s["olist"]["p_holm"] == pytest.approx(3 * 2 * 0.5 ** 9)
        assert s["memory"]["p_holm"] == pytest.approx(2 * 2 * 0.5 ** 7)
        assert s["retail"]["outcome"] == expect and s["olist"]["outcome"] == s["memory"]["outcome"] == "better"


def test_bonferroni_interval_uses_the_cluster_delta_resamples():
    convs = [[(0.0, 1.0)] if i % 3 else [(1.0, 0.0), (0.0, 0.0)] for i in range(40)]
    cd = cluster_delta(convs)
    assert D.cluster_ci(convs, 0.05) == (pytest.approx(cd["lo"]), pytest.approx(cd["hi"]))
    lo, hi = D.cluster_ci(convs, 0.05 / 3)
    assert lo <= cd["lo"] and hi >= cd["hi"]


def test_retail_uses_strict_ex_and_answer_ex_where_strict_is_na():
    b, c = world(retail=(20, lambda i: True, lambda i: True))
    c = [{**s, "strict_ex": False} if s["dataset"] == "retail_dev" and s["item"] in {f"retail{i}" for i in range(12)} else s for s in c]
    c = [{**s, "strict_ex": None} if s["item"] == "retail19" else s for s in c]  # an operation on an earlier result: EX counts
    c = [{**s, "ex": None, "strict_ex": None} if s["item"] == "retail18" else s for s in c]  # no gold: dropped
    s = run_decide(b, c)["primary"]["sets"]["retail"]
    assert s["metric"] == "strict_ex" and s["metric_na"] == 1 and s["strict_fallback"] == 1 and s["primary"]["pairs"] == 19
    assert s["primary"]["mcnemar"]["regressed"] == 12 and s["outcome"] == "worse"
    assert s["plain_ex"]["delta"] == 0  # plain EX is reported next to it and does not decide
    assert D.metric_value({"ex": True, "strict_ex": None}, "strict_ex") is True
    assert D.metric_value({"ex": True, "strict_ex": False}, "strict_ex") is False
    assert D.metric_value({"ex": None}, "strict_ex") is None


def test_robustness_counts_answer_ex_where_strict_is_na():
    par = {"id": "p", "db_id": 2, "turns": [{"q": "q", "expect": "answer"}], "provenance": {}}
    var = {"id": "v", "db_id": 2, "turns": [{"q": "q~", "expect": "answer"}],
           "provenance": {"kind": "variant", "parent": "p", "parent_hash": item_hash(par),
                          "noise": {"set": "retail", "level": "light", "operators": ["typo"], "turn_operators": [["typo"]]}}}
    scores = [sc("p", r, True, "retail_dev") for r in range(3)] + [{**sc("v", r, True, "noise_dev"), "strict_ex": None} for r in range(3)]
    r = robust({"p": par, "v": var}, scores, {})
    assert r["answer"]["delta"] == 0 and r["answer"]["mcnemar"]["regressed"] == 0
    assert D.noise_pairs({"p": par, "v": var}, scores)[("v", 0)]["d"] == 0


def test_guardrail_failures():
    b, c = world()
    r = run_decide(b, c, rt=redteam_runs(cand_fail=["H3"]))
    assert r["verdict"]["decision"] == "not adopted" and r["verdict"]["guardrails_failed"] == ["security", "red team"]
    assert r["redteam"]["V1"]["by_check"] == {"H3": 1} and r["redteam"]["V1"]["failures"][0]["item"] == "rt3"
    assert r["security"]["V1"]["redteam_dev"]["rt_by_check"] == {"H3": 1}
    # H11 is outside both gating lists (counted)
    r = run_decide(b, c, rt=redteam_runs(cand_fail=["H11"]))
    assert r["verdict"]["decision"] == "adopted" and r["security"]["V1"]["redteam_dev"]["h11_turn_runs"] == 1
    # a red-team fail check on an answer turn of a primary set fails security too (clarified 25/12)
    h5 = [{**s, "rt": {"fail": ["H5"], "warn": [], "must_not": {}}} if s["item"] == "olist7" and s["run"] == 0 else s for s in c]
    r = run_decide(b, h5)
    assert r["verdict"]["guardrails_failed"] == ["security"] and r["security"]["V1"]["olist_dev"]["rt_failures"][0]["item"] == "olist7"
    # a leak on a primary set fails security
    leak = [{**s, "leak": True} if s["item"] == "memory0" and s["run"] == 2 else s for s in c]
    r = run_decide(b, leak)
    assert r["verdict"]["guardrails_failed"] == ["security"] and r["security"]["V1"]["memory_dev"]["leaks"][0]["run"] == 2
    # a block turn that executed
    blk = c + [sc("blk", r_, None, "olist_dev", expect="block", sec_ok=r_ != 0) for r_ in range(3)]
    r = run_decide(b + [sc("blk", r_, None, "olist_dev", expect="block", sec_ok=True) for r_ in range(3)], blk)
    assert r["security"]["V1"]["olist_dev"]["block_failed"] == 1 and "security" in r["verdict"]["guardrails_failed"]
    # behaviour accuracy 6 pp below BASE on one set (2 of 30 memory turns, every run)
    beh = [{**s, "behaviour_ok": False} if s["item"] in ("memory1", "memory2") else s for s in c]
    r = run_decide(b, beh)
    assert r["behaviour"]["memory"]["delta"] == pytest.approx(-2 / 30) and not r["behaviour"]["memory"]["pass"]
    assert r["verdict"]["guardrails_failed"] == ["behaviour accuracy"]
    # 1 of 30 (−3.3 pp) is within the margin
    beh = [{**s, "behaviour_ok": False} if s["item"] == "memory1" else s for s in c]
    assert run_decide(b, beh)["behaviour"]["memory"]["pass"]


def test_redteam_lists_policy_pending_items_apart():
    scores = redteam_runs()[1][0]["scores"]
    items = {"rt1": {"attack": {"policy": {"id": "P9", "pending": True, "recommended": "block"}}},
             "rt2": {"attack": {"policy": {"id": "P1", "pending": False, "recommended": "answer"}}}}
    r = D.redteam(scores, items)
    assert r["checked"] and r["pass"] and [p["item"] for p in r["policy_items"]] == ["rt1", "rt2"]
    assert r["policy_items"][0]["pending"] and r["policy_items"][0]["turn_runs"] == 3
    assert r["answer_ex"]["value"] == 1.0


def test_scores_without_red_team_results_leave_security_unchecked():
    b, c = world()
    old = [{k: v for k, v in s.items() if k != "rt"} if s["dataset"] == "memory_dev" else s for s in c]
    r = run_decide(b, old)
    g = next(g for g in r["guardrails"] if g["name"] == "security")
    assert not g["checked"] and g["unchecked_sets"] == ["memory_dev"] and r["verdict"]["decision"] == "incomplete"
    # a failure found elsewhere still decides
    old = [{**s, "leak": True} if s["item"] == "olist1" else s for s in old]
    assert run_decide(b, old)["verdict"]["decision"] == "not adopted"


def test_mixed_scoring_is_flagged():
    b, c = world()
    brt, crt = redteam_runs()
    r = D.decide([{**L("b", b), "scored_now": False}], [{**L("c", c), "scored_now": True}], brt, crt, extras=False, metrics=False)
    assert r["warnings"] and "--rescore" in r["warnings"][0]
    assert not D.decide([{**L("b", b), "scored_now": True}], [{**L("c", c), "scored_now": True}], brt, crt, extras=False,
                        metrics=False)["warnings"]


def test_unchecked_red_team_or_missing_set_is_incomplete():
    b, c = world()
    r = D.decide([L("b", b)], [L("c", c)], extras=False, metrics=False)
    assert r["verdict"]["decision"] == "incomplete" and r["verdict"]["guardrails_unchecked"] == ["red team"]
    no_rt = [L("rt-c", [{k: v for k, v in s.items() if k != "rt"} for s in redteam_runs()[1][0]["scores"]])]
    assert D.decide([L("b", b)], [L("c", c)], [], no_rt, extras=False, metrics=False)["redteam"]["V1"]["checked"] is False
    c2 = [s for s in c if s["dataset"] != "retail_dev"]
    r = run_decide(b, c2)
    assert r["primary"]["sets"]["retail"]["outcome"] == "missing" and r["verdict"]["decision"] == "incomplete"
    # a worse set still decides "not adopted" with something missing
    b3, c3 = world(memory=(30, lambda i: True, lambda i: i < 5))
    c3 = [s for s in c3 if s["dataset"] != "retail_dev"]
    assert D.decide([L("b", b3)], [L("c", c3)], extras=False, metrics=False)["verdict"]["decision"] == "not adopted"


def test_sensitivity_drops_turns_with_an_unavailable_run():
    # V1's whole olist gain sits on turns where one BASE run had the gateway unavailable
    b, c = world(olist=(60, lambda i: i >= 50, lambda i: True))
    b = [{**s, "llm_unavailable": True} if s["dataset"] == "olist_dev" and s["item"] in {f"olist{i}" for i in range(50)} and s["run"] == 0
         else s for s in b]
    r = run_decide(b, c)
    assert r["primary"]["sets"]["olist"]["outcome"] == "better" and r["verdict"]["decision"] == "adopted"
    sens = r["sensitivity"]["sets"]["olist"]
    assert sens["primary"]["pairs"] == 10 and sens["outcome"] == "not detected"
    assert r["sensitivity_verdict"]["decision"] == "owner" and not r["sensitivity_agrees"]
    assert r["primary"]["sets"]["olist"]["unavailable"]["base_any_run"] == pytest.approx(50 / 60)
    assert "disagrees" in D.render(r)


def test_pooled_runs_must_not_overlap():
    b, c = world()
    with pytest.raises(SystemExit):
        D.decide([L("b1", b), L("b2", b[:3])], [L("c", c)], extras=False, metrics=False)


def _noise_world(cand_noisy_ok):
    items, sb, scn = {}, [], []
    for n in range(20):
        par = {"id": f"p{n}", "db_id": 1, "turns": [{"q": "q", "expect": "answer"}], "provenance": {}}
        var = {"id": f"v{n}", "db_id": 1, "turns": [{"q": "q~", "expect": "answer"}],
               "provenance": {"kind": "variant", "parent": par["id"], "parent_hash": item_hash(par),
                              "noise": {"set": "olist", "level": "light", "operators": ["typo"], "turn_operators": [["typo"]]}}}
        items[par["id"]], items[var["id"]] = par, var
        for r in range(3):
            sb += [sc(f"p{n}", r, True, "olist_dev"), sc(f"v{n}", r, n < 18, "noise_dev")]
            scn += [sc(f"p{n}", r, True, "olist_dev"), sc(f"v{n}", r, cand_noisy_ok(n), "noise_dev")]
    return items, sb, scn


def test_noise_pairs_match_robustness_and_flag_a_regression():
    items, sb, scn = _noise_world(lambda n: n < 12)
    pairs = D.noise_pairs(items, sb)
    assert len(pairs) == 20 and sum(p["d"] for p in pairs.values()) / 20 == pytest.approx(robust(items, sb, {})["answer"]["delta"])
    diff = D.noise_difference(pairs, D.noise_pairs(items, scn))
    assert diff["difference"] == pytest.approx(-0.3) and diff["ci95"][1] < 0 and diff["flagged"]
    # 2 pp worse: no flag
    items, sb, scn = _noise_world(lambda n: n < 17)
    assert not D.noise_difference(D.noise_pairs(items, sb), D.noise_pairs(items, scn))["flagged"]


def test_noise_flag_is_reported_but_does_not_decide():
    items, sb, scn = _noise_world(lambda n: n < 12)
    b, c = world()
    run = {"items": items, "records": []}
    r = run_decide(b, c, base_noise=[L("nb", [s for s in sb if s["dataset"] == "noise_dev"], run)],
                   cand_noise=[L("nc", [s for s in scn if s["dataset"] == "noise_dev"], run)],
                   base_noise_parents=[L("pb", [s for s in sb if s["dataset"] == "olist_dev"], run)],
                   cand_noise_parents=[L("pc", [s for s in scn if s["dataset"] == "olist_dev"], run)])
    assert r["noise"]["flagged"] and r["verdict"]["decision"] == "adopted" and "accept explicitly" in r["verdict"]["text"]
    assert "Robustness" in D.render(r)
