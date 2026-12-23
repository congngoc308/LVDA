# LVDA pipeline audit (23/12/2026)

Author: arch-ablate agent, branch `ablation-switches`. Scope: everything a question goes through, from
`agent/pipeline.answer_question` to the persisted run: the work before the LangGraph graph starts (memory, JEV, multi
split), the 40 graph nodes in `rag/graph.py` and the modules they call (`rag/*`, `agent/*`, `verifier/*`, `hints.py`,
`sqlscope.py`, `catalog.py`). Companion documents: `ablation.md` (the switches that test each finding) and
`architecture-proposal.md` (lean target). The conversation-memory side is audited in depth by the eval-memory agent
(`D:/CODE/LVDA-wt/eval/docs/refactor/memory-context-audit.md`); this file covers it only as far as latency and overlap.

## 0. Sources of the numbers

| Source | What | Scope |
|---|---|---|
| `app.qa_runs.usage.steps` | per-node `ms` of every graph run (graph only, **excludes** pre-graph work) | database 1, LangGraph engine, 01–21/12: 861–893 runs |
| `D:/CODE/LVDA/backend/logs/trace.jsonl` | spans for the whole turn (memory, JEV, LLM per task, graph) | 137 rows, 73 attributable to db 1 through `request_id`; 26 unattributable rows and 38 rows of db 42/43 are not used |
| Own timing runs (this agent) | 28 turns of the agent's own questions on Olist, through `answer_question` like the app (viewer, `no_cache`, models warmed as in `lvda.main`), 2 processes | `scratchpad/ablate/timing_base{1,2}.json` |
| Code reading | call graph, which model each step calls, what decides what | worktree @ 804d019 |

Caveats. (1) `qa_runs` spans December and includes older versions of the code (e.g. before the reading prefetch existed:
425 of 483 readings were inline), so its p90s are pessimistic for today's code; the own timing runs measure today's code.
(2) Step times of parallel nodes overlap, and the T1 step includes waiting for the JEV reading. (3) `usage.latency_ms`
is graph-only: the pre-graph part (p50 1.4 s, p90 5.3 s in the trace) is missing from every latency stored in `qa_runs`.
(4) No question text from `qa_runs` is quoted here except the ones the brief already quotes and the agent's own questions,
so that no evaluation item leaks into this file. Database 2 has only 4 runs in `qa_runs`; the Docker engine went down
during the audit (18:00), so the planned timing runs on database 2 could not be made (see 6).

## 1. Life of a turn (today)

```
answer_question ─ obs.begin
 ├─ conversations.exists/create                          DB
 ├─ memory.cards (one read of all past turns)            DB 20–40 ms
 ├─ _start_parallel ── cues.prefetch ───────────────── JEV #1 "signals" (8–11 fields) ~0.6 s   (background)
 │                   ├ understand.prefetch ─ 4×M5 search + embed + concept values → JEV #2 "reading" (15 fields,
 │                   │                                                             ~11.6k input tokens) ~0.65 s (background)
 │                   └ ensure_index thread
 ├─ memory.resolve ── waits for JEV #1 (relation/scope) ── candidates (m0.analyze + embeddings) ── LLM resolve_reference
 │                    (follow-ups; 1.6–2.6 s, tail 5–9 s)                                           ── critical path
 ├─ (meta) memory.meta_answer                            LLM
 ├─ multi.split ── m0.analyze again (+ JEV "parts" when ≥ 2 metric names)     60–250 ms, critical path
 └─ graph.ask ── ensure_index, role, 3× load_run, cues.begin(keep), prefetch again
      T1 turn ── guards (regex) → 6 rule pre-routes → exemplar BGE-M3 → waits JEV #2 → classify (JEV → LLM) → text nodes
      M0 ── m0.analyze (3rd parse) + reshape by reading + timeparse (calendar → learned → LLM → JEV) + stale/basis/compare
      M1 ── exact cache, semantic cache (embed + pgvector + confirm LLM)
      M2 ── years outside data / meta / threshold → intent
      M3 ── metric: reading → lexicon → cross-encoder (+ JEV "pick") → compile (0 LLM) ──────────────────┐
      │      ad-hoc: domain pick (cross-encoder) → Send ×10 M5 + M9a → merge/rerank → M6 → M7 ∥ M8 ∥ M9b → M10 (LLM)
      M11 verifier (+ question/basis/snapshot checks) → rule fix | M11.4 → M6 | M10 fix (LLM)  ◄───────────┘
      M12 EXPLAIN gate → run (+ reference query) → coverage/dup/opaque checks → rewrite (LLM) | M13
      M13 answer template + numeric guard → M14 memory/outbox
 ├─ _persist (qa_runs, qa_attempts), memory.save_analysis, memory.maybe_compact (background LLM)
 └─ obs.finish → logs/trace.jsonl
```

## 2. Node by node

Legend for calls: **L** = LLM call (gateway, Gemini chain), **J** = JEV call, **E** = BGE-M3 embedding (ONNX, CPU),
**R** = BGE cross-encoder (ONNX, CPU), **D** = Postgres query. Latency: p50/p90 in ms; `qa` = `qa_runs` (db 1),
`own` = own warm timing runs.

### 2.1 Before the graph

| Step | Purpose | State in → out | Calls | Latency | Failure modes caused / prevented | Overlap, notes |
|---|---|---|---|---|---|---|
| `answer_question` / `_answer` | entry; SQL mode or question mode; conversation id | question, cid → run | D | – | prevents: SQL pasted in text is verified, not "answered" | SQL detection is a regex on the text (`looks_like_sql`), acceptable (reads code, not meaning) |
| `memory.cards` | one read of the conversation's turns (40 result rows each) | cid → cards | D | own 20–40 | – | – |
| `cues.prefetch` (JEV #1 "signals") | closed questions read once per turn: relation, about, ask, kind, task, relative, people, refers, exclude, parts, scope | question + last turn → cached answers | J | own 550–750; trace JEV p50 904, p90 1,805 | prevents keyword fallbacks firing; causes: every consumer falls back to a regex when p < 0.8 | its fields are read in **≥ 25 call sites** (cues.get/flag) across T1, M0, M3, M11, M13, memory, multi, guards, resultops |
| `understand.prefetch` (JEV #2 "reading") | the U sheet: label, shape, time, entity, measure, names, metric, dimension, source table, domain, concept, table/column/direction/check | question → reading | 4×D (M5 search) + E + D (value options) + J | own: JEV 600–950 ms, starts ~0.5 s after the turn (candidate search first); 11,629 input tokens on Olist | prevents: wrong metric / entity / source table; causes: reading and cues disagree (two calls, same question) | second JEV call on the same text; the two could be one request (JEV answers many questions per call) |
| `memory.resolve` | which past turn the question refers to, relation, standalone rewrite, constraints | question, cards → ref {relation, run_id, standalone, turn_label, time_change} | waits J#1; E (candidates); m0.analyze; **L** `resolve_reference` | first turns: blocked ~600 ms on J#1 for the `scope` flag even though the answer is almost always "no scope"; follow-ups: own 2.4–3.2 s (L 1.6–2.6 s), one 9.1 s (first model > 6 s, hedge); trace LLM p50 2,335, p90 6,149 | prevents: wrong inheritance (memory audit F-cases); causes: non-deterministic relation → path flips (see 3.4) | relation decided again by J#1 `relation`, by T1 `label`, by `turn.correction` (regex), by `resultops.detect` (regex + JEV) |
| `memory.meta_answer` | answers "why did you say X before" | refs → explanation, rerun question | L | rare (1/893 runs) | – | – |
| `multi.split` | "gmv và số đơn SP 2018" → one question per metric | question → parts | m0.analyze (D lexicon), J "parts" (when ≥ 2 metrics), regex `NOT_SPLIT` fallback | own 50–250 on **every** turn, on the critical path | splits 9/893 runs (1 %) | second M0 parse of the same text; metric names come from the lexicon, so the split is a dictionary lookup, but the "compare or separate questions" decision falls back to a keyword list |
| `graph.ask` setup | role, load ctx/prev/basis runs, re-register cues for the text the graph runs | – | 4×D, possibly J#1 again | ~30 | – | when memory rewrote the question, J#1 runs **again** on the new text (seen in own runs: +567 ms) |

### 2.2 Graph: turn classification (T1) and text replies

| Node | Purpose | State in → out | Calls | Latency | Fires / decides | Failure modes, overlap |
|---|---|---|---|---|---|---|
| `turn` (T1) | turn type before the data pipeline | question, ctx.prev, ctx.relation, turn_hint → `turn` {label, stage}, `reading` | `guards.check` (6 regex families + J kind), 6 rule pre-routes (`resultops.detect`, `is_def_question`, `deprecated_table`, `turn.correction`, `calendar_question`, `either`), exemplar similarity (E over ~330 exemplars + learned), waits J#2, `decision.classify` (J → L → R) | qa p50 1,074, p90 4,285 (n 840; includes the wait for J#2); own 90–560 | stage: local 620 (69 %: rules 240, exemplar+lexicon 343, exemplar 37), JEV 160 (18 %), LLM 77 (9 %), memory hint 6 | the rule pre-routes are keyword/regex decisions on the user's text (27 % of T1 decisions); `_remember` writes JEV/LLM decisions into `app.turn_examples` (292 rows: 231 JEV, 61 LLM) → **the system learns from evaluation traffic** and repeated runs are not independent; one decision (is this about the previous result?) is taken by up to 6 deciders |
| `guard` | PII request, injection, tamper, missing follow-up, advice, "what is last month" | → refusal text | regex + J kind/relative | 0 | 93 runs | security guard, must stay; regexes on user text (allowed only as a fail-closed safety net, see proposal) |
| `result_op` | filter/lookup/share/extreme/change/rank_diff/reconcile on the previous table | prev table → computed answer | 0 L, 0 SQL (reconcile runs metrics) | qa p50 54 | 54 runs | fast and grounded; the trigger is a keyword/threshold regex when JEV `ask` is unsure |
| `metric_def` | metric definition from YAML | → card | **L** `metric_def_answer` for specific questions | qa p50 1,731, p90 7,258 (n 97) | 99 runs | **observability bug**: the step is labelled "(0 LLM)" and its LLM call is not counted in `llm_calls` (`n_metric_def` passes `{}` as usage) |
| `explain`, `why`, `challenge`, `chat`, `reply`, `calendar`, `schema`, `lineage`, `quality`, `sql_turn` | text replies from facts (SQL of the previous turn, drill-down queries, catalog, lineage) | prev → answer | explain: template or L; why: metric queries + L `why_summary`; challenge: probes + L; chat/reply: L; others 0 L | explain 68 / 6,722 (template / LLM); why 2,266 p50, 8,175 p90; lineage 211 | 18 / 32 / 5 / … runs | `why` and `quality`/`sql` can fall back to the data pipeline (after_engineer) |

### 2.3 Graph: data path before retrieval

| Node | Purpose | State in → out | Calls | Latency | Fires / decides | Failure modes, overlap |
|---|---|---|---|---|---|---|
| `m0` | normalise (NFC/ASCII), Aho-Corasick lexicon, Vietnamese time grammar, value spotter, follow-up slot-delta, canonical cache key; then reading reshapes time, `timeparse.understand_time`, `_stale_relative`, `_basis_period`, compare period | question, turn_memory, standalone → time_ctx, lexicon_hits, value_mentions, followup, canonical, qvec | D (lexicon), E (qvec), J (via cues), **L** `parse_time` (unknown phrases), **L** `rewrite_followup` (rare), J `jev_parse` | qa p50 96, p90 308; time step p50 158, p90 5,334 | time LLM 12/29 time steps; learned phrases 12; follow-up mode: slot_delta 106, standalone 9, LLM rewrite 1/893 | time is mutated in **8 places** (M0 rules, reading reshape, timeparse, stale ask-back, basis period, compare add, M6 re-anchor, M12 re-anchor); `_stale_relative` asks back on Olist for every relative period (data ends 2018, > 45 days before today) — a designed clarification that the brief counts as a false refusal ("doanh thu các tháng trong năm qua như nào" → "chưa rõ mốc thời gian"); typo'd event names go to LLM and are asked back when unsure |
| `m1` | answer cache: exact (sha256), semantic (pgvector ≥ 0.94 + parameter signature + confirm L/R), negative 5 min | canonical → cache hit | D, E, (L confirm) | qa p50 286, p90 791 | exact 64 hits / 154 lookups, **semantic 0 hits** | placed after T1 + J#2 + M0, so a hit still costs the whole understanding: cached runs p50 3.2 s graph-only in qa, 1.4 s end-to-end in the trace |
| `clarify_time`, `clarify_followup`, `clarify_measure`, `cached` | ask-back / cached answers | → refusal with buttons | 0 | 0 | refused/clarify 116 runs | `clarify_measure` uses `MEASURE_RE`, a regex over the text |
| `m2` | intent: years outside the data → out of scope, metadata → definition, threshold → ad-hoc, else metric | lexicon_hits, time → intent | 0 (J via `asks_threshold`) | p50 0.1 | rules only; the LLM call that used to be here was removed | `"sql": "refuse"` branch of `after_m2` is unreachable (route() never returns "sql"); threshold falls back to a regex |
| `m3` | metric: forced id → inherited → reading metric → lexicon → top-5 cross-encoder (+ J pick) → zone; compile SQL from the definition with allowlisted filters (value linking runs here for filters) | → metric_match, sql (metric path) or route rag + domains | R (5 metric cards, 220 chars), J pick, D (metric search), `plan.link_values` (R + J for ambiguous columns) | qa p50 726, p90 2,857; own 30–80 when the reading decides, 720–1,460 with the cross-encoder; 9.5 s in a cold process (cross-encoder loaded synchronously inside `decision.choose`) | adapter: reading 233, cross-encoder 211, JEV 6; route compile 380, rag 70 | three deciders for the same metric (J#2 `metric`, lexicon, cross-encoder→J); a filter outside the allowlist sends simple questions to ad-hoc ("số đơn đã giao tháng 5/2018" → `order_status` not allowlisted → M10, Yellow) |
| `refuse`, `definition`, `clarify_metric` | | | 0 | 0 | definition 2 | – |

### 2.4 Graph: ad-hoc retrieval and SQL generation

| Node | Purpose | Calls | Latency | Fires / decides | Failure modes, overlap |
|---|---|---|---|---|---|
| domain pick (in `m3`) | keep ≤ 2 business domains when > 3 exist | R over domain names | – (db 2 only) | – | on Olist (2 domains) never filters |
| `m5_branch` ×10 | keyword and vector search on 5 card indexes (table, column, metric, join, value) | D each (tsvector+trigram, HNSW) | 70–120 each, parallel (wall ~200–300) | always on ad-hoc | 10 Send branches + 10 pooled connections for 5 indexes; RRF needs only ranks |
| `m9a` | verified examples (Green, approved) + definitions of the 3 nearest metrics | 2×D | p50 230 | 2 examples in 55/79 runs, 0 in 24 | – |
| `m5_merge` | RRF + trust, 1-hop expansion from the top 3 tables, cross-encoder rerank of the top 6 when scores are close (budget 1.5 s) | R | qa p50 1,512, p90 4,669 (older); own 0.3 (rerank skipped or cached) | reranked 54/70 | the rerank budget (1.5 s) is spent on most ad-hoc questions |
| `m6` | link schema: keep/backup tables, 12 columns per table, token budget; preloads entity tables (reading `entity`), JEV source table, previous turn's tables, people tables, parent dims, concept path; re-anchor relative period to the source table; drop stale aggregates | D (latest dates) | p50 46 | preload in 11/70 | 6 different preload rules; several use table-name regexes on the **catalog** (allowed) |
| `m7` | Steiner tree over FK graph (weights from slice/trust), fan-out and chasm detection, CTE template, multi-key pair choice (R + J) | R/J rarely | p50 1.4 | fan-out flagged 37/79, chasm 6/79 | cheap; V05 in the verifier catches fan-out afterwards anyway |
| `m8` | value mention → (column, value); ambiguous column by R + J; PII → `:pN` | R/J | p50 0 | links in 15/79 | the PII-to-parameter part is a guardrail |
| `m9b` | AST skeleton + MMR over example candidates | – | p50 44 | – | – |
| `m10` | prompt assembly (prefix-cache friendly) + LLM structured SQL; "missing data" widening (≤ 2), empty-SQL retry | **L** `generate_sql` / `fix_sql` (fast, then strong on round 2) | qa p50 2,565, p90 7,898; fix p50 4,123, p90 8,912; own 2.1–4.7 s | 63 + 24 fix calls | widening 2 runs; the prompt is ~3.3–3.9k tokens |
| `clarify_context` | no table found | 0 | 0 | – | – |

### 2.5 Graph: verification, execution, answer

| Node | Purpose | Calls | Latency | Fires / decides | Failure modes, overlap |
|---|---|---|---|---|---|
| `m11` | guard + lineage fingerprint + 12 rules; for LLM SQL also Q01–Q07 question checks, basis checks (follow-up keeps filters), snapshot check; repair routing (rule / missing / logic), no-progress and budget stop | 0 | p50 25, p90 99 | next: green 378, yellow 57, rule fix 23, M11.4 9, red 6, logic 4 | deterministic, explains every finding — keep; Q01 (entity) and Q04 (threshold) fall back to regexes over the question when JEV is unsure (`TARGETS`, `THRESH_ASK`) |
| `rulefix` | AST rule fix of a red **compiled** metric SQL (required filters, one row per order) | 0 | p50 3.8 | 23 runs | a compiled SQL should not be red; 23 cases mean the compiler and the verifier disagree on some definitions — fix the compiler, then the node is dead |
| M11.4 (`m6` with repair) | reload backup / target tables after V01/Q01/Q02 | 0 | p50 0.3 | 9 runs | – |
| `held` | red after 2 rounds and not executable, or privacy red | 0 | 0 | 4 runs | – |
| `m12` | EXPLAIN gate (cost, unfiltered seq scan, cartesian), execute as `lvda_reader` (+ reference query in parallel for metric path), compare-period query, freshness; post-execution checks: duplicate groups (E02), opaque ids (E03), coverage/empty (E01), heavy SQL (E04) → rewrite | D ×2–3 | qa p50 155, p90 377 | reference query **ran 21 times** in 435 answered metric runs (405 = same SQL, skipped), **1 mismatch**; rewrites: E01 10, E02–E04 0 | the reference SQL is produced by the same builder as the compiled SQL, so it can only disagree through `extra_filters`; E01 is the only rewrite seen |
| `m13` | answer template (metric) or ad-hoc text from rows, distribution view, focus rows, assumptions (≈ 20 sources), numeric guard | (L challenge when the result equals the previous turn's) | p50 0.3 | numeric guard fallbacks: rare | `FOCUS_ASK`, `RELATIVE_WORDS`, `REL_ASCII` regexes as JEV fallbacks; the guard is a must-keep |
| `m14` | turn memory for the next turn, outbox (cache store, metric-skill drafts) | D (async) | 0 | – | – |
| `_to_run` + charts | default chart (0 L); `charts_pending` → UI calls `/runs/{id}/charts` → **L** `pick_chart` | L off the critical path | – | – | – |

## 3. Latency waterfalls (own runs, warm process, today's code)

Offsets are from the start of `answer_question`. Spans that run in the background are marked ∥.

### 3.1 Metric path, first turn — "giá trị đơn trung bình tháng 6/2018" (1,634 ms, 0 LLM)

| Start | Duration | Span |
|---:|---:|---|
| 30 | 29 | memory.cards |
| 60 | 624 | ∥ JEV #1 signals — **memory.resolve waits for it** (first turn, `scope` flag) |
| 568 | 722 | ∥ JEV #2 reading (started after the 4 candidate searches) |
| 684 | 60 | multi.split (M0 parse #1) |
| 744 | 448 | T1 (rules, exemplar, then waits for JEV #2 to finish) |
| 1,192 | 30 | M0 (parse #2) |
| 1,222 | 32 | M3 (reading names the metric; compile) |
| 1,254 | 23 | M11 |
| 1,277 | 135 | M12 (EXPLAIN + run) |
| 1,412 | ~220 | M13, M14, persist, save_analysis |

Critical path: JEV #1 → JEV #2 tail → M12. About 1.0 s of 1.6 s is waiting for the two JEV calls. With a value filter
whose column is ambiguous ("… ở bang RJ"), M3 adds a cross-encoder choice and a JEV "pick" call: 2.8 s.

### 3.2 Ad-hoc RAG path — "điểm đánh giá trung bình của đơn giao trễ so với đơn giao đúng hạn năm 2018" (7,310 ms, 1 LLM)

| Start | Duration | Span |
|---:|---:|---|
| 65 | 602 | JEV #1 (memory.resolve waits) |
| 597 | 618 | ∥ JEV #2 |
| 668 | 77 | multi.split |
| 745 | 381 | T1 (waits for JEV #2) |
| 1,126 | 26 | M0 |
| 1,152 | 789 | **M3: cross-encoder over 5 metric cards → none → route rag** |
| 1,941 | ~200 | M5 ×10 ∥ M9a (187) |
| 2,141 | 23 | merge (no rerank), M6, M7, M8, M9b (23) |
| 2,331 | **4,659** | **M10 generate_sql** (gemini-3.1-flash-lite, 3.9k tokens) |
| 6,990 | 125 | M11, M12 |
| 7,115 | ~195 | M13, persist |

The other ad-hoc question took 6.8 s (M3 1.46 s including a 563 ms JEV pick; M10 3.4 s) and the "text" question that
routed ad-hoc 4.1 s (M10 2.1 s). Historical ad-hoc in `qa_runs`: p50 15.8 s, p90 33.2 s, p95 38.7 s graph-only, 1.86 LLM
calls per turn (repairs: `fix_sql` p50 4.1 s each).

### 3.3 Follow-up — "còn năm 2018 thì sao" after "doanh thu gộp năm 2017 theo tháng" (4,038 ms, 1 LLM)

| Start | Duration | Span |
|---:|---:|---|
| 72 | 567 | JEV #1 (relation) |
| 559 | 648 | ∥ JEV #2 (prefetched on the typed text) |
| 740 | **2,555** | **LLM resolve_reference** (memory) |
| 3,295 | 54 | multi.split |
| 3,349 | 650 | graph: T1 129 (JEV label), M0 82, M3 34, M12 128 |

Other follow-ups: 3.2 s (LLM 1.6 s), and 10.0 s in the first process (the first model did not answer within the 6 s hedge,
the second answered in 2.3 s). The memory LLM call is the whole difference between a first turn and a follow-up.

### 3.4 Text reply — "con số này tính như thế nào" after an ad-hoc answer

| Run | Total | What happened |
|---|---:|---|
| process 1 | 5,954 | memory LLM: 503 on gemini-3.5-flash-lite (1.1 s), then gemini-3-flash-preview 3.7 s → relation `about_result`, no standalone → T1 `explain` template (1 ms) |
| process 2 | 9,792 | memory LLM (1.2 s) → `about_result` **with** a standalone rewrite → the pipeline ran it as a new ad-hoc question (JEV #1 again 567 ms, JEV #2 again, M10 1.75 s, M11 red, `fix_sql` 3.1 s) → result identical to the previous turn → M13 `challenge_answer` LLM 1.3 s |

Same question, same previous turn, 3× the latency and 3 LLM calls instead of 0 in the graph, because one LLM output field
(`standalone`) varied and three other deciders (JEV relation/kind, T1 label, M13 "same result" check) then took the turn
down a different path. Definition question ("chỉ số giá trị đơn trung bình được định nghĩa ra sao"): 1.1–1.3 s (JEV #1
0.6 s + T1 rule route + YAML card). Why follow-up: 3.1 s (JEV pick 0.56 s + `why_summary` LLM 1.27 s).

### 3.5 Where the budget goes (p50 ≤ 5 s, p95 ≤ 10 s)

| Path | Today p50 (own) | Main cost on the critical path | Meets p50? | p95 risk |
|---|---:|---|---|---|
| metric, first turn | 1.6–1.9 s (2.8 with value choice) | 2 JEV calls ~1.0–1.3 s | yes | cold models (9.5 s), JEV tail |
| metric, follow-up | 3.2–4.0 s | memory LLM 1.6–2.6 s | yes | LLM tail + hedge → 10 s |
| ad-hoc RAG | 6.8–7.3 s (qa 15.8 s) | M10 2–4.7 s, M3 cross-encoder 0.8–1.5 s, JEV ×2–3, repairs 3–4 s each | **no** | repairs and LLM tail → 30 s+ |
| text reply | 1.1–6 s (9.8 s on a path flip) | memory LLM, text LLM | mostly | path flips |

## 4. Overlaps and duplicated work

1. **One decision, many deciders.** "Is this turn about the previous result, and how?" is decided by the memory LLM
   (`relation`, 9 labels), JEV #1 (`relation`, the same 9 labels, plus `kind=about_answer|either|causal`, `about`), T1
   (exemplar → JEV #2 `label` → LLM `classify`), memory's `turn_hint`, `turn.correction` (regex `CORRECTION`),
   `resultops.detect` (regexes + JEV `ask`), `replies.either` (regex) and M13's "same result as before" check. Their
   disagreements produce the path flips of 3.4.
2. **Metric identity** is decided by JEV #2 `metric`, the Aho-Corasick lexicon, the cross-encoder over 5 cards with a
   JEV escalation, and (for multi-metric questions) by `multi.split`. **Dimension**: JEV #2 `dimension`, lexicon,
   `dim_from_reading`, reading `entity`. **Time**: 8 places mutate `time_ctx` (2.3).
3. **Two JEV requests per turn on the same text** (signals and reading), each re-sending the question and the previous
   turn; JEV #1 is re-sent when memory rewrites the question. JEV accepts many questions per request, so these could be
   one request; the reading prompt carries ~11.6k tokens of option lists (40 tables, 16 columns, metric book, concept
   values) whether or not the turn needs them.
4. **The question is parsed by M0 three times per turn**: `memory.candidates` → `m0.analyze`, `multi.split` →
   `m0.analyze`, `n_m0` → `m0.analyze` (and a 4th time on the rewritten text), plus `guards.relative_meaning`. 30–250 ms
   each.
5. **Embedding computed repeatedly**: `n_m0` (rewritten question), `n_m1` (canonical), T1 exemplar scores, reading
   candidates, memory candidates; the in-process cache absorbs some.
6. **Cache after understanding.** M1 runs after T1, JEV #2 and M0, so an exact hit saves only retrieval/SQL; the
   semantic tier (embedding + pgvector + confirm) never hit in 154 lookups.
7. **Reference query vs. compiled SQL.** M12 re-runs the metric through the same builder; 93 % of the time the two SQLs
   are identical and the query is skipped; 1 mismatch in 435 runs.
8. **Value linking runs twice on the metric path** (inside M3 for filters, again in M8 only on ad-hoc) and both call the
   cross-encoder + JEV for ambiguous columns.

## 5. Dead, rare or misleading paths

| Path | Evidence | Note |
|---|---|---|
| M1 semantic tier | 0 hits / 154 lookups | candidate for removal |
| M0.5 LLM rewriter (`rewrite_followup`) | 1 / 893 runs | superseded by memory's standalone |
| `multi.split` | 9 / 893 runs, but 50–250 ms on every turn | fold into understanding |
| M12 reference query | ran 21 / 435, 1 mismatch | keep as an offline check |
| M12 rewrites E02–E04 | 0 in the data (E01: 10) | keep E04 (safety), measure the rest |
| `rulefix` | 23 runs on compiled SQL | symptom of a compiler/verifier mismatch |
| M10 widening, M11.4 | 2 and 9 runs | measure |
| `after_m2` → `"sql": "refuse"` | unreachable | delete |
| `config.MAX_AGENT_STEPS`, `MAX_TOKENS_PER_QUESTION` | only shown in settings, never enforced | – |
| `metric_def` "(0 LLM)" label | calls `metric_def_answer` LLM, not counted | fix the counter |
| trace.jsonl | no `database_id` (26 / 137 rows unattributable) | add it |
| `usage.latency_ms` | graph-only | report end-to-end |
| learning writes (`app.turn_examples`, `app.time_phrases`) | 292 + 13 rows, written during the test suite too (one real LLM `classify` call in `test_graph_followup_slot_delta`) | turns evaluation items into exemplars; switch `learning` |
| in-process memo (`decision._cache`, `understand._spec`, rerank cache, chart cache) | repeated questions reuse JEV/LLM/cross-encoder decisions in the same process | 3 runs per item in one process are not independent; switch `memo` |

## 6. What this audit could not measure

- Database 2: the Docker engine stopped answering at 18:00 (HTTP 500 from Docker Desktop), so the planned timing runs on
  "Bán lẻ đa kênh" could not be made; `qa_runs` has 4 runs for it. From code: db 2 has no hand-built metrics for the
  dimension compiler (`is_catalog_only`), so every dimensioned question goes ad-hoc, the domain pick and the reading's
  40-table option list matter more, and M3's lexicon is empty of metric names unless metrics are added.
- Quality effect of each layer: that is what the ablation runs (`ablation.md`) on the eval v2 dev sets are for.

## 7. Ranked simplification candidates

Ranked by expected latency/complexity gain over expected quality risk. "Switch" names the ablation that tests it.

| # | Candidate | Gain | Quality risk | Switch |
|---|---|---|---|---|
| 1 | Drop the M1 semantic tier | small latency, less code | very low (0 hits) | `cache_semantic` |
| 2 | Drop the M12 reference query on the metric path (keep as offline regression test) | 1 query, less code | low (1 mismatch / 435) | `reconcile` |
| 3 | Stop `memory.resolve` from blocking a first turn on the JEV `scope` flag (ask it inside the one understanding call) | ~0.6 s on every first turn | low–medium (constraints set in a first turn) | `jev_cues` |
| 4 | Merge JEV #1 + JEV #2 + memory relation + T1 label into **one** structured understanding call with a closed schema (proposal V1) | 1.0–1.3 s per turn, removes 4–6 duplicated deciders and ~25 keyword fallbacks | medium–high (≥ 25 consumers) | `jev_cues`, `jev_reading`, `t1_exemplars`, `t1_rules` |
| 5 | Parse M0 once per turn; drop `multi.split` as a separate pass (multi-metric list becomes an output of understanding) | 0.1–0.4 s per turn | low (1 % of turns) | `multi_split` |
| 6 | Drop the M0.5 LLM rewriter and slot-delta once memory returns a structured delta (memory audit 2.2) | code | low / medium | `followup_rewrite_llm`, `memory_llm` |
| 7 | Replace the T1 keyword pre-routes by labels of the understanding call | removes keyword rules (27 % of T1 decisions) | medium (result ops and definitions are fast and grounded today) | `t1_rules` |
| 8 | One hybrid M5 query instead of 10 branches | ~0.1–0.2 s, 9 fewer connections | low | `m5_parallel` |
| 9 | Drop the cross-encoder metric choice when understanding returns a metric id from the closed list | 0.7–1.5 s on ad-hoc, 9.5 s cold | medium | `metric_choice` |
| 10 | Make the compiled SQL green by construction (fix the 23 rule-fix cases in `metric_sql`) | removes `rulefix` | low | `rule_fix` |
| 11 | Reconsider rerank (CPU cross-encoder, 1.5 s budget, fires 54/70) | up to 1.5 s on ad-hoc | medium (schema-linking recall) | `rerank` |
| 12 | Keep M7, M8, M11, EXPLAIN gate, numeric guard, PII parameters: cheap (≤ 5 ms) and they prevent silent wrong numbers | – | removing them is high risk | `steiner`, `value_linking` measure, not to remove |
| 13 | Disable learning and memo during evaluation; decide separately whether production should learn exemplars | eval validity | none for eval | `learning`, `memo` (`@eval_hygiene`) |
| 14 | Fix observability: end-to-end latency in `qa_runs`, `database_id` in the trace, count every LLM call, record the losing hedged call | – | none | – |
