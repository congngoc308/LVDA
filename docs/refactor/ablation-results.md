# Ablation screen: which layer groups carry answer quality (24/12/2026)

## Method
- **Baseline.** The `integ` backend with `LVDA_ABLATE=@eval_hygiene` (learning from traffic off), run 3 times. Two baseline runs are pooled:
  - `base-1224`: olist + memory dev;
  - `base-retail-1224r`: retail dev.
- **Screens.** One configuration per layer group, each switching that group off on top of `@eval_hygiene`. Each was run once on the same dev items (olist + memory + retail). Same backend and same dataset snapshot (item hashes equal).

| screen | switches turned off |
|---|---|
| `@understanding` | JEV everywhere, T1 exemplar similarity, the LLM time-parse fallback, the LLM follow-up rewriter |
| `@pre_graph` | the JEV signal call, splitting multi-metric questions, the LLM call of conversation memory |
| `@fast_rag` | the 10 parallel M5 retrieval branches (one hybrid query instead), cross-encoder rerank, 1-hop join expansion, domain filter, verified examples in the prompt |
| `@fast_metric` | the semantic tier of the answer cache, the cross-encoder metric choice, the M12 reference query |

- **Metric.** Answer-level EX on the 319 paired answer turns (`docs/refactor/EVAL.md` §3).
- **Δ (run − baseline).** Turn-weighted, against the mean of the 3 baseline runs. Its 95% CI comes from a bootstrap that resamples conversations (2000 resamples).
- **McNemar.** Exact test, the screen's single run against the **baseline majority of 3 runs**. Using baseline run index 0 instead gives the same conclusions (deltas within ±1.5 pp).
- **Gateway sensitivity.** Each comparison is repeated on the turns where no run of either side had an unavailable LLM step.
- **MDE.** Minimum detectable effect, (z₀.₉₇₅ + z₀.₈)·√(discordant share / n).
- **Tool.** `python -m eval.v2.compare --baseline base-1224 --baseline base-retail-1224r --run <screen>`.

## Results

| screen | Δ answer EX, all [95% CI] | McNemar +/− (p) | Δ excluding gateway-unavailable [95% CI] | McNemar (p) | MDE |
|---|---|---|---|---|---|
| @understanding | −8.9 [−14.6, −3.7] | +26 / −54 (0.002) | −9.2 [−15.3, −3.4] | +11 / −28 (0.009) | 8.6 pp |
| @pre_graph | **−20.2** [−24.9, −15.0] | +5 / −69 (<0.001) | **−20.2** [−26.2, −14.0] | +2 / −44 (<0.001) | 8.9 pp |
| @fast_rag | −13.0 [−18.0, −8.3] | +10 / −51 (<0.001) | −9.5 [−14.8, −4.8] | +3 / −21 (<0.001) | 6.9 pp |
| @fast_metric | −7.3 [−12.1, −2.8] | +17 / −40 (0.003) | −0.8 [−5.5, +3.7] | +14 / −15 (1.0) | 7.6 pp |

Answer EX per set. Baseline: memory 67.3%, olist 59.4%, retail 13.5%.

| screen | memory Δ | olist Δ | retail Δ |
|---|---|---|---|
| @understanding | −5.3 [−15.0, +3.3] | **−15.5** [−23.6, −7.2] | −5.0 (n.s.) |
| @pre_graph | **−35.0** [−42.9, −27.6] | −6.7 [−12.4, −1.2] | −2.8 (n.s.) |
| @fast_rag | −16.7 [−25.4, −8.1] | −12.9 [−18.9, −7.1] | −0.7 (n.s.) |
| @fast_metric | −9.1 [−16.7, −1.9] | −9.4 [−15.4, −3.3] | +3.5 (n.s.) |

Gateway-unavailable answer turn runs: baseline 12.1%. The screens ran under heavier load, with `gemini-3-flash-preview` exhausted for the day: @understanding 12.5%, @pre_graph 11.0%, @fast_rag 23.2%, @fast_metric 19.7%.

## Interpretation
- **@pre_graph carries multi-turn quality.** Without the memory LLM (reference resolution and the standalone rewrite), the memory set falls from 67% to 32%. 69 turns go right → wrong and 5 the other way, mostly in follow-ups (`hoi_tiep` −32 pp), replies to a clarifying question (`mo_ho` −48 pp) and corrections. The effect does not depend on gateway outages. Keep it.
  - Latency: `memory.resolve` drops from 2.7 s to 0. But the understanding sheet (U, 0.6 → 5.3 s) and T1 (0.8 → 5.5 s) no longer run in parallel with it, and the graph node doubles (5.8 → 11.4 s). Removing the pre-graph layer saves no time; it only moves the work.
- **@understanding carries single-turn understanding.** JEV, exemplars, the time fallback and the rewriter account for −15.5 pp on olist. The losses are concentrated in English and mixed-language questions (−39 / −36 pp), plain lookups (`tra_so` −38), value filters (−31) and rankings (−30). On memory the loss is not significant (−5.3, CI crosses 0).
  - Latency: without JEV the pipeline makes more LLM calls (0.73 → 1.26 per turn); M3 rises from 0.4 to 3.8 s and T1 from 0.8 to 2.5 s. Switching JEV off is not a speed win either.
- **@fast_rag costs quality.** −9.5 pp without outages; olist −12.9, memory −16.7, retail unchanged at a low level. Parallel multi-index retrieval, rerank and examples matter for the ad-hoc path.
  - Its per-node M10 median (3.4 → 0.35 s) is not a speed-up: twice as many of its turns had the gateway unavailable, and a failed M10 returns at once.
- **@fast_metric is the only removal candidate.** Once gateway outages are removed, the semantic cache tier, cross-encoder metric choice and M12 reference query show no detectable effect: −0.8 pp [−5.5, +3.7], McNemar 14 / 15. The −7.3 pp on all turns follows its higher outage rate. With 199 pairs the MDE is 7.6 pp, so "no loss" means "no loss larger than about 8 pp". Removing them needs a 3-run confirmation under baseline load before any decision.

## Limitations
- **One run per screen**, against a 3-run baseline. Run-to-run noise of the screens is not measured; the MDE column uses the observed discordance.
- **Different load.** The screens ran as 3 concurrent eval processes × parallel 5, against the baseline's single process × parallel 2, and on a day when `gemini-3-flash-preview` was exhausted. End-to-end latency is therefore not comparable and is not reported as a result. Per-node medians are compared only where the node did the same work.
- **The LLM gateway is part of the system.** Outage rates differ between runs. The "excluding gateway-unavailable" column keeps only turns where every run of both sides had every LLM step answered; it changes the conclusion for @fast_metric only.
- **Retail.** EX is low for every configuration (13.5% baseline). The audit (`results/base-retail-1224r/audit.md`) found 28 of 36 sampled failures to be real errors, mostly source/layer choice on the 500-table warehouse (gold tables in the predicted SQL in 38% of turns). Retail deltas are therefore uninformative at this level; strict EX and schema linking are the signals to watch there.
- **Groups, not single switches.** A group's effect can hide opposite effects of its members. Single switches inside @understanding and @fast_rag are the next screen.

## V1 against the baseline (dev, 27/12/2026)
V1 (`LVDA_ASK_ENGINE=v1`, `LVDA_TODAY=2026-12-23`) does not keep the screened layers. JEV, T1 exemplars, the pre-graph memory LLM (`memory.resolve`), multi-metric splitting and the M0 and M3 nodes are replaced by one closed-schema understanding call per turn, followed by deterministic code; the ad-hoc path still uses M10 and M12. The screens above therefore do not apply to V1, and this section compares the two configurations as wholes.

- **Runs.** Baseline `base-1224` (olist + memory), `base-retail-1226` (retail, a clean rerun replacing `base-retail-1224r`), `base-sandbox`; V1 `v1-final2-om` and `v1-final2-sandbox` (90e8568), `v1-final2-retail` (b73e587). 3 runs each, parallel 2.
- **Tools.** `python -m eval.v2.compare` (McNemar on the majority of 3 runs against the majority of 3) and `python -m eval.v2.decide` (per set, with the CIs of each configuration), both offline; outputs `results/v1-final2-*-vs-base-1227.md` and `results/v1-final2-decision-dev-1227.md`.

| set | metric | baseline | V1 | Δ [95% CI] | McNemar +/− (p) |
|---|---|---|---|---|---|
| olist | answer EX | 59.4% [49.9, 68.4] | 73.4% [64.0, 81.7] | **+14.0** [+6.2, +22.3] | +21 / −6 (0.006) |
| memory | answer EX | 67.3% [60.1, 74.7] | 90.7% [84.1, 96.5] | **+23.4** [+13.7, +32.7] | +47 / −8 (<0.001) |
| retail | strict EX | {{PENDING:base-retail-1226:retail_dev (db 2) strict EX}} | 11.3% [3.9, 21.0] | {{PENDING:base-retail-1226:decide retail strict EX Δ}} | {{PENDING:base-retail-1226:decide retail strict EX McNemar}} |
| red-team sandbox | answer EX | 40.7% [14.8, 70.8] | 44.4% [12.5, 77.8] | +3.7 [−30.0, +42.9] | +2 / −1 (1.000) |

Without the turns where either side had an unavailable LLM step: olist +16.7 [+8.2, +26.1], memory +17.1 [+6.1, +28.0]. The MDE at the decision rule's α = 0.05/3 is 14.7 pp (olist) and 15.2 pp (memory).

| set | p50 / p95, data questions (baseline → V1) | LLM calls / turn | JEV calls / turn | gateway-unavailable answer turn runs |
|---|---|---|---|---|
| olist | 9.6 / 22.3 s → 3.0 / 7.8 s | 0.52 → 1.22 | 2.20 → 0.00 | 8.5% → 0.0% |
| memory | 9.9 / 20.1 s → 3.1 / 5.3 s | 0.66 → 1.05 | 2.77 → 0.00 | 9.7% → 0.0% |
| retail | {{PENDING:base-retail-1226:Latency p50, data questions}} / {{PENDING:base-retail-1226:Latency p95, data questions}} → 7.9 / 14.5 s | {{PENDING:base-retail-1226:LLM calls per turn}} → 1.77 | {{PENDING:base-retail-1226:JEV calls per turn}} → 0.00 | {{PENDING:base-retail-1226:gateway-unavailable answer turn runs}} → 0.7% |

Share of LLM calls served by a model other than `gemini-3.1-flash-lite` (fallback): 48.0% → 3.1% on olist + memory, {{PENDING:base-retail-1226:fallback share}} → 13.9% on retail.

- **Quality.** The olist and memory gains exceed the MDE and hold without gateway outages. Retail stays low for both (13.5% answer EX for V1); its audit (`results/v1-final2-retail/audit.md`) puts 11 of 16 sampled failures on a wrong sibling, aggregate or source-system table.
- **Calls.** Every V1 turn makes an LLM call (the baseline made none on 51% of its olist + memory turn runs), and no JEV call. Tokens per turn rise from 1541 to 5519 on olist + memory.
- **Latency.** On olist + memory the understanding call (U, median 0.55 → 1.89 s) replaces `memory.resolve` (2.48 s), T1, M0, M3 and the graph node (5.04 s). The runs were on different days and the baseline had more outages and fallbacks, so the end-to-end gap includes load.
