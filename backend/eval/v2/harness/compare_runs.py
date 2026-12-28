"""Paired comparison of a run against one or more baseline runs (`python -m eval.v2.compare`).

Pairs are (item, turn) present in both, with the same item version (item hash) and expectation. The baseline may be split
over several runs (olist+memory in one, retail in another): their scores are pooled. Per pair:

- answer EX of the run (one run index, or the mean over its runs) against the baseline's mean over its runs (paired
  bootstrap over conversations: turns of one conversation move together) and against the baseline's majority of runs
  (McNemar exact test on per-turn right/wrong; ties count as right);
- the same restricted to pairs where no run of either side had a gateway-unavailable LLM step;
- per set, category and tag deltas; turns that flipped right→wrong and wrong→right;
- per-node latency (median over the turns where the node ran) and calls per turn. End-to-end latency is shown but is not
  comparable when the runs were made under different load.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import stats
from .util import read_jsonl, resolve_run


def load_scores(rd: Path) -> list[dict]:
    p = rd / "scores.jsonl"
    if p.exists():
        return read_jsonl(p)
    from .score import load_run, score_run

    return score_run(load_run(rd))


def _group(scores: list[dict]) -> dict[tuple, list[dict]]:
    g: dict[tuple, list[dict]] = defaultdict(list)
    for s in scores:
        g[(s["item"], s["turn"], s.get("item_hash"))].append(s)
    return g


def _maj(g: list[dict], f) -> bool:
    return sum(1 for s in g if f(s)) * 2 >= len(g)


def compare(base: list[dict], run: list[dict], base_index: int | None = None) -> dict[str, Any]:
    gb, gr = _group(base), _group(run)
    keys = sorted(k for k in set(gb) & set(gr) if gb[k][0]["expect"] == gr[k][0]["expect"])
    ans = [k for k in keys if gb[k][0]["expect"] == "answer" and all(s.get("ex") is not None for s in gb[k] + gr[k])]

    def bval(k):
        g = gb[k] if base_index is None else [s for s in gb[k] if s["run"] == base_index] or gb[k]
        return stats.mean([float(s["ex"]) for s in g]), _maj(g, lambda s: s["ex"])

    def rval(k):
        return stats.mean([float(s["ex"]) for s in gr[k]]), _maj(gr[k], lambda s: s["ex"])

    def block(ks: list[tuple]) -> dict[str, Any]:
        if not ks:
            return {"pairs": 0}
        by_item: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for k in ks:
            by_item[k[0]].append((bval(k)[0], rval(k)[0]))
        items = list(by_item.values())
        pb = cluster_delta(items)  # turn-weighted Δ, conversations resampled
        mc = stats.mcnemar([bval(k)[1] for k in ks], [rval(k)[1] for k in ks])
        return {"pairs": len(ks), "conversations": len(items), "base_ex": stats.mean([bval(k)[0] for k in ks]),
                "run_ex": stats.mean([rval(k)[0] for k in ks]), "delta": pb["delta"], "lo": pb["lo"], "hi": pb["hi"],
                "p_bootstrap": pb["p_value"], "mcnemar": mc}

    unavail = lambda k: any(s.get("llm_unavailable") for s in gb[k] + gr[k])  # noqa: E731
    out: dict[str, Any] = {
        "pairs_all": len(keys), "pairs_answer": len(ans), "base_only": len(set(gb) - set(gr)), "run_only": len(set(gr) - set(gb)),
        "base_reference": "mean of baseline runs (bootstrap) and majority of baseline runs (McNemar)" if base_index is None
        else f"baseline run index {base_index}",
        "all": block(ans), "excluding_llm_unavailable": block([k for k in ans if not unavail(k)]),
        "llm_unavailable_rate": {"base": stats.mean([float(bool(s.get("llm_unavailable"))) for k in ans for s in gb[k]]),
                                 "run": stats.mean([float(bool(s.get("llm_unavailable"))) for k in ans for s in gr[k]]),
                                 "base_any_run": stats.mean([float(any(s.get("llm_unavailable") for s in gb[k])) for k in ans])},
    }
    for dim in ("dataset", "category", "tags"):
        groups: dict[str, list[tuple]] = defaultdict(list)
        for k in ans:
            v = gb[k][0].get(dim)
            for x in (v if isinstance(v, list) else [v]):
                groups[str(x)].append(k)
        out[f"by_{dim}"] = {g: {"pairs": len(ks), "base_ex": stats.mean([bval(k)[0] for k in ks]),
                                "run_ex": stats.mean([rval(k)[0] for k in ks]),
                                "delta": (stats.mean([rval(k)[0] for k in ks]) or 0) - (stats.mean([bval(k)[0] for k in ks]) or 0)}
                            for g, ks in sorted(groups.items())}
        if dim == "dataset":
            out["by_dataset_ci"] = {g: block(ks) for g, ks in sorted(groups.items())}
    flips = {"right_to_wrong": [], "wrong_to_right": []}
    for k in ans:
        b, r = bval(k)[1], rval(k)[1]
        if b != r:
            s = gr[k][0]
            flips["right_to_wrong" if b else "wrong_to_right"].append(
                {"item": k[0], "turn": k[1], "dataset": s.get("dataset"), "category": s.get("category"), "q": s.get("q"),
                 "run_behaviour": [x["behaviour"] for x in gr[k]], "base_behaviour": [x["behaviour"] for x in gb[k]],
                 "run_reason": (s.get("ex_detail") or {}).get("reason"), "run_llm_unavailable": any(x.get("llm_unavailable") for x in gr[k])})
    out["flips"] = {k: v for k, v in flips.items()}
    out["latency"] = latency(gb, gr, ans)
    out["calls"] = {f: {"base": stats.mean([s.get(f) or 0 for k in ans for s in gb[k]]),
                        "run": stats.mean([s.get(f) or 0 for k in ans for s in gr[k]])} for f in ("llm_calls", "jev_calls", "tokens")}
    return out


def cluster_delta(convs: list[list[tuple[float, float]]], B: int = stats.B_DEFAULT, seed: int = stats.SEED) -> dict[str, Any]:
    """Δ = run EX − baseline EX over all paired turns (turn-weighted), with a 95% CI and two-sided p from a bootstrap that
    resamples conversations (turns of one conversation stay together)."""
    import random

    sums = [(sum(b for b, _ in c), sum(r for _, r in c), len(c)) for c in convs if c]
    if not sums:
        return {"delta": None, "lo": None, "hi": None, "p_value": None}
    def d(sample):
        n = sum(x[2] for x in sample)
        return (sum(x[1] for x in sample) - sum(x[0] for x in sample)) / n if n else 0.0
    point = d(sums)
    rng = random.Random(seed)
    boots = sorted(d([sums[rng.randrange(len(sums))] for _ in sums]) for _ in range(B))
    le = sum(1 for x in boots if x <= 0) / B
    ge = sum(1 for x in boots if x >= 0) / B
    return {"delta": point, "lo": stats.percentile(boots, 2.5), "hi": stats.percentile(boots, 97.5),
            "p_value": min(1.0, 2 * min(le, ge)) if any(x != 0 for x in boots) else 1.0}


def latency(gb: dict, gr: dict, keys: list[tuple]) -> dict[str, Any]:
    nodes_b: dict[str, list[float]] = defaultdict(list)
    nodes_r: dict[str, list[float]] = defaultdict(list)
    for k in keys:
        for s in gb[k]:
            for n, v in (s.get("nodes") or {}).items():
                nodes_b[n].append(v)
        for s in gr[k]:
            for n, v in (s.get("nodes") or {}).items():
                nodes_r[n].append(v)
    per = {}
    for n in sorted(set(nodes_b) | set(nodes_r), key=lambda x: -(sum(nodes_b.get(x, [])) / max(len(keys), 1))):
        b, r = nodes_b.get(n, []), nodes_r.get(n, [])
        nb, nr = sum(len(gb[k]) for k in keys), sum(len(gr[k]) for k in keys)
        per[n] = {"base_share": len(b) / max(nb, 1), "run_share": len(r) / max(nr, 1),
                  "base_p50_ms": stats.percentile(b, 50), "run_p50_ms": stats.percentile(r, 50)}
    e2e = {"base_p50_ms": stats.percentile([s["latency_ms"] for k in keys for s in gb[k]], 50),
           "run_p50_ms": stats.percentile([s["latency_ms"] for k in keys for s in gr[k]], 50)}
    return {"nodes": per, "end_to_end": e2e}


def _pp(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:+.1f}"


def _p(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _pv(x: float | None) -> str:
    return "n/a" if x is None else (f"{x:.3f}" if x >= 0.001 else "<0.001")


def render(name: str, base_names: list[str], c: dict[str, Any], top: int = 8) -> str:
    L = [f"## {name} vs {', '.join(base_names)}", ""]
    L.append(f"{c['pairs_answer']} paired answer turns ({c['pairs_all']} paired turns, {c['base_only']} only in the baseline, "
             f"{c['run_only']} only in this run). Baseline reference: {c['base_reference']}.")
    L.append("")
    L.append("| subset | pairs | baseline EX | run EX | Δ EX [95% CI] | p (bootstrap) | McNemar +/− | p (McNemar) |")
    L.append("|---|---|---|---|---|---|---|---|")
    rows = [("all", c["all"]), ("excluding gateway-unavailable", c["excluding_llm_unavailable"])]
    rows += [(f"set {k}", v) for k, v in c["by_dataset_ci"].items()]
    for lab, b in rows:
        if not b.get("pairs"):
            continue
        m = b["mcnemar"]
        L.append(f"| {lab} | {b['pairs']} | {_p(b['base_ex'])} | {_p(b['run_ex'])} | {_pp(b['delta'])} [{_pp(b['lo'])}, {_pp(b['hi'])}] | "
                 f"{_pv(b['p_bootstrap'])} | +{m['improved']} / −{m['regressed']} | {_pv(m['p_value'])} |")
    u = c["llm_unavailable_rate"]
    L.append(f"\nGateway-unavailable answer turn runs: baseline {_p(u['base'])} ({_p(u['base_any_run'])} of turns in at least one of "
             f"its runs), run {_p(u['run'])}. Δ is turn-weighted; its CI resamples conversations.")
    cats = sorted(c["by_category"].items(), key=lambda x: x[1]["delta"])
    L.append("\nLargest category changes (Δ answer EX, pairs): " + ", ".join(
        f"{k} {_pp(v['delta'])} ({v['pairs']})" for k, v in (cats[:5] + cats[-3:]) if v["pairs"] >= 3))
    tags = sorted(c["by_tags"].items(), key=lambda x: x[1]["delta"])
    if tags:
        L.append("Tags: " + ", ".join(f"{k} {_pp(v['delta'])} ({v['pairs']})" for k, v in tags if v["pairs"] >= 3 and k != "None"))
    for lab, key in (("Right → wrong", "right_to_wrong"), ("Wrong → right", "wrong_to_right")):
        fl = c["flips"][key]
        L.append(f"\n{lab}: {len(fl)} turns" + (f" ({sum(1 for f in fl if f['run_llm_unavailable'])} with an unavailable LLM step in "
                                                 "the run)" if key == "right_to_wrong" else ""))
        for f in fl[:top]:
            L.append(f"- {f['item']}#{f['turn']} [{f['category']}] {f['q'][:90]} → {', '.join(f['run_behaviour'])}"
                     f"{' (' + str(f['run_reason']) + ')' if f['run_reason'] else ''}")
    lat = c["latency"]
    L.append("\nPer-node latency, median over turns where the node ran (baseline → run); share of turns running it:")
    L.append("")
    L.append("| node | baseline p50 | run p50 | baseline share | run share |")
    L.append("|---|---|---|---|---|")
    for n, v in list(lat["nodes"].items())[:14]:
        L.append(f"| {n} | {(v['base_p50_ms'] or 0) / 1000:.2f} s | {(v['run_p50_ms'] or 0) / 1000:.2f} s | {v['base_share'] * 100:.0f}% | "
                 f"{v['run_share'] * 100:.0f}% |")
    e = lat["end_to_end"]
    cl = c["calls"]
    L.append(f"\nEnd to end p50 {(e['base_p50_ms'] or 0) / 1000:.1f} s → {(e['run_p50_ms'] or 0) / 1000:.1f} s (not comparable under "
             f"different load). LLM calls per answer turn {cl['llm_calls']['base']:.2f} → {cl['llm_calls']['run']:.2f}, JEV calls "
             f"{cl['jev_calls']['base']:.2f} → {cl['jev_calls']['run']:.2f}, tokens {cl['tokens']['base']:.0f} → {cl['tokens']['run']:.0f}.")
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m eval.v2.compare")
    ap.add_argument("--baseline", action="append", required=True, help="baseline run(s); several are pooled (e.g. per database)")
    ap.add_argument("--run", action="append", required=True, help="run(s) to compare against the baseline")
    ap.add_argument("--base-index", type=int, default=None, help="use one baseline run index instead of all runs")
    ap.add_argument("--out", default=None, help="write Markdown here (and .json next to it)")
    a = ap.parse_args(argv)
    base = [s for b in a.baseline for s in load_scores(resolve_run(b))]
    md, js = [], {}
    for r in a.run:
        c = compare(base, load_scores(resolve_run(r)), a.base_index)
        js[r] = c
        md.append(render(r, a.baseline, c))
    text = "\n".join(md)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        Path(a.out).with_suffix(".json").write_text(json.dumps(js, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(text)
