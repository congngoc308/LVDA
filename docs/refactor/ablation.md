# Ablation switches (`LVDA_ABLATE`)

Code: `backend/lvda/ablate.py`; tests: `backend/tests/test_ablate.py`. Audit that motivates each switch:
`pipeline-audit.md`.

## How to use

```bash
# one layer off for the whole process (read on every check, so it can change between requests)
LVDA_ABLATE=rerank python -m eval.v2.run ...
# several layers, or a preset
LVDA_ABLATE="jev_cues,multi_split"   LVDA_ABLATE="@fast_rag,metric_choice"
```

```python
from lvda import ablate
with ablate.override(["steiner"]):        # in-process, this context and threads started with a copied context only
    run = answer_question(1, None, "…")
```

- Unset (or empty) → nothing is switched off and every code path is exactly as before (tests
  `test_unset_means_nothing_switched_off`, `test_graph_unset_is_unchanged_and_all_off_still_answers`).
- Unknown names in the variable are ignored with one warning in the log; `ablate.on()` with a misspelt name in code
  raises, so a typo cannot silently measure the baseline.
- Every run records the switches in force: `usage.ablate` (in `app.qa_runs` and the returned run) and `ablate` in the
  `logs/trace.jsonl` line. The harness should store the same list in its results.
- The environment variable is process-wide: to compare configurations concurrently, run one process per
  configuration or use `ablate.override` per worker context.
- Switches only turn existing code off. Where the fallback is a legacy keyword rule (the JEV switches), that rule already
  existed for the "no JEV key" case and is not extended; the measurement then says how much JEV adds over those rules,
  not that the rules are a target design.

## Switches

Expected effects are hypotheses from the audit (numbers from `pipeline-audit.md`); the ablation runs decide.
"Risk" is the risk to answer quality if the layer were removed for good.

### Before the graph and the understanding cascade

| Name | Turns off | Fallback | Expected effect | Risk |
|---|---|---|---|---|
| `jev` | every JEV call: signals (`cues`), reading U, `decision.classify`/`choose` escalation, time `jev_parse`, memory scope | the legacy rules for "no JEV key": regex fallbacks in ~29 call sites, LLM `classify` in T1, memory LLM on every follow-up | −1.0–1.3 s per turn (2 calls), +LLM calls (T1 classify, memory); quality likely down on typos, no-diacritics, slang | high |
| `jev_cues` | the JEV signal call fired at the start of the turn (relation, ask, kind, task, relative, people, refers, exclude, parts, scope) | each consumer's regex fallback; memory treats scope as "not set" | −0.6 s on first turns (memory no longer waits), small change on follow-ups | medium |
| `jev_reading` | the JEV understanding sheet U (prefetched and inline) | T1 without the JEV label (→ LLM classify when exemplars are unsure), M3 without the reading metric (lexicon + cross-encoder), M6 without entity/source preload, no time reshape | −0.6 s wait in T1, −4 candidate searches; M3 slower (cross-encoder on more turns) | medium–high |
| `t1_rules` | T1 rule pre-routes: result ops on the previous table, metric-definition detection, deprecated table, correction, calendar question, "A or B", thanks/greeting and "SQL" keyword rules. Safety guards (`guards.check`) stay | T1 classify (exemplar → JEV → LLM); result-op questions rerun as data questions | removes keyword routing (27 % of T1 decisions); result-op and definition turns slower (0 LLM today) | medium |
| `t1_exemplars` | BGE-M3 exemplar similarity and the exemplar+lexicon "data" shortcut | JEV reading label → memory hint → `decision.classify` (JEV → LLM → cross-encoder), last resort "data" | +JEV/LLM classify on ~43 % of turns decided locally today | low–medium |
| `memory_llm` | the memory LLM call (`resolve_reference`: target turn, relation, standalone, constraints), also on a first turn that sets a scope | the existing no-LLM path: JEV relation says follow-up → top-scored candidate turn, else a new question; no standalone, so M0 slot-delta inherits slots | −1.6–2.6 s (tail −9 s) on every follow-up; worse on corrections, topic switches, elliptical questions | high |
| `followup_rewrite_llm` | the M0.5 LLM standalone rewriter (fires when memory gave no standalone and the follow-up has no slot) | slot-delta | ~0 (1 / 893 runs) | low |
| `multi_split` | splitting "A và B …" into one question per metric | the whole question goes through one graph run | −50–250 ms per turn; multi-metric questions answered as one (ad-hoc) or only the first metric | low (1 % of turns) |
| `time_llm` | the LLM fallback of M0 time parsing (unknown phrases, typos, English, event names with a generic word) | learned phrases → JEV closed lists (`jev_parse`) → ask back | −2.7 s p50 on the 12/29 turns that use it; more ask-backs | medium |
| `learning` | reading and writing self-learned items: T1 exemplars (`app.turn_examples`) and time phrases (`app.time_phrases`) | built-in exemplars only; time parse without learned phrases | eval runs stop changing the system; slightly more JEV/LLM calls | none for eval |
| `memo` | reuse of in-process DecisionPort results (JEV/LLM/cross-encoder decisions memoised by input) | every decision recomputed | repeated runs in one process become independent; slower repeats | none for eval |

### Metric path

| Name | Turns off | Fallback | Expected effect | Risk |
|---|---|---|---|---|
| `cache_semantic` | M1 semantic tier (canonical embedding, pgvector lookup, signature + confirm) | exact and negative tiers only; cache rows written in this mode have no embedding | −1 embedding per turn; 0 hits lost (none in 154 lookups) | very low |
| `metric_choice` | the M3 cross-encoder choice over top-5 metric cards and its JEV escalation (and the metric card search) | a JEV reading metric or an inherited/forced metric as before; otherwise a metric name found in the warehouse's own metric lexicon; otherwise the ad-hoc path | −0.7–1.5 s on turns where the reading is unsure; more ad-hoc turns (Yellow, +1 LLM) | medium |
| `rule_fix` | AST rule fix of a red compiled metric SQL | the red SQL runs and the answer carries the Red flag (as after two failed rounds) | shows how often a compiled SQL is wrong (23 runs in history) | low (if the compiler is fixed) |
| `reconcile` | the M12 reference query next to the metric SQL | no reconciliation (`status: skipped`) | −1 query when it would run (21 / 435) | low |

### Ad-hoc RAG path

| Name | Turns off | Fallback | Expected effect | Risk |
|---|---|---|---|---|
| `domain_pick` | M5.0b domain filter (cross-encoder over business-domain names) | search all domains | Olist: none (≤ 3 domains); db 2: more candidates, maybe lower precision | low–medium |
| `m5_parallel` | the 10 per-index branches (5 indexes × keyword/vector) | one node, one SQL statement: keyword and vector search over all indexes with the rank computed inside each index (`retrieve.search_all`), same permission and domain filters, same RRF | −0.1–0.2 s and 9 fewer connections; same candidates expected | low |
| `rerank` | cross-encoder rerank of the top candidate tables | fused retrieval scores | −up to 1.5 s (CPU); schema-linking recall may drop when top tables are close | medium |
| `expand_1hop` | 1-hop join-graph expansion from the top 3 tables | only retrieved tables (M6 still adds dims/facts by its own rules) | fewer tables in the slice; bridge tables may be missing | medium |
| `examples` | M9a/M9b examples (verified Green queries, nearest metric definitions) in the M10 prompt (metric context stays) | prompt without examples | −0.2 s, shorter prompt; SQL style/definitions may drift | medium |
| `steiner` | M7 Steiner tree, bridge tables, multi-key choice, fan-out/chasm hints and CTE template | the declared FK edges between tables already in the slice | ~0 latency; more fan-out mistakes caught later by V05 (one more repair) | medium |
| `value_linking` | M8 linking of non-PII value mentions to columns (and the column choice) | no value links in the prompt; **PII mentions still become `:pN` parameters** | LLM must find filter values from the schema's enum notes; wrong-column filters | medium |
| `corrective_retrieval` | M11.4: a missing table/column verdict (V01, Q01 entity, Q02 quantity) reloads tables | an LLM fix round on the same schema | fewer correct repairs (9 runs in history) | medium |
| `widen` | M10: when the LLM says data is missing, search more tables and retry (≤ 2) | the turn is refused ("warehouse has no data for …") | more false "missing data" refusals (2 runs in history) | medium |
| `exec_rewrite` | M12 rewrites after EXPLAIN/execution: E01 coverage/empty, E02 duplicate groups, E03 opaque ids, E04 heavy SQL | answer as is; heavy SQL is blocked instead of rewritten; empty/no-data noted in the answer | fewer LLM rounds; some empty or duplicate-group answers | medium |

### After the answer

| Name | Turns off | Fallback | Expected effect | Risk |
|---|---|---|---|---|
| `chart_llm` | the LLM chart template choice (`/runs/{id}/charts` refine) | the default valid template; `charts_pending` is not set | −1 LLM call off the critical path | low |

## Presets ("fast path" experiments)

Presets are only combinations of the switches above; they add no code path. Use them to test the latency hypotheses of
`architecture-proposal.md` before any variant is built.

| Preset | Expands to | Hypothesis it tests |
|---|---|---|
| `@pre_graph` | `jev_cues`, `multi_split`, `memory_llm` | most of the pre-graph time can go without a quality loss on first turns (expect a loss on follow-ups from `memory_llm`) |
| `@understanding` | `jev`, `t1_exemplars`, `time_llm`, `followup_rewrite_llm` | the understanding cascade minus its model-based layers (lower bound for V1) |
| `@fast_rag` | `m5_parallel`, `rerank`, `expand_1hop`, `domain_pick`, `examples` | ad-hoc retrieval can be simplified without losing schema-linking recall |
| `@fast_metric` | `cache_semantic`, `metric_choice`, `reconcile` | the metric path needs only reading/lexicon + compiler |
| `@post` | `chart_llm` | – |
| `@eval_hygiene` | `learning`, `memo` | recommended for **every** evaluation run, baseline included: no learning from evaluation items, independent repeats |

## Recommended run plan

1. Baseline with `@eval_hygiene` (3 runs per item, fresh process per run).
2. Each single switch + `@eval_hygiene`, on `olist_dev` and `memory_dev`; the RAG switches also on `retail_dev`.
3. Presets, then the combination of every switch that showed no loss.
4. For each: EX (north star), behaviour accuracy and false refusals, p50/p95 end-to-end latency (from the trace, not
   `usage.latency_ms`), LLM/JEV calls per turn; paired McNemar against the baseline on the same items.
