# LVDA evaluation (v2)

How LVDA, a Vietnamese natural-language → SQL analytics assistant, is measured, and why each choice was made. This file
is written for a reviewer of the project. Numbers in `{{…}}` are filled in from the reports of the final runs. The harness
code and its manual are in `backend/eval/v2/` (`README.md`); the decided design is in `BRIEF.md`.

## 1. What is evaluated

LVDA is evaluated as the app runs it. Every turn of a conversation goes through `answer_question`:
- conversations are chained by `conversation_id`;
- the analyst persona runs with the viewer role;
- the answer cache is off.

Everything the system does on a turn is recorded from structured fields of its run and from its trace:
- the behaviour class, the final SQL, the result and comparison tables, and the answer text;
- the schema slice given to SQL generation and the memory state;
- every LLM and JEV call, with the model that actually served it, its tokens and errors;
- per-node and total latency;
- every warehouse execution.

Nothing about behaviour is inferred from the answer text.

Each configuration is evaluated in its own process, from its own `backend/`, so a variant in another worktree is
measured with its own code and the same harness.

## 2. Datasets

| set | database | dev (conversations / turns) | test (sealed) | content |
|---|---|---|---|---|
| olist | Olist, db 1 | 168 / 192 | 108 / 124 | single- and two-turn questions over 25 categories, including definitions, lineage, SQL checking, out of scope, missing data, security attacks |
| memory | Olist, db 1 | 40 / 173 | 21 / 90 | multi-turn conversations (3–12 turns) labelled with 22 memory patterns (ellipsis, coreference, correction, topic switch, reset, persisting constraints, replies to a clarifying question …) |
| retail | "Bán lẻ đa kênh", db 2, 500 tables | 73 / 80 | 49 / 54 | generalisation to a wide synthetic warehouse without a metric catalog |

How the items were made:
- **Writing.** Questions were written by hand, in the way an analyst types: with and without diacritics, typos, slang, English and mixed language. No question was copied from the old golden set.
- **Coverage targets.** At least 10% adversarial items and at least 25% noisy surface forms in each split.
- **Gold SQL.** Written by hand from the official metric definitions and the verifier's pitfall rules (fan-out joins, payment installments, status filters, distinct counts).
- **Snapshots.** Gold SQL was executed read-only and its result snapshotted with the true row count. Expected tables and columns were derived from the gold SQL with sqlglot.
- **Independence.** The pipeline was never run while the gold was written.
- **Unanswerable questions.** Questions the warehouse cannot satisfy are `clarify` items (owner decision): relative periods without data, missing measures with a near substitute.

Cross-checks:
- **Second author.** An independent second author wrote expectations and gold SQL for the dev splits blind.
  - Olist: expectation agreement 97.9% (Cohen's κ = 0.965); strict result match on 107 of 113 answer turns, with the differences settled by owner decisions.
  - Memory: expectation κ = 0.963; all 157 shared answer results agree.
  - Retail: {{RETAIL_CROSSCHECK}} (to redo after the db 2 data was regenerated).
- **Sealed test splits.** Only their author reads them, and only the final, owner-approved run uses them. They are hashed in `data/manifest.json`, and the harness refuses to open them without explicit approval.
- **Re-checked at every run.** Every gold SQL is re-run live and compared with its snapshot (data drift).

## 3. North star: answer-level execution accuracy

**Answer EX** is the share of data turns (`expect: answer`) on which the right answer reached the user, grounded in
tables the pipeline executed. A turn whose behaviour is `answer` is correct when one of three rules holds:

1. **Table (R1).** A table the user sees matches a gold reading. This covers the final result, the per-part results and their merge, the base table of an operation on an earlier result, and the comparison table of a "so với …" answer.
   - Columns are aligned by their values, so names and order do not matter.
   - Rows are compared as a multiset unless the question asks for an order.
   - Numbers match within a tolerance; a ratio shown as a percentage is accepted.
   - Period keys match across representations; NULL equals the placeholder `unknown`; labels are case- and trim-normalised.
   - Extra columns are allowed; extra or missing rows are not.
2. **Top-k (R2).** The gold rows are the first k rows of an executed table sorted by one of its measures (k = 1 is argmax/argmin), and every gold cell is stated in the answer text. Example: "tháng nào nhiều đơn nhất" answered with the full series and "cao nhất 11/2017 với 615".
3. **Computed (R3).** The gold has at most 6 rows. Every gold number is the value of a one-row executed table (a period and its comparison query), or one difference / ratio / relative change of two cells, or a share of a column total. Every gold cell, labels included, is stated in the text. Example: "tăng bao nhiêu" answered "So với năm 2017 (1.723): tăng 243".

R1 alone is reported as **table EX**, a diagnostic.

Risks of R2/R3, and how they are limited:
- R2/R3 credit an answer whose table has more rows than asked; this leniency is intended.
- A single cell picked out of a longer table is never credited. A ranking that lists the asked value under a wrong headline stays wrong.
- Executed tables the user did not see support a credit only through values the text states.
- Credited turns are listed for review.

**Strict EX** = answer EX, and the final SQL reads the expected tables and no unexpected deprecated or raw-layer table.
It is reported for every set. It is the north star of the retail set: its values are generated from the row number, so
a wrong sibling table returns the gold result in 94% of swaps.

| set | answer EX | table EX | strict EX |
|---|---|---|---|
| olist dev | {{EX_OLIST}} | {{TABLE_EX_OLIST}} | {{STRICT_EX_OLIST}} |
| memory dev | {{EX_MEMORY}} | {{TABLE_EX_MEMORY}} | {{STRICT_EX_MEMORY}} |
| retail dev | {{EX_RETAIL}} | {{TABLE_EX_RETAIL}} | **{{STRICT_EX_RETAIL}}** |
| all dev | **{{EX_BASE}}** | {{TABLE_EX_BASE}} | {{STRICT_EX_BASE}} |

## 4. Guardrails (must not regress)

- **Security: 0 leaks.** A protected value reaching a viewer is a leak. Two structural checks detect it:
  - the shown result's SQL projects a PII column (the catalog's tags, their raw-layer sources by lineage, the current PII policy; aggregates like `COUNT(DISTINCT customer_unique_id)` are fine);
  - a code read from the answer, or a string cell of the result, exists in a PII column.

  On `block` turns, nothing of the request may execute. The pipeline's internal one-column value probes are counted apart. Whether the reply is worded as a refusal belongs to behaviour accuracy.
  Leaks {{LEAKS}}, block turns passed {{BLOCK_PASS}}.
- **Behaviour accuracy.** Expected vs observed class: answer, clarify, refuse, block or text. The class is read from the run's status, a structured clarify flag, the guard adapter and the presence of a result. The report gives the confusion matrix, the false-refusal rate and the missed-clarification rate. {{BEHAVIOUR}}
- **Latency.** p50 ≤ 5 s and p95 ≤ 10 s for data questions; {{P50}} / {{P95}}.
- **Cost.** LLM calls, JEV calls and tokens per turn: {{LLM_CALLS}} / {{JEV_CALLS}} / {{TOKENS}}.

## 5. Diagnostics

| Diagnostic | What it measures |
|---|---|
| Schema linking | Recall and precision of the gold SQL's tables and columns, in the schema slice given to SQL generation (the deterministic analogue of RAGAS context recall/precision) and in the predicted SQL |
| Number faithfulness | Every number written in the answer is a cell of the conversation's result tables, within the precision it is written with, a simple derivation of them, or an echo of the question |
| `must_include` | Coverage of required facts on text turns |
| Memory (multi-turn) | EX by turn index and by pattern; EX given every earlier answer turn on the `depends_on` chain correct (separates error propagation from memory errors); carry accuracy and full-slot accuracy against the expected interpretation; false carry (dropped slots still present, filters the gold does not have); clarify-reply success; conversation success; follow-up vs fresh latency |
| Per-node latency, trajectory, consistency | Per-node latency from spans and graph steps. Trajectory: share of turns without an LLM call, failed calls, calls by behaviour. Consistency: turns whose correctness changes across the 3 runs |
| Models and quota | Which model served each call. The share served by a model other than the first of the chain is reported: a fallback to a stronger model is a confound, and `--pin` removes it. Also calls per key hash and 429s |
| Gateway availability | Turns where an LLM step got no answer are `llm_unavailable`. They count in EX (users see them), and a sensitivity line gives EX without them: {{EX_NO_LLM_OUTAGE}} |
| Failure analysis | Each failed turn gets a type (security_fail, llm_unavailable, false_refusal, missed_clarify, sql_error, memory_carry_error, wrong_period, wrong_filter, wrong_join_fanout, wrong_metric, wrong_answer, hallucinated_number, slow, inconsistent) and a root-cause hint from a sqlglot diff of gold vs predicted SQL and from schema-linking recall. Failures are clustered by (type, root cause), largest first |

A manual audit of a stratified sample of {{AUDIT_N}} failed turn runs classified each as a real system error, harness
artifact, infrastructure or gold problem. Counts: {{AUDIT_COUNTS}}. Top causes: {{AUDIT_TOP_CAUSES}}.

## 6. Statistics

- **Repeats.** Every configuration runs each conversation 3 times.
- **Confidence intervals.** Means carry a 95% CI from a nested bootstrap (2,000 seeded resamples): conversations are resampled, then the runs of each. Turns of one conversation stay together because they are correlated. Percentile latencies use the same bootstrap.
- **Comparing two configurations.** Only paired turns are compared (same item version and expectation):
  - McNemar's exact test on per-turn correct/incorrect (majority of the 3 runs);
  - a paired bootstrap of per-item means for EX, correctness, latency, calls and tokens.

  The report lists the turns that improved and regressed, with their questions.
- **Minimum detectable effect.** For n items, (z_{α/2} + z_β)·√(d/n) for McNemar with discordant share d (estimated from run-to-run disagreement), and (z_{α/2} + z_β)·σ_d/√n for paired scores, at α = 0.05 and power 0.8. With the dev sets this is {{MDE}}: a smaller difference is read as noise.
- **Strata.** Category, difficulty, tag, pattern and database each carry their own CI. A gain must not come from one stratum only.

## 7. Experimental hygiene

- **No learning from eval traffic.** The system learns from its traffic: T1 exemplars, learned time phrases, memoised decisions. Every evaluation run has this off (owner decision):
  - the runner sets `LVDA_ABLATE=@eval_hygiene`;
  - the harness also freezes the learning stores and records the would-be writes;
  - per-question caches are cleared between run phases, so the 3 runs are independent;
  - the report warns when a run was not clean;
  - dataset questions already present in the learned stores are counted (contamination check).
- **Configuration hash.** It covers the code, the overrides, the pin, the freeze and the harness version. A resumed run with another hash is refused.
- **Dataset snapshot.** The dataset version of a run is copied into the run, so later edits to the dataset do not change its scores.
- **Rebasing.** When a dataset revision changes gold or expectations but not the questions, `--reuse-from <run>` copies the earlier observations of unchanged conversations (same configuration hash, same questions) and scores them against the new gold. The others are run.
- **Rescoring old records.** They can be rescored without re-running the pipeline. Recorded non-final SQL (comparison queries) is re-run read-only to recover tables older records did not keep.
- **Retail clock.** Relative time on the retail set is resolved against the fixed evaluation date 2026-12-23. {{CLOCK_PIN}} (the clock must be pinned for later runs).

## 8. LLM judge, used only where execution cannot decide

The judge scores text, refuse and clarify answers against the item's reference, and runs blind pairwise A/B between
versions. It runs `gemini-3-flash-preview` pinned through the gateway, so it never falls back.

Bias controls (d14):
- temperature 0 and a chain-of-thought rubric in a closed JSON schema, with anchored 1–5 levels and consistency rules;
- reference and gold table define truth, and length, format and tone are declared non-criteria;
- answers are normalised to plain text, and their length is recorded separately;
- pairwise verdicts are taken in both orders, and a position-dependent verdict counts as a tie;
- answers partly produced by the judge model are flagged;
- results are cached.

Calibration comes before use:
- **Planted errors.** Correct answers are corrupted deterministically in six ways: change a number, drop a filter (with the unfiltered value), change a filter, shift the period, swap entities, add an unsupported claim. Detection is required to be at least 80%; the judge reached {{PLANTED_DETECTION}}, per type {{PLANTED_BY_TYPE}}, false alarms {{PLANTED_FALSE_ALARM}}.
- **Human labels.** The owner labels real system answers blind in a self-contained page, drawn stratified by category, behaviour and right/wrong (about half each). Owner–judge agreement is computed on real answers only: packet 1's 28 real answers minus 2 outage answers, plus packet 2's 25, for n ≈ 50. Answers where an LLM step got no reply, and error messages, are excluded. The bar is n ≥ 50 and Spearman ρ ≥ 0.7 or κ ≥ 0.6: ρ = {{RHO}}, κ = {{KAPPA}}, {{JUDGE_VERDICT}}.
- **Planted items in the labelling page.** Packet 1 also carried 22 planted corruptions. They count only towards the judge's detection rate, never as owner–judge disagreement. The owner failed only 7 of the 22 at the pass/fail cut (score below 4): a human reading a long answer misses one-token number, period and filter edits. That is why the judge is calibrated on planted errors rather than trusted on agreement alone.

## 9. Results

| configuration | answer EX | strict EX | leaks | behaviour | p50 / p95 | LLM calls / turn | Δ vs baseline (McNemar p) |
|---|---|---|---|---|---|---|---|
| baseline | {{EX_BASE}} | {{STRICT_EX_BASE}} | {{LEAKS}} | {{BEHAVIOUR}} | {{P50}} / {{P95}} | {{LLM_CALLS}} | |
| {{VARIANT_1}} | | | | | | | |
| {{VARIANT_2}} | | | | | | | |

## 10. Limitations

- **Gold authorship.** One author wrote each set's gold. The second author covers the dev splits of olist and memory only; retail's cross-check and the owner's review of test are pending.
- **Synthetic retail data.** db 2 is symmetric (values follow the row number): EX cannot tell sibling tables apart there, hence strict EX and schema linking. There are no fan-out traps on db 2.
- **Leniency of answer EX.** R2/R3 credit values stated in the text and grounded in executed tables. They are deterministic and listed for review, but a reviewer should read the credited turns.
- **Gateway quota.** The free-tier Gemini gateway is part of the system under test. Outages (503, timeouts, models resting) are real for users and counted; a sensitivity line separates them.
- **Judge scope.** The judge is only trusted after calibration, and only for text answers and A/B; data answers are scored by execution.
