# ARCHITECTURE

## Components

```
Browser ──▶ web (React + Vite; nginx in Docker) ──/api──▶ FastAPI (lvda.main)
Claude Code / Cursor ──▶ mcp_server.py (stdio or HTTP :8021) ─┐
CLI `lvda verify` ─────────────────────────────────────────────┤
                                                                ▼
                      ┌──────────── lvda/ ────────────────────────────────────────────┐
                      │ llm.py              model interface: mock-large / mock-small, │
                      │                     OpenAI-compatible client, structured      │
                      │                     output + 1 retry, cache, cost, <data> tags│
                      │ agent/nlu.py        understand the question: metric, period,  │
                      │                     breakdown, top N, ambiguity, out of scope │
                      │ agent/retrieval.py  BM25 over tables, columns, metrics,       │
                      │                     verified queries                          │
                      │ agent/mock_llm.py   mock SQL writer with injected mistakes    │
                      │ agent/answer.py     answer wording + number guard             │
                      │ agent/pipeline.py   understand → retrieve → write → verify →  │
                      │                     fix (≤2) → execute → reconcile → compose  │
                      │ verifier/guard.py   one SELECT/WITH, banned functions/schemas │
                      │ verifier/fingerprint.py  lineage fingerprint (sqlglot)        │
                      │ verifier/rules.py   rules V01–V12 + notes I01–I06             │
                      │ catalog.py          Postgres columns + schema.yml + column    │
                      │                     lineage (one hop and down to source);     │
                      │                     one catalog per database, crawled from    │
                      │                     pg_views and kept as a snapshot           │
                      │ explorer.py         Data tab: domains, ranked search, capped  │
                      │                     lineage neighbourhood, trust, impact      │
                      │ sources.py          external Postgres/MySQL (read-only role), │
                      │                     incremental sync by cursor column into    │
                      │                     src_<id>, run history, scheduler thread   │
                      │ metrics.py          metric store: YAML, versions, certify,    │
                      │                     export, MetricFlow import                 │
                      │ warehouse.py        reload mart, key checks, stale metrics    │
                      │ security.py         JWT, per-database roles, audit            │
                      │ evaluation.py       labelled SQL, benchmark, judge, reports   │
                      └───────────────────────────────────────────────────────────────┘
                                                                ▼
Postgres 16:  raw  (Olist schema, 9 tables; synthetic or loaded from the Kaggle CSVs)
              mart (stg_* views → fct/dim views, backend/warehouse/mart/*.sql)
              ent_raw / ent_stg / ent_mart (500-table synthetic warehouse, catalog only)
              app  (users, members, links, audit, metrics, runs, agent logs, evaluations, catalog snapshots,
                    sources, source_tables, sync_runs)
              src_<id> (copies of connected sources, one schema per synced database)
Role lvda_reader: SELECT on the warehouse schemas only, 10 s statement timeout, read-only transactions.
```

## Life of a question (RAG pipeline on LangGraph, `lvda/rag/`)

`POST /ask` runs `rag.graph.ask` (set `LVDA_ASK_ENGINE=legacy` for the old mock flow; the evaluation harness always
uses the old flow so its numbers stay comparable). Design: `LVDA_Kien_truc_RAG_Data_Warehouse_v2` (M0–M14).

```
M0 normalize/parse ─▶ M1 cache ──hit──▶ M14
                         │miss
                         ▼
                       M2 route ──out_of_scope/definition──▶ M14
                         ▼
                       M3 metric ──compile (0 LLM)──────────────────────────▶ M11
                         │rag / ad-hoc
          Send ×10 ┌─────┴──────┐
         M5 index×mode        M9a examples
                   └─────┬──────┘
                    M5 merge (RRF + rerank) ─▶ M6 slice ─┬─▶ M7 joins ─┐
                                                         ├─▶ M8 values ─┼─▶ M10 SQL ─▶ M11 verify
                                                         └─▶ M9b MMR  ─┘       ▲          │
                                         M11.4 corrective retrieval (V01) ─▶ M6 │  logic ──┘ (fast → strong)
                                                                     rule fix (metric path) ─▶ M11
                    M11 green/yellow ─▶ M12 EXPLAIN gate + run + reconcile ─▶ M13 answer ─▶ M14 outbox
                    M11 red after 2 rounds ─▶ held (review queue)
```

| Module | File | What runs |
|---|---|---|
| T1 | `rag/turn.py` | turn type before the data pipeline: `data` (→ M0–M14); text replies in `rag/replies.py`, where facts come from data and the LLM only phrases them (numbers and quotes not found in the facts make the reply fall back to the template): `explain` (facts from the previous run's SQL and metric definition; formula/source/period answered from a template with 0 LLM, "does it include X" answered by the LLM with verbatim quotes), `why` (drill-down built from the metric definition and run in parallel: period vs previous period, 12-month series, change per allowed dimension, partial-period detection; LLM summary), `chat` (canned for thanks/greetings/capabilities, LLM with system facts otherwise), `other` (fast LLM text reply). Cascade: rules → BGE-M3 exemplar similarity (min sim + margin to the second label; `data` also accepted with a lexicon hit) → DecisionPort.classify (JEV → fast LLM). High-confidence JEV/LLM decisions are stored in `app.turn_examples` and become exemplars. Text replies keep the previous turn's memory |
| M0 | `rag/m0.py` | NFC/ASCII dual stream (equal length), Aho-Corasick longest-span scan over metric aliases, dimensions, closed values; Vietnamese temporal grammar (grain + offset + to-date + YoY/PoP, anchored at the warehouse's latest data date); MinHash-LSH value spotter + PII regex; follow-up resolver (slot-delta, or LLM standalone rewrite); canonical form for the cache key |
| M1 | `rag/m1_cache.py` | exact tier on sha256(canonical, db, metric_ver, catalog_ver, sync_mark, perm group); semantic tier on pgvector HNSW ≥ 0.94 with parameter-signature check before DecisionPort; negative cache 5 min; jittered TTL; red/held never cached |
| M2/M3 | `rag/m2_m3.py` | rules only (years outside the data, metadata, threshold from JEV), no LLM call; T1 has already sent non-data turns elsewhere; top-5 metrics (lexicon + hybrid search on skill tier 1) → cross-encoder choose with a "none" option and three zones; tier-2 load, allowlisted dimensions/filters, deterministic compile. Skills exported to `metrics/skills/<id>/` |
| M4 | `rag/index.py` | `app.rag_cards`: table, column (enriched with approved descriptions + lineage), metric, join, value, example cards; tsvector + trigram + BGE-M3 vector; re-embeds only cards whose signature changed |
| M5/M6/M9 | `rag/retrieve.py` | permission trimming in SQL, domain pick, keyword+vector per index in parallel, RRF + static trust, 1-hop expansion, ONNX rerank; keep/backup tables, 8–12 columns, token budget; verified examples + nearest metric definitions, AST skeleton + MMR |
| M7/M8 | `rag/plan.py` | context-weighted Steiner tree (networkx), fan-out and chasm trap detection with CTE template; value → column linking with DecisionPort for ambiguous columns, PII → `:pN` params |
| M10/M11 | `rag/generate.py`, `graph.py` | prefix-cache friendly prompt, Pydantic JSON, invented-table and param checks; 12-rule verifier, repair ladder |
| M12/M13 | `rag/execute.py` | EXPLAIN (FORMAT JSON) 3 criteria, driver-side binding, main + reference in parallel, YoY/PoP comparison query, numeric guard, freshness |
| M14 | `rag/feedback.py` | `app.rag_outbox` processed by a background thread: cache writes, metric-skill drafts for yellow/red ad-hoc answers (`app.rag_suggestions`, engineer review) |
| Ports | `rag/gateway.py`, `rag/decision.py`, `rag/onnx_models.py` | ModelGateway (Groq → DeepSeek → …, key rotation, RPM/RPD, backoff, schema retry); DecisionPort (ONNX cross-encoder for closed-list choices, asking JEV when the cross-encoder is unsure; classification goes JEV → fast LLM → cross-encoder); EmbeddingPort (BGE-M3 ONNX INT8, adapter "none" falls back to FTS + trigram) |

Checkpoints: `langgraph-checkpoint-postgres` tables in the public schema, keyed by `thread_id` (stored in
`qa_runs.interpretation.thread_id`); the previous turn's `turn_memory` drives M0.5.
JEV (TypeSafe) is optional: engineers paste a TypeSafe key per database (`app.jev_keys`, Fernet-encrypted, checked with
`GET /v1/models` before saving). Calls follow the official API (https://docs.typesafe.ai/api): `POST
https://api.typesafe.ai/v1/systemone` with a `choice` question whose `criteria` are the labels; the answer's `confidence`
is the calibrated probability. The model is pinned (`LVDA_JEV_MODEL`, default `jev-1.14.0`) because `jev-latest` moves.
Not implemented from the design: LangSmith tracing (trace steps are stored on each run instead), blocking `interrupt()` (clarifying
questions are returned as a refused answer and resolved by the next turn on the same thread).

## Life of a question (legacy mock flow)

1. **Understand** (`nlu.interpret`): match a metric by name or synonym (diacritics-insensitive), period, breakdown,
   top N. When a phrase matches several metrics ("doanh thu") it returns `alternatives` the user can switch to.
   Questions about data the warehouse does not have are refused. A condition no metric definition carries
   ("sellers with more than 10 orders") makes the question `adhoc`: the model writes its own SQL, the verifier applies
   only the general rules (no definition to compare with, I03), the verdict is at most yellow and the answer goes to
   the review queue.
2. **Retrieve** (`retrieval.Index`): BM25 picks tables and verified example queries for the prompt.
3. **Write SQL** (`llm.LLM.structured("generate_sql")`): structured output `{sql, metric_id, assumptions}`, one retry on
   schema errors. Catalog content goes inside `<data>` tags and is never treated as instructions.
4. **Verify** (`verifier.verify`): guard → `fingerprint.analyze` (qualify + scope walk: measures, filters, joins,
   group by, time column, outputs, CTE grain) → 12 rules → per-database rule settings → verdict.
5. **Fix** (≤ 2 rounds, only when red): machine-readable findings go back to the model.
6. **Execute** as `lvda_reader`. Still red after two rounds → not executed, held and queued for review.
7. **Reconcile**: run the canonical SQL with the same filters and breakdown; a gap > 0.5% raises a warning and a review item.
8. **Compose** a Vietnamese answer from the result rows; `guard_numbers` rejects any number not in the rows.
9. **Persist** `qa_runs` + `qa_attempts` + trace steps (tokens, cost, retries, cache hits); `request_id` runs through
   every log line and can be looked up on the Evaluation page.

## Design decisions

| Decision | Why |
|---|---|
| Deterministic lineage checks instead of LLM-as-judge | ~10 ms, free, stable across runs, explains every finding, findings specific enough to drive a fix |
| Fingerprint at mart-column level, traced down to raw for display | Compare at the layer the user asks about; raw explains provenance |
| Fan-out (V05) from declared relationships + CTE grain | Catches row-multiplying joins while accepting "aggregate first" or "dedupe filter" fixes |
| Red after two rounds is never executed | A wrong number should not appear as an official answer (FIX-03) |
| Per-database roles, expiring share links, links cannot certify | Fast sharing without privilege escalation (SEC-07/08) |
| PII masked for viewers at the API layer | Protects results even for hand-written SQL (SEC-05) |
| Fingerprint hash stored on certification | Detects metrics that need re-certification when the mart changes (MET-06) |
| Mock model behind the real interface | Every LLM path (retries, cache, cost, prompt wrapping) is exercised without an API key |
| Data tab loads on demand (`/explore/*`) | With hundreds of tables the browser gets one search page or one neighbourhood, never the whole catalog |
| Lineage neighbourhood capped at 14 per table, ranked by agent usage | Keeps the canvas readable; "show all" and "+N related" grow it step by step |
| External data comes in by incremental sync on a cursor column, not by querying the source live or reading its WAL/binlog | Needs only a SELECT role; the agent and verifier keep one Postgres dialect; CDC would need replication privileges and Debezium/Kafka |
| Sync re-reads `cursor >= watermark − lookback` and upserts by key, skipping unchanged rows | Late-committing transactions are not lost, re-reads are idempotent, and "updated" counts only real changes |
| Deletes detected by row-count comparison, fixed by full refresh | Incremental sync cannot see deletes; the UI says so instead of silently drifting |
| Connection strings encrypted (Fernet), write-capable roles rejected | A leaked metadata DB does not leak source credentials; LVDA can never modify a source |
| Usage and trust come from the agent's own history (`qa_runs`, first attempts) | No warehouse query log needed, and it answers the question users actually have: can I trust numbers built on this table? |
| Catalog snapshot per database, re-crawled on "Reload" | Parsing 300 views takes 1.4 s; reading the snapshot is instant |

## Extending

- **Real LLM**: set `LVDA_LLM_PROVIDER=openai` and the `LVDA_LLM_*` variables; nothing else changes.
- **Other dialects**: sqlglot supports them; the catalog needs a reader for that warehouse.
- **Power BI / stored procedures**: add lineage sources to `catalog` (post-1.0).
