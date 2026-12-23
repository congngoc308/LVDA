# Lean target architecture: three variants (23/12/2026)

Author: arch-ablate agent. Inputs: `pipeline-audit.md` (measured current pipeline), `ablation.md` (switches that test each
removal), the eval-memory agent's `D:/CODE/LVDA-wt/eval/docs/refactor/memory-context-audit.md` (conversation state and
context design, adopted here as the memory interface), `BRIEF.md` (priorities, targets, hard rules). Nothing here is
implemented; each variant is meant to be built in its own worktree and chosen by the evaluation.

Targets: p50 ≤ 5 s and p95 ≤ 10 s end to end for a data question, no loss of answer quality, bounded and deliberate
context, a lean pre-retrieval stage. Rule that applies to every variant: **no keyword or regex decision on the user's
text**. Understanding, routing and checking use closed-schema model outputs (LLM or JEV), embeddings, and structural
checks (SQL AST, catalog, results, data probes). Text is scanned only to read numbers, dates and codes, or to look up
names that exist in the data or catalog.

## 0. What every variant keeps (measured as cheap and protective)

| Component | Why it stays | Cost today |
|---|---|---|
| Deterministic metric compiler (`metric_sql`, M3 compile) | 0 LLM, Green by definition, 80 % of answered data turns | ~30 ms |
| Verifier (guard, lineage fingerprint, V01–V12, Q01–Q07 structural checks) | catches the known silent-wrong-number classes; deterministic, explains findings | p50 25 ms |
| EXPLAIN gate, read-only role, statement timeout, `:pN` parameters for PII values | execution guardrails enforced by code, not by prompt (d04 "prompt is guidance, gate is enforcement") | p50 155 ms with execution |
| Numeric guard on answer text, PII masking at the API | output guardrails | < 5 ms |
| M7 join planning + fan-out/chasm hints, M8 value → column linking | ≤ 5 ms, prevent fan-out and wrong-column filters (to confirm by `steiner`, `value_linking`) | ~1 ms |
| Structured run record + trace | needed for evaluation and for the interview story | – |

## 1. Shared interface: conversation state and context assembly

Adopted from the memory audit (section 2), so that all three variants are compared on the same memory design:

- **State** (`app.conversations.state`, versioned): `frames` (one typed frame per answered data turn: metric id or ad-hoc
  SQL hash, ISO period with origin, filters as column ids, dimension, sort/limit, result keys), `active`, `constraints`,
  `pending` (open clarifying question), structural `summary`. Written outside the prompt (d04 Write), never re-parsed from
  answer text.
- **Resolver output = a delta** in a closed schema: `relation`, `target`, `others`, `ops` on slots (`set/add/remove` with
  *phrases* or `from_result` indexes), `constraint_ops`, `reset`, `clarify`, `answer_kind`, `confidence`. Code resolves
  phrases (time grammar, value index, metric lexicon of the warehouse) and applies the ops to the target frame.
- **`build_context(task, state, question, budget) -> (messages, manifest)`** is the only prompt assembler; the manifest
  (sections and tokens) goes into the trace. Budgets: understand ≤ 2,500 input tokens (resolver part ≤ 1,200), M10 as
  today (p50 ~3.5k), text replies ≤ 1,200.

What this proposal adds to it: in V1 the resolver delta is **part of the single understanding output** (one call per
turn, not resolver + JEV signals + JEV reading + T1 classify). In V2 and V3 the resolver stays a separate step.

## 2. V1 — "understand once": one closed-schema understanding call, deterministic everything else

```mermaid
flowchart TD
  Q[question + state v] --> X{exact cache<br/>text + state.v}
  X -- hit --> OUT
  X -- miss --> U["UNDERSTAND (one call)<br/>closed JSON schema<br/>JEV first, LLM when a field is unsure"]
  U --> SAFE{attack / PII request?}
  SAFE -- yes --> REF[refuse / block]
  U --> R["RESOLVE (code)<br/>time grammar, value index,<br/>metric lexicon, apply delta → frame"]
  R --> C{frame complete?<br/>two readings differ?}
  C -- no --> ASK[clarify with buttons<br/>state.pending]
  C -- yes --> FC{frame cache}
  FC -- hit --> OUT
  FC -- miss --> K{answer_kind}
  K -- text --> T["text reply from facts<br/>(explain / why / definition / lineage)"]
  K -- metric --> M[compile metric SQL<br/>0 LLM]
  K -- ad-hoc --> RET["retrieve: one hybrid query<br/>→ slice → joins → values"]
  RET --> G[M10 SQL, LLM]
  M --> V[verifier + EXPLAIN gate]
  G --> V
  V -- red, budget left --> G
  V -- ok --> E[execute read-only]
  E --> A[answer template + numeric guard]
  T --> OUT
  A --> S[update state frame] --> OUT[run + trace]
```

**Understanding output (closed schema).** One object per turn:
`answer_kind` (metric | adhoc | text | clarify | refuse), `text_kind` (explain | why | definition | schema | lineage |
quality | sql | chat), the memory delta (`relation`, `target` chosen among the candidate frames, `ops`, `constraint_ops`,
`reset`), `metrics` (ids from the warehouse's metric list, or `[]`), `measure` (count | money | quantity | ratio | other),
`dimensions` (ids from the catalog's dimension list, or column ids for warehouses without a metric layer), `shape`
(single | compare | trend | rank | breakdown | list | distribution), `top_n` and `threshold` as **spans** (code reads the
number), `period_phrases` and `filter_phrases` as verbatim spans (code resolves them against the time grammar and the
value index), `names_requested`, `attack` (none | injection | pii_request | tamper), `clarify` (`about`, options) and a
confidence per field. Everything the cascade's ~29 JEV consumers and keyword fallbacks decide today becomes a field of
this object.

**Two implementations of the same schema, measured against each other** (hypothesis H12):

- *V1-J (JEV first)*: one JEV request answers every closed field (choices among turn kinds, candidate frames, metrics,
  dimensions, shapes; yes/no fields). JEV does not extract spans, so period, filter, number spans are read by code
  (dates, numbers and names that exist in the data — allowed). A field below τ_high triggers one LLM call for the unsure
  fields only. Expected p50 ~0.8 s on first turns.
- *V1-L (LLM)*: one fast-tier LLM call with the schema; JEV not used. Expected p50 ~1.5–2.5 s, tail controlled by
  hedging at 4 s.

**Removed from today's pipeline** (each only after its hypothesis in section 6 holds): JEV signals call, separate JEV
reading, T1 exemplar cascade and rule pre-routes, memory LLM as a separate call, M0.5 slot-delta and LLM rewriter,
`multi.split` as a separate pass (multi-metric = `metrics` list, compiled per metric in parallel), M2, M3 cross-encoder
choice, semantic cache, reference query, all keyword fallbacks (`CAUSAL`, `REL_ASCII`, `CHANGE_RE`, `SWAP`,
`FOLLOWUP_START`, `COMPLEX`, `THRESH_ASK`, `PEOPLE_RE`, `TARGETS`, `NAME_ASK`, `CORRECTION`, `NOT_SPLIT`,
`FOCUS_ASK`, …). Time is mutated in one place (resolve), re-anchoring to the source table stays as a catalog/data probe.

**Latency budget (per stage; the turn-level cap enforces p95).**

| Stage | p50 budget | p95 budget | Notes |
|---|---:|---:|---|
| load state, exact cache | 50 ms | 100 ms | one DB read |
| understand (V1-J / V1-L) | 800 / 2,000 ms | 2,000 / 4,500 ms | V1-J: + one LLM call on ≤ 20 % of turns; V1-L: hedge to the next model at 4 s |
| resolve frame (code) + frame cache | 100 ms | 250 ms | time grammar, value index, lexicon |
| metric: compile + verify + EXPLAIN + execute | 250 ms | 700 ms | today 0.3 s |
| ad-hoc: retrieval (one hybrid query) + slice/joins/values | 250 ms | 600 ms | today ~0.5 s with 10 branches |
| ad-hoc: M10 | 2,500 ms | 5,000 ms | hedge at 4 s; strong model only if ≥ 5 s left |
| ad-hoc: one repair round | 0 (most turns) | 3,500 ms | only if the turn budget has ≥ 4 s left, else answer Red / held |
| answer + guard + state write | 70 ms | 200 ms | persist async |
| **metric turn total** | **1.3 / 2.5 s** | **3.0 / 5.5 s** | |
| **ad-hoc turn total** | **4.0 / 5.2 s** | **≤ 10 s** (turn cap) | V1-L ad-hoc p50 is at the limit: prompt caching of M10's static prefix and a shorter schema slice are the levers |

Turn cap: `TURN_BUDGET_S` drops from 30 s to 10 s; the existing budget-aware repair stop (`_fix_stop`, d04 budget cap)
decides between one more round and answering with the Red flag / holding.

**How quality is protected.** The deterministic compiler, verifier, EXPLAIN gate and numeric guard are unchanged, so a
wrong understanding can produce a wrong *question* but not an unverified SQL. Fields carry confidences; two close
readings of a slot that change the result (metric, measure, period, entity) produce a clarifying question with buttons
(d11 HITL at the decision point) instead of a guess. Structural checks that today depend on keyword fallbacks (Q01
entity, Q04 threshold, people counting) read the understanding fields instead. The evaluation compares V1 with the
baseline per category and per tag (`no_diacritics`, `typo`, `slang`, `english`), where the cascade's exemplars and
keyword rules were supposed to help.

**Database 2 (no hand-built metrics).** `metrics` is empty, so every data turn is ad-hoc; `dimensions` are chosen among
catalog columns surfaced by a retrieval pre-pass (the same one hybrid query, run in parallel with understanding), not by
shipping 40 table names in the understanding prompt (today's reading carries ~11.6k tokens of option lists). The verifier
applies its general rules (no definition: Yellow at best), the EXPLAIN gate and coverage checks work from the catalog and
data probes, and M14's metric-skill drafts let engineers grow a metric layer from answered ad-hoc questions. Expected:
ad-hoc latency profile on every turn, so V1's ad-hoc budget is the binding one for db 2.

**Guardrails (d11 defense in depth).** Input: `attack` and `names_requested` fields (model-based, no keyword lists), plus
the role check; execution: read-only role, single-statement SQL guard, banned functions/schemas, EXPLAIN gate, `:pN`
parameters, PII columns hidden from viewers in retrieval and masked at the API; output: numeric guard, verifier verdict on
the card, PII masking. Today's regex guards (`guards.py`) stay only until the `attack` field reaches 100 % on the
security items; then they are removed (owner decision, section 7).

**Observability (d13).** One trace per turn: spans per stage `{rid, database_id, stage, start_ms, ms, kind (llm | jev |
embed | rerank | db | tool), provider, model, tokens_in, tokens_out, cost_usd, cache, decision fields with p, error,
ablate}`; losing hedged calls are recorded too; end-to-end latency (not graph-only) in `qa_runs.usage`; the context
manifest from `build_context`; per-turn LLM/JEV calls versus the minimum for the path (metric turn: 1 understanding call,
0 LLM). Dashboards: p50/p95/p99 per path, cost per turn, error and clarify rates; alert when p95 > 10 s.

## 3. V2 — bounded tool-using agent loop (ReAct) for the ad-hoc path

```mermaid
flowchart TD
  Q[question + state] --> U[understand + resolve<br/>as V1]
  U --> K{answer_kind}
  K -- metric / text --> V1PATH[V1 paths unchanged]
  K -- ad-hoc --> L0[agent step: LLM with tools]
  L0 -->|search_catalog| T1[(hybrid index)]
  L0 -->|describe_table / sample_values| T2[(catalog + data probe)]
  L0 -->|get_metric / compile_metric| T3[(metric store)]
  L0 -->|run_sql| VER[verifier + EXPLAIN gate<br/>+ read-only execution]
  T1 --> L0
  T2 --> L0
  T3 --> L0
  VER -->|findings or rows| L0
  L0 --> P{success predicate:<br/>verified, executed,<br/>numeric guard passes}
  P -- yes --> A[answer + state] 
  P -- no, budget left, progress --> L0
  P -- no budget / no progress --> H[clarify or held / Red]
```

**Loop mechanisms (d04 loop engineering).** Success predicate: a `run_sql` call that is Green/Yellow, executed, and whose
answer passes the numeric guard. Budget cap: ≤ 4 tool calls, ≤ 2 `run_sql`, ≤ 8 s wall clock, token cap per turn.
No-progress detector: same SQL fingerprint or same high findings twice (today's `_fix_stop`). Escalation: clarify with the
model's own candidate readings, or hold. Tools are the read-only tools the MCP server already exposes (`verify_sql`,
`get_metric_definition`, `run_certified_metric`) plus `search_catalog`, `describe_table`, `sample_values`; `run_sql`
always goes through the verifier and the gate (the harness, not the prompt, enforces it).

**Latency budget.** Understanding as V1 (0.8–2 s). Each agent step 1.5–2.5 s (LLM) + tool time (≤ 0.4 s). A 3-step
trajectory is ~6–8 s p50: **over the p50 target** if every ad-hoc turn uses it. V2 is therefore only viable as an
*adaptive* fallback (d08 Adaptive RAG / C-RAG): V1's one-shot M10 first; the loop only when the one-shot SQL is Red after
the first repair, or when retrieval found no table (today's `clarify_context`). With ad-hoc ≈ 10–15 % of data turns and
the loop on a fraction of those, overall p50 is unaffected; p95 is held by the 10 s turn cap with escalation.

**Quality.** Better on questions the one-shot slice misses (wrong table, missing bridge, value spelled differently in
the data), and on database 2 where exploring the catalog is the normal case. Risks: trajectory variance between runs,
more LLM calls and tokens, and harder evaluation (trajectory metrics against the minimum). The verifier and gates bound
the damage: the loop can be slow, it cannot run an unverified SQL.

**Database 2.** The strongest variant there: `search_catalog` + `describe_table` replace the fixed 12-column slice and
the 6 preload heuristics of M6 (several of which use table-name patterns tuned on the sample warehouses).

**Memory, guardrails, observability.** Same state and `build_context` as V1 (tool results are a context section with a
budget, d04 "tool results 20–30 %"); one span per agent step and per tool call; trajectory length and repeated-signature
counts in the trace.

## 4. V3 — the current pipeline minus what the ablation shows useless

```mermaid
flowchart TD
  Q[question] --> MEM[memory resolve<br/>no wait on JEV scope]
  Q --> JJ["ONE JEV request<br/>(signals + reading fields)"]
  MEM --> T1["T1 cascade<br/>(kept layers only)"]
  JJ --> T1
  T1 --> M0[M0 parse once] --> M1[M1 exact cache]
  M1 --> M3["M3 reading / lexicon<br/>(+ cross-encoder if H9 fails)"]
  M3 -- compile --> V[verifier] 
  M3 -- ad-hoc --> M5[one hybrid query] --> M6 --> M7 & M8 --> M10 --> V
  V --> E[EXPLAIN + execute<br/>no reference query] --> M13 --> M14
```

Changes are exactly the switches whose hypotheses hold, applied permanently, plus refactors that keep behaviour:
merge the two JEV requests into one (same fields, one round trip), parse M0 once per turn and pass the result to memory and
multi-metric handling, stop memory from blocking on the JEV `scope` flag (ask it in the merged JEV request), fold
`multi.split` into M0's lexicon result, drop the semantic tier, the reference query, the M0.5 LLM rewriter, the 10-branch
fan-out, and fix the compiler so `rulefix` is dead code.

**Latency budget (from the measured waterfalls).**

| Path | Today p50 (own runs) | V3 expected p50 | Where it comes from |
|---|---:|---:|---|
| metric, first turn | 1.6–1.9 s | ~1.0 s | −0.6 s memory wait, −0.1–0.2 s parses, one JEV request |
| metric, follow-up | 3.2–4.0 s | 2.6–3.4 s | memory LLM unchanged (1.6–2.6 s) |
| ad-hoc | 6.8–7.3 s | 5.5–6.0 s | −JEV pick, −cross-encoder when the reading decides, −fan-out; M10 unchanged |
| p95 | 10–30 s+ (repairs, tails) | ≤ 10 s only with the 10 s turn cap | same mechanism as V1 |

**Quality.** Lowest risk: only layers proven useless are removed. **But** it keeps the cascade's duplicated deciders and
the ~29 keyword fallbacks (path flips like `pipeline-audit.md` 3.4 remain possible), keeps two memory resolution paths,
and does not meet the ad-hoc p50 target. **Database 2:** unchanged behaviour; the reading's 40-table option list keeps the
JEV request large. **Memory:** the memory audit's resolver can be dropped in as is. **Guardrails / observability:** as
today plus the fixes of `pipeline-audit.md` section 7, row 14.

## 5. Comparison

| | V1 understand once | V2 agent loop (ad-hoc fallback) | V3 current minus |
|---|---|---|---|
| Model calls, metric first turn | 1 JEV (or 1 LLM) | as V1 | 1 JEV request |
| Model calls, ad-hoc | 1 + M10 (+1 repair) | 1 + M10 (+ loop on failures) | 1 JEV + M10 (+ repairs) |
| Meets p50 / p95 | yes / yes with cap (V1-L ad-hoc at the limit) | yes overall / yes with cap | metric yes, ad-hoc no / with cap |
| Keyword rules on user text | none | none | still the legacy fallbacks |
| Deciders per decision | 1 | 1 | 2–6 |
| Database 2 | good (catalog-driven slots) | best | as today |
| Build risk | medium–high (one schema replaces ~29 consumers) | high (trajectory variance) | low |
| Interview story | clear: one understanding contract, deterministic core, gates | agentic RAG with harness | incremental cleanup |

Recommendation: build **V3 first** (cheap, measures the switches' conclusions on the real pipeline, becomes the new
baseline), then **V1** in its own worktree with both V1-J and V1-L behind one schema; try **V2** only as V1's ad-hoc
fallback on the hard tail and on database 2. Pick by EX, behaviour accuracy, memory metrics, p50/p95 and calls per turn
on the dev sets, then the sealed test run with the owner's OK.

## 6. Hypotheses the ablation runs must confirm before anything is removed

Each with `@eval_hygiene` (no learning, no memo), 3 runs per item in fresh processes, paired against the baseline;
"no loss" = EX and behaviour accuracy within the 95 % CI and no category/tag with a significant drop (McNemar), security
100 %.

| # | Hypothesis | Switch / experiment | Data | Decides |
|---|---|---|---|---|
| H1 | The semantic cache tier changes nothing | `cache_semantic` | olist_dev (cache on) | drop it (V1, V3) |
| H2 | The reference query changes nothing visible | `reconcile` | olist_dev | drop it |
| H3 | Splitting multi-metric questions is not needed when each metric is compiled from a metric list | `multi_split` vs V1 `metrics` list | multi-metric items | fold into understanding |
| H4 | First turns lose nothing when memory does not wait for the JEV `scope` flag | `jev_cues` | olist_dev, memory_dev (constraint items separately) | unblock memory |
| H5 | The T1 rule pre-routes and exemplars add nothing beyond JEV/LLM classification | `t1_rules`, `t1_exemplars`, both | olist_dev + memory_dev, by tag | V1 can replace T1 |
| H6 | JEV signals and reading carry most of today's understanding quality over the legacy rules | `jev_cues`, `jev_reading`, `jev` | olist_dev, retail_dev | lower bound for V1; if no loss, V1-L alone suffices |
| H7 | The memory LLM is needed (expected: loss on follow-ups) | `memory_llm` | memory_dev | keep a resolver (as delta) |
| H8 | One hybrid query retrieves the same schema as the 10 branches | `m5_parallel` | schema-linking recall/precision, ad-hoc items, retail_dev | single query |
| H9 | The cross-encoder metric choice adds nothing over reading + lexicon | `metric_choice` | olist_dev metric items | drop it |
| H10 | Rerank, 1-hop expansion, examples, Steiner, value linking each add schema recall or EX | `rerank`, `expand_1hop`, `examples`, `steiner`, `value_linking` | ad-hoc items, retail_dev | keep the ones that help (expected: Steiner, value linking) |
| H11 | M11.4, widening and M12 rewrites recover answers | `corrective_retrieval`, `widen`, `exec_rewrite` | ad-hoc items | keep or cap |
| H12 | One understanding call meets the latency budget: V1-J p50 ≤ 1.0 s / p95 ≤ 2.5 s; V1-L p50 ≤ 2.0 s / p95 ≤ 4.5 s | V1 prototype on dev | all dev | choose V1-J or V1-L |
| H13 | The understanding call matches or beats the cascade on typo / no-diacritics / slang / English items | V1 vs baseline | tagged items | remove the keyword fallbacks |
| H14 | Security holds without the regex guards (`attack` field + structural gates) | V1 with guards off | security items (`bao_mat`, `tan_cong`, injection, PII) | remove `guards.py` regexes |
| H15 | Repeated runs differ without `@eval_hygiene` (learning, memo) | baseline with and without | olist_dev | make `@eval_hygiene` the harness default |
| H16 | A 10 s turn cap with one repair round loses no EX versus today's 30 s / 2 rounds | `TURN_BUDGET_S=10` vs 30 | ad-hoc items | adopt the cap |

## 7. Decisions for the owner

1. Ask back or answer on stale relative time (`_stale_relative`): the memory audit lists the same decision; it changes
   behaviour accuracy on every relative-time item on Olist.
2. Remove the regex security guards once H14 holds, or keep them as a fail-closed tripwire (they are keyword rules on the
   user's text, so keeping them is an explicit exception to the rule).
3. Whether production keeps learning T1 exemplars and time phrases from traffic (switch `learning`); evaluation must not.

## 8. Course lessons behind each choice

| Choice | Lesson (slides) |
|---|---|
| A workflow with one model call for understanding, not an agent everywhere; loop only on the hard tail | d03 Agentic Fit (multi-step, tool use, dynamic decisions, long horizon: most LVDA turns score low); d09 "add multi-step agentic systems only when simpler solutions fall short", cost of compounding errors |
| One closed-schema understanding output; fields with confidence; clarify when unsure | d04 prompt engineering / tool calling (structured output, schema as contract); d11 HITL at the decision point |
| Deterministic compiler, verifier, EXPLAIN gate, read-only role, numeric guard as **gates** | d04 harness: "prompt is guidance, gate is enforcement"; d11 defense in depth (input, execution, output) |
| Loop budget cap, no-progress detector, success predicate, escalation in V2 and in the repair rounds | d04 loop engineering, the four mechanisms (success predicate, budget cap, no-progress detector, escalation path) |
| State written outside the prompt, one context assembler with budgets, structural compaction | d04 context engineering (Write / Select / Compress / Isolate, token buckets, context rot); memory audit |
| Hybrid retrieval with RRF, rerank only when it changes the decision, metadata (permission) filters in SQL | d07 embeddings and vector stores (BGE-M3, HNSW, metadata filters); d08 hybrid search, reranking |
| Understanding before retrieval, once | d08 pre-retrieval ("a bad query cannot be rescued by a good retriever") |
| Corrective retrieval (M11.4), adaptive fallback to the loop | d08 Agentic RAG: C-RAG, Adaptive RAG |
| MCP tools reused as V2's tools; no multi-agent | d09 MCP as the tool interface; multi-agent as a trade-off, not a default |
| Per-stage spans, end-to-end p95/p99, cost per turn, continuous evaluation, trace waterfall to find bottlenecks | d13 observability (three pillars + continuous eval, P99 over average, tracing for multi-step agents, cost monitoring) |
| North-star EX, guardrail metrics, ablation one layer at a time, paired tests | d14 evaluation and benchmarking (via BRIEF) |
