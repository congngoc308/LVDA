"""Paired robustness report for the noise set (README_noise.md, "Intended metrics"): every noisy variant turn against the
same turn of its clean parent, from scores of the same configuration (`python -m eval.v2.robustness`).

Pairs: (variant turn k, parent turn k), the parent found by `provenance.parent`; pairs whose `parent_hash` is not the
parent's current item hash, or whose parent was not run, are dropped and counted. Correctness of a turn = mean over its
runs of answer EX (strict EX on db 2; a turn run whose strict EX is n/a, an operation on an earlier result that reads no
table, counts with its answer EX: pre-run clarification of test-protocol.md, 25/12). Δ = noisy − clean with a 95% CI
from a bootstrap resampling parents (both variants of a parent and all turns of a memory conversation stay together);
McNemar on majority-of-runs correctness.
"""

from __future__ import annotations

import json
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from . import compare, stats
from .schema import item_hash
from .score import load_run, score_run
from .util import read_jsonl, resolve_run

N_MIN_CELL = 10


def _scores(rd: Path) -> tuple[dict, list[dict]]:
    run = load_run(rd)
    p = rd / "scores.jsonl"
    return run, (read_jsonl(p) if p.exists() else score_run(run))


def _ok(s: dict, db: int) -> bool:
    """Answer EX; strict EX on db 2, where a strict EX of n/a (no table read) falls back to answer EX."""
    if db == 2 and s.get("strict_ex") is not None:
        return bool(s["strict_ex"])
    return bool(s.get("ex"))


def _val(g: list[dict], db: int) -> float:
    return stats.mean([float(_ok(s, db)) for s in g]) or 0.0


def build(noise_dirs: list[Path], parent_dirs: list[Path]) -> dict[str, Any]:
    runs, scores = [], []
    for d in noise_dirs + [p for p in parent_dirs if p not in noise_dirs]:
        r, sc = _scores(d)
        runs.append(r)
        scores += sc
    items = {iid: it for r in runs for iid, it in r["items"].items()}
    recs = {(r["item"], r["run"]): r for run in runs for r in run["records"]}
    return analyse(items, scores, recs)


def analyse(items: dict[str, dict], scores: list[dict], recs: dict[tuple, dict]) -> dict[str, Any]:
    by: dict[tuple, list[dict]] = defaultdict(list)
    for s in scores:
        by[(s["item"], s["turn"])].append(s)
    pairs, stale, missing, hand = [], 0, 0, []
    run_items = {k[0] for k in by}
    for iid, it in items.items():
        prov = it.get("provenance") or {}
        if prov.get("kind") == "handwritten":
            hand += [s for k, v in by.items() if k[0] == iid for s in v]
            continue
        if prov.get("kind") != "variant":
            continue
        par = items.get(prov.get("parent"))
        if par is None or par["id"] not in run_items:
            missing += 1
            continue
        if prov.get("parent_hash") and prov["parent_hash"] != item_hash(par):
            stale += 1
            continue
        noise = prov.get("noise") or {}
        for k, _t in enumerate(it["turns"]):
            gn, gc = by.get((iid, k)), by.get((par["id"], k))
            if not gn or not gc:
                continue
            ops = (noise.get("turn_operators") or [noise.get("operators") or []] * len(it["turns"]))
            pairs.append({"parent": par["id"], "variant": iid, "turn": k, "db": it["db_id"], "set": noise.get("set") or prov.get("parent_file"),
                          "level": noise.get("level"), "ops": list(ops[k] if k < len(ops) else []), "expect": it["turns"][k].get("expect"),
                          "n": gn, "c": gc, "nv": _val(gn, it["db_id"]), "cv": _val(gc, it["db_id"])})
    ans = [p for p in pairs if p["expect"] == "answer"]

    def maj(g, db):
        return sum(1 for s in g if _ok(s, db)) * 2 >= len(g)

    def block(ps: list[dict]) -> dict[str, Any]:
        if not ps:
            return {"pairs": 0}
        byp: dict[str, list[dict]] = defaultdict(list)
        for p in ps:
            byp[p["parent"]].append(p)
        groups = list(byp.values())

        def d(sample):
            n = sum(len(g) for g in sample)
            return sum(p["nv"] - p["cv"] for g in sample for p in g) / n if n else 0.0
        rng = random.Random(stats.SEED)
        boots = sorted(d([groups[rng.randrange(len(groups))] for _ in groups]) for _ in range(stats.B_DEFAULT))
        mc = stats.mcnemar([maj(p["c"], p["db"]) for p in ps], [maj(p["n"], p["db"]) for p in ps])
        per_parent = stats.mean([stats.mean([p["nv"] - p["cv"] for p in g]) for g in groups])
        return {"pairs": len(ps), "parents": len(groups), "clean": stats.mean([p["cv"] for p in ps]), "noisy": stats.mean([p["nv"] for p in ps]),
                "delta": d(groups), "lo": stats.percentile(boots, 2.5), "hi": stats.percentile(boots, 97.5),
                "delta_per_parent": per_parent, "mcnemar": mc,
                "flip_rate": stats.mean([float(maj(p["c"], p["db"]) and not maj(p["n"], p["db"])) for p in ps]),
                "recovery_rate": stats.mean([float(not maj(p["c"], p["db"]) and maj(p["n"], p["db"])) for p in ps]),
                "robust_correct": stats.mean([float(maj(p["c"], p["db"]) and maj(p["n"], p["db"])) for p in ps])}

    out: dict[str, Any] = {"pairs": len(pairs), "answer_pairs": len(ans), "stale": stale, "parent_not_run": missing,
                           "answer": block(ans)}
    unav = lambda p: any(s.get("llm_unavailable") for s in p["n"] + p["c"])  # noqa: E731
    out["answer_excluding_llm_unavailable"] = block([p for p in ans if not unav(p)])
    out["by_set"] = {k: block([p for p in ans if p["set"] == k]) for k in sorted({p["set"] for p in ans})}
    out["by_level"] = {k: block([p for p in ans if p["level"] == k]) for k in ("light", "medium", "heavy")}
    out["by_n_ops"] = {str(k): block([p for p in ans if len(p["ops"]) == k]) for k in sorted({len(p["ops"]) for p in ans})}
    mem = [p for p in ans if "memory" in str(p["set"])]
    out["memory_by_turn"] = {str(k): block([p for p in mem if p["turn"] == k]) for k in sorted({p["turn"] for p in mem})}
    ops = sorted({o for p in ans for o in p["ops"]})
    out["by_operator_light"] = {o: block([p for p in ans if p["level"] == "light" and p["ops"] == [o]]) for o in ops}
    out["by_operator_marginal"] = {o: block([p for p in ans if o in p["ops"]]) for o in ops}
    # consistency on all pairs
    beh_same, tab_same, conf = [], [], Counter()
    for p in pairs:
        bc = Counter(s["behaviour"] for s in p["c"]).most_common(1)[0][0]
        bn = Counter(s["behaviour"] for s in p["n"]).most_common(1)[0][0]
        beh_same.append(float(bc == bn))
        conf[(bc, bn)] += 1
        if bc == bn == "answer":
            tc = (recs.get((p["parent"], p["c"][0]["run"])) or {}).get("turns", [])
            tn = (recs.get((p["variant"], p["n"][0]["run"])) or {}).get("turns", [])
            if p["turn"] < len(tc) and p["turn"] < len(tn):
                opts = (items[p["variant"]]["turns"][p["turn"]].get("compare") or {})
                tab_same.append(float(bool(compare.compare_tables(tc[p["turn"]].get("result"), tn[p["turn"]].get("result"),
                                                                  {**opts, "allow_extra_columns": False}).get("match"))))
    out["consistency"] = {"behaviour_same": stats.mean(beh_same), "answer_tables_same": stats.mean(tab_same), "n_tables": len(tab_same)}
    out["behaviour_shift"] = {f"{a}->{b}": n for (a, b), n in sorted(conf.items()) if a != b}
    out["clarify_parents"] = {"pairs": sum(1 for p in pairs if p["expect"] == "clarify"),
                              "answered_instead": sum(1 for p in pairs if p["expect"] == "clarify"
                                                      and Counter(s["behaviour"] for s in p["n"]).most_common(1)[0][0] == "answer")}
    out["handwritten"] = {"turn_runs": len(hand), "ex": stats.mean([float(bool(s.get("ex"))) for s in hand if s["expect"] == "answer"]),
                          "behaviour": stats.mean([float(bool(s.get("behaviour_ok"))) for s in hand]),
                          "by_category": {c: stats.mean([float(bool(s.get("correct"))) for s in hand if s.get("category") == c])
                                          for c in sorted({s.get("category") for s in hand})}}
    out["cost"] = {"latency_ms_median_delta": stats.mean([(stats.percentile([s["latency_ms"] for s in p["n"]], 50) or 0)
                                                          - (stats.percentile([s["latency_ms"] for s in p["c"]], 50) or 0) for p in ans]),
                   "llm_calls_delta": stats.mean([stats.mean([s["llm_calls"] for s in p["n"]]) - stats.mean([s["llm_calls"] for s in p["c"]])
                                                  for p in ans]),
                   "tokens_delta": stats.mean([stats.mean([s["tokens"] for s in p["n"]]) - stats.mean([s["tokens"] for s in p["c"]]) for p in ans])}
    return out


def _pp(x):
    return "n/a" if x is None else f"{x * 100:+.1f}"


def _p(x):
    return "n/a" if x is None else f"{x * 100:.1f}%"


def render(r: dict[str, Any]) -> str:
    L = ["## Robustness to noisy input (paired with the clean parents)", ""]
    L.append(f"{r['pairs']} pairs ({r['answer_pairs']} answer turns); {r['stale']} stale variants and {r['parent_not_run']} variants "
             "without a run parent dropped. Correctness = answer EX (strict EX on db 2), mean of runs; Δ CI resamples parents.")
    L.append("")
    L.append("| subset | pairs | clean | noisy | Δ [95% CI] | McNemar +/− (p) | flip | recovery | n note |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    rows = [("all answer pairs", r["answer"]), ("excluding gateway-unavailable", r["answer_excluding_llm_unavailable"])]
    rows += [(f"set {k}", v) for k, v in r["by_set"].items()] + [(f"level {k}", v) for k, v in r["by_level"].items()]
    rows += [(f"{k} operator(s)", v) for k, v in r["by_n_ops"].items()]
    rows += [(f"memory turn {k}", v) for k, v in r.get("memory_by_turn", {}).items()]
    rows += [(f"light, only {k}", v) for k, v in r["by_operator_light"].items()]
    rows += [(f"any with {k}", v) for k, v in r["by_operator_marginal"].items()]
    for lab, b in rows:
        if not b.get("pairs"):
            continue
        m = b["mcnemar"]
        note = "n < 10: diagnostic" if b["pairs"] < N_MIN_CELL else ""
        L.append(f"| {lab} | {b['pairs']} | {_p(b['clean'])} | {_p(b['noisy'])} | {_pp(b['delta'])} [{_pp(b['lo'])}, {_pp(b['hi'])}] | "
                 f"+{m['improved']} / −{m['regressed']} ({m['p_value']:.3g}) | {_p(b['flip_rate'])} | {_p(b['recovery_rate'])} | {note} |")
    c = r["consistency"]
    L.append(f"\nBehaviour consistency {_p(c['behaviour_same'])}; answer tables equal noisy vs clean {_p(c['answer_tables_same'])} "
             f"(n={c['n_tables']}). Behaviour shifts: {r['behaviour_shift'] or 'none'}. Clarify parents answered instead of asked back: "
             f"{r['clarify_parents']['answered_instead']} of {r['clarify_parents']['pairs']}.")
    h = r["handwritten"]
    L.append(f"Hand-written noisy questions: answer EX {_p(h['ex'])}, behaviour {_p(h['behaviour'])} over {h['turn_runs']} turn runs.")
    co = r["cost"]
    L.append(f"Cost, noisy − clean per answer turn: latency median {((co['latency_ms_median_delta'] or 0) / 1000):+.2f} s, LLM calls "
             f"{co['llm_calls_delta'] or 0:+.2f}, tokens {co['tokens_delta'] or 0:+.0f}.")
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m eval.v2.robustness")
    ap.add_argument("--noise", action="append", required=True, help="run(s) holding the noise variants")
    ap.add_argument("--parents", action="append", default=[], help="run(s) holding the clean parents (same configuration)")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    r = build([resolve_run(x) for x in a.noise], [resolve_run(x) for x in a.parents])
    md = render(r)
    if a.out:
        Path(a.out).write_text(md, encoding="utf-8")
        Path(a.out).with_suffix(".json").write_text(json.dumps(r, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(md)
