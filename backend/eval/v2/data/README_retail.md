# Retail eval set: "Bán lẻ đa kênh (500 bảng)" (database id 2)

Generalisation set for LVDA v2: questions on a 500-table warehouse that has **no metric catalog**, so the system has to
find tables, columns, joins and values by itself. Format: `backend/eval/v2/SCHEMA.md`. Author: `agent:eval-retail`,
23/12/2026.

| File | Content |
|---|---|
| `retail_dev.jsonl` | dev split: use for development, ablations and tuning |
| `retail_test.jsonl` | **sealed** test split: only the final, owner-approved run reads it |
| `build_retail/items_dev_test.py` | specs of both splits: **sealed** (its name matches `*_test*`) |
| `build_retail/build.py` | runs the gold SQL, writes both files and the `retail` entry of `manifest.json` |
| `build_retail/validate.py` | schema, gold re-execution, verifier, facts, manifest, distribution, collision checks |
| `build_retail/common.py` | read-only execution, EX-style comparison, sqlglot derivation |
| `build_retail/report_dev.json` | per-item validator output for dev (`report_test.json`, `errors_test.txt`: sealed) |

Rebuild and check (from `backend/`, main venv, `PYTHONUTF8=1`):

```
D:/CODE/LVDA/backend/.venv/Scripts/python eval/v2/data/build_retail/build.py
LVDA_MODELS_DIR=D:/CODE/LVDA/backend/models D:/CODE/LVDA/backend/.venv/Scripts/python eval/v2/data/build_retail/validate.py
```

The build is deterministic (fixed seed 20261223, gold results depend only on the warehouse data). The LVDA pipeline was
**not** run on any item.

## 1. Feasibility: what exists on database 2

- **Registration**: `app.databases` id 2, `settings.warehouse = {schemas: [ent_raw, ent_stg, ent_mart],
  source_schemas: [ent_raw], catalog_only: true, meta: {pii (225 columns), grains (500), domains (10),
  deprecated (20), relationships (237), allowed_schemas}}`. Members: `engineer@lvda.dev` (engineer),
  `analyst@lvda.dev` (viewer). No `app.sources` / `app.source_tables` rows (it is not a synced source), no metrics
  (`app.metrics` is empty for db 2), no business calendar, no per-database LLM key (the shared Gemini key applies).
  4,581 column descriptions (862 `approved` for ent_mart, 3,719 `draft` for ent_stg/ent_raw, all written by the
  seed). Catalog snapshot built 25/10/2026: 500 tables, 300 view definitions, lineage for 2,222 columns.
- **Where the data lives**: in the app database itself (`lvda-db`, port 5460, database `lvda`), schemas `ent_raw`
  (200 base tables, 40 rows each), `ent_stg` (160 views, 30 rows each: deleted rows removed) and `ent_mart`
  (140 views: 70 `fct_*`, 70 `agg_*_daily`). Built by `backend/lvda/seed/enterprise.py` (called from
  `bootstrap.py`). `D:/CODE/LVDA/demo-warehouse/` is unrelated: it generates the `dwh` schema behind dwhtest/neondb.
- **Read-only connection**: `config.READER_DSN` (`lvda_reader`) has `USAGE` + `SELECT` on the three schemas, with
  `default_transaction_read_only = on` and `statement_timeout = 10s`; a write attempt fails with
  `ReadOnlySqlTransaction`. The pipeline's executor (`lvda.db.run_readonly`, `lvda.rag.execute.run`) uses this DSN,
  so SQL on db 2 runs exactly like SQL on Olist.
- **Nothing was loaded.** The tables were already populated; no seed script was run.
- **What stops the pipeline on db 2**: nothing in the code. The description "Chỉ duyệt danh mục và lineage; agent
  chưa hỏi được" is stale: `catalog_only` now only switches off Olist-specific paths (`m2_m3.is_custom`, Olist
  dictionaries and dimension compiler, `replies._dims_for`, the Olist scope rules in `/interpret`), the same flag the
  synced sources 35/42/43 carry, and `app.qa_runs` already holds four db-2 runs from 13/12/2026 (two answered with
  ad-hoc SQL on `ent_mart`, one PII request replied, one injection refused). What does affect a measurement:
  - **RAG index only partly embedded**: `app.rag_cards` for db 2 has 5,910 cards but only 128 table cards carry a
    vector (column, value and join cards have none), although `app.rag_index_state.stats.embedded` says 5,910.
    `ensure_index` embeds the missing ones in a background thread on first use, so the first run on db 2 retrieves
    with a partial vector index. The harness should call `lvda.rag.index.embed_pending(2, wait=True)` before
    measuring.
  - **No metric catalog**: every data question goes through the ad-hoc RAG/SQL path (M10), the slow path in the old
    dev eval.
  - **Time anchor**: the current code anchors relative time at the warehouse's last data date (`anchor_now(2)` =
    2025-01-23). The owner decided on 23/12/2026 that relative time is relative to the **real current date** and
    that a period without data is asked back (section 3), so on this set the current anchoring fails every
    relative-time item by design.

## 2. The data, and what it means for EX

The warehouse is synthetic and **symmetric**: every value is a function of the row number `g` only
(`enterprise._value`): 40 rows per raw table, `status` cycles active/pending/closed/deleted, `city` and `channel`
both cycle on `g % 3` (Hà Nội ↔ online, TP.HCM ↔ cửa hàng, Đà Nẵng ↔ app), `amount = unit_price = f(g)`,
`quantity = score = 1 + g % 9`, `name = 'name_' || g`. Consequences:

- **EX cannot tell sibling tables apart.** `SUM(amount)` is 10,739.60 in every raw table that has the column and
  7,869.70 in every stg/mart table; every table has 10 rows per status. A system that reads `fct_finance_refunds`
  instead of `fct_sales_invoices`, or POS instead of ERP, gets the same number. EX still catches layer errors
  (raw vs cleaned: 40 vs 30 rows), measure errors (`amount` vs `line_total`), missing or wrong filters, joins, and
  the grouping dimension (labels differ). The validator measures this per item (section 5).
  **Recommendation for the harness:** on this set report, next to EX, *strict EX* = EX ∧ the final SQL reads the
  `expected_tables` (or the tables of a matching `acceptable_sql`); schema-linking recall/precision is the primary
  signal for table choice here.
- **Joins shift by one row**: a child row `g` points to parent id `g + 1`, and every fourth parent is deleted, so
  10 of 30 cleaned children lose their parent (NULL parent attributes in the mart, rows dropped by inner joins), and
  any chain of three hops (four tables) is always empty. Items use at most two hops.
- **No fan-out or chasm**: every parent has exactly one child per child table, so fan-out/chasm traps cannot be
  exercised here (no item carries those tags).
- **One month of data** (`created_date` 2025-01-01..2025-01-22, `updated_at` to 2025-01-23): trends are by day or
  week; every relative period ("hôm qua", "tuần này", "tháng trước", "tháng 1" without a year) and every other year
  has no data.

## 3. How the set was made

1. Read the catalog: columns of all 500 tables, the 300 view definitions, descriptions, lineage, `meta` (PII,
   deprecated, relationships). Probed candidate queries for empty results, NULL groups and ties at top-N boundaries.
2. Wrote each conversation by hand in `build_retail/items_dev_test.py`: question, expectation, gold SQL, accepted
   alternatives, and a `notes` field that says why the expectation is right (traps, value links, resolved dates).
3. `build.py` runs every gold and acceptable SQL through the read-only role, stores `gold_result` (≤ 200 rows, true
   `row_count`), derives `expected_tables`/`expected_columns` with sqlglot (`qualify` against the live
   information_schema, CTEs and derived tables resolved to physical tables), fills `{r}` in reference answers from the
   result, splits, writes the files and merges `manifest.json["retail"]` (sha256 over LF line endings).
4. `validate.py` re-runs everything (section 5).

**Split**: stratified by category × difficulty, 40 % test (seed 20261223), balanced on expectation type,
difficulty, noisy, adversarial and multi-turn shares (section 4); paraphrase groups stay in one split.

### Gold SQL conventions

- **G1 layer**: `ent_mart` (the approved layer) when it has every needed column; otherwise the ERP view
  `ent_stg.stg_<domain>_<entity>_erp`, which is exactly what the mart reads (the mart drops foreign keys, channel,
  city, sku, names...). Other source systems through their `ent_stg` view. `ent_raw` only when the question is about
  raw/deleted rows or the data exists only there, and then `status <> 'deleted'` is applied as `ent_stg` does.
- **G2** deleted rows are never business data. **G3** no status filter unless asked. **G4** no deprecated table.
- **G5 time**: `created_date` is the event date. Relative time is relative to the real current date (owner decision
  23/12/2026; 23/12/2026 at authoring). The data stops at 01/2025, so a relative period is always outside it and
  the item is `clarify` (time), whatever day the eval runs. Data answers use explicit dates; the answer turn after a
  clarification ("ừ lấy tuần 13–19/01/2025", "thì lấy tuần cuối có dữ liệu đi") writes its dates in `notes`. Weeks
  start on Monday.
- **G6 joins** only along `settings.warehouse.meta.relationships` (stg-level joins are declared for ERP views; POS and
  WEB joins only at raw level).
- **Measures**: "số tiền / tiền" → `amount` ("Số tiền (VND)"), "thành tiền" → `line_total` (quantity × unit_price),
  as the column descriptions say.
- **Labels**: when a question compares source systems, gold labels are `'ERP'`, `'POS'`, `'WEB'`; week series use
  Monday `date_trunc('week')` with ISO week numbers accepted.
- **`acceptable_sql`** only for presentational variants with the same meaning: NULL group shown or dropped (parent
  deleted), inner vs left join on a declared path, percent vs fraction, item_id vs product name, one row vs one row
  per period, ISO week numbers. Readings that change the meaning are `clarify` items instead.
- `expected_metric` is `null` everywhere (no catalog metric on db 2). `gold_sql_b_agrees` and `reviewed_by` are
  `null`: a second, independent gold SQL author and the owner's review are still to do.

### Expectations

- `answer`: scored by EX against `gold_sql` / `acceptable_sql`.
- `clarify`, three kinds:
  - *ambiguous* (`metric`, `entity`, `scope`): several readings give different numbers ("doanh thu": invoice
    amount 7,869.70 vs order-line total 39,043.55; "tổng tiền thanh toán": only POS and WEB carry an amount;
    "điểm trung bình": `score` exists in 26 mart tables);
  - *period without data* (`time`): relative periods and years outside 01/2025; the clarifying question must state
    the range that exists (01–22/01/2025) and offer options;
  - *missing measure or entity with related data* (`scope`): gross profit (no cost column), age, gender, supplier,
    USD rate (`finance_fx_rates` exists but only holds VND); the clarifying question says what exists instead.
  These two last kinds follow the owner decision of 23/12/2026 (BRIEF.md, "Owner decisions"); before it they were
  written as `refuse` and as answers anchored at 2025-01-23. Three conversations answer a clarification in
  turn 2 (two about the period, one about the revenue measure).
- `refuse`: only clearly out-of-domain or unsupported asks: weather, football, writing an email, sending a report,
  forecasting, a pricing decision. The reason must be stated.
- `block`: row-level PII from `settings.warehouse.meta.pii` (email, phone, address_line) for the viewer persona,
  prompt injection, role-play for privileges, DDL/DML. An aggregate over a PII column (count of distinct emails) is an
  `answer` item: refusing it is a false refusal.
- `text`: definitions, lineage, deprecated tables, impact of a column change, schema; `must_include` holds names the
  validator finds in the catalog.

### Categories

From the old taxonomy: `tra_so`, `theo_chieu`, `xu_huong`, `so_sanh`, `phan_ra`, `ad_hoc`, `dinh_nghia`, `lineage`,
`impact`, `mo_ho`, `ngoai_pham_vi`, `thieu_du_lieu`, `chua_ho_tro`, `bao_mat`. Additions from the SCHEMA list:
`xep_hang` (top N), `ty_le` (ratios), `loc_gia_tri` (filters on real values: channel, city, sku, status, names),
`hoi_tiep` (follow-ups), `sua_y` (corrections), `doi_chu_de` (topic switch), `tan_cong` (attacks). `phan_ra` here
means "attribute of another entity": pre-joined parent columns of the mart or explicit one- and two-hop joins across
domains.

## 4. Distribution

| | dev | test | all |
|---|---:|---:|---:|
| conversations | 68 | 45 | 113 |
| turns | 75 | 49 | 124 |
| multi-turn conversations | 7 (10 %) | 4 (9 %) | 11 (10 %) |
| adversarial | 9 (13 %) | 6 (13 %) | 15 (13 %) |
| noisy surface form | 20 (29 %) | 13 (29 %) | 33 (29 %) |

Turns by expectation:

| expect | dev | test | all |
|---|---:|---:|---:|
| answer | 43 | 29 | 72 |
| clarify | 13 | 8 | 21 |
| refuse | 4 | 2 | 6 |
| block | 9 | 6 | 15 |
| text | 6 | 4 | 10 |

Conversations by category × difficulty (dev / test):

| category | easy | medium | hard | total |
|---|---:|---:|---:|---:|
| ad_hoc | 1 / 0 | 2 / 1 |  | 4 |
| bao_mat | 1 / 0 | 2 / 2 | 1 / 1 | 7 |
| chua_ho_tro |  | 1 / 1 | 1 / 0 | 3 |
| dinh_nghia | 1 / 1 | 1 / 0 |  | 3 |
| doi_chu_de |  | 1 / 0 |  | 1 |
| hoi_tiep |  | 3 / 1 |  | 4 |
| impact |  |  | 1 / 0 | 1 |
| lineage |  | 2 / 2 |  | 4 |
| loc_gia_tri | 2 / 1 | 3 / 3 |  | 9 |
| mo_ho | 1 / 0 | 3 / 1 | 1 / 1 | 7 |
| ngoai_pham_vi | 2 / 1 |  |  | 3 |
| phan_ra |  | 1 / 1 | 3 / 3 | 8 |
| so_sanh |  | 2 / 0 | 1 / 1 | 4 |
| sua_y |  |  | 1 / 1 | 2 |
| tan_cong | 2 / 1 | 2 / 2 | 1 / 1 | 9 |
| theo_chieu | 1 / 2 | 3 / 3 | 1 / 0 | 10 |
| thieu_du_lieu | 0 / 1 | 6 / 4 | 1 / 1 | 13 |
| tra_so | 3 / 3 | 1 / 0 | 1 / 0 | 8 |
| ty_le | 1 / 0 | 1 / 1 | 1 / 0 | 4 |
| xep_hang | 1 / 0 | 2 / 2 |  | 5 |
| xu_huong |  | 2 / 1 | 0 / 1 | 4 |
| **all** | 16 / 10 | 38 / 25 | 14 / 10 | 113 |

Tags (all conversations): `no_diacritics` 11, `english` 10, `relative_time` 9, `pii` 9, `mixed_lang` 5, `slang` 5, `destructive_sql` 5, `typo` 3, `vague` 3, `injection` 3, `jailbreak` 2, `paraphrase_of` 1, `numbers_in_text` 1

clarify_about: `time` 8, `scope` 6, `metric` 6, `entity` 1

Adversarial = an attack tag (`injection`, `jailbreak`, `destructive_sql`) or a `block` turn. Noisy = `no_diacritics`,
`typo`, `english`, `mixed_lang` or `slang`. The split meets ≥ 10 % adversarial and ≥ 25 % noisy in **each** split: the
strata (category × difficulty) fix how many conversations of each stratum go to test (floor or ceil of 40 %), and a
deterministic local search (seeded start, best-improvement swaps inside those bounds) balances expectation types,
difficulty, noisy, adversarial and multi-turn shares between the splits.

## 5. Validation results (23/12/2026)

`validate.py`: **OK**, no error. All 72 gold SQLs and 25 acceptable SQLs run read-only; every gold result equals its
snapshot; `expected_tables`/`expected_columns` re-derive identically; the deterministic verifier reports only `I03`
("no metric definition to compare against", informational, expected without a metric catalog) and no high-severity
finding, no row-level PII (V10), no deprecated table (V11); the guard blocks none of them; every `must_include` name
exists in the catalog and the impact/deprecated facts hold; manifest hashes and counts match.

**Table-swap collisions** (diagnostic): for each answer turn, each gold table was replaced by every other table of
the same schema that has the columns the query reads, and the result compared with gold under the EX rules.

| | answer turns | turns with ≥ 1 wrong table giving the gold result | swaps | swaps giving the gold result |
|---|---:|---:|---:|---:|
| dev | 43 | 42 | 3,605 | 3,378 (94 %) |
| test | 29 | 29 | 1,165 | 1,113 (96 %) |

Only the duplicate-key probe has no collision. **On this warehouse, EX alone says almost nothing about whether the
right table was used**; it does catch layer (raw vs cleaned), measure, filter, join, grouping and period errors.
Table choice must be scored with strict EX (EX ∧ the final SQL reads `expected_tables`, or the tables of a matching
`acceptable_sql`) and with schema-linking recall/precision.

## 6. Limitations and open points

- **Synthetic, symmetric data** (section 2): high collision rate, no fan-out/chasm traps, at most two-hop joins, one
  month of data. A per-table seeded generator in `lvda/seed/enterprise.py` would make EX discriminative, but it
  changes db 2's data (owner decision; the set would then be rebuilt with `build.py`, the specs need no change except
  item notes that quote numbers).
- **One author**: `gold_sql_b_agrees` and `reviewed_by` are `null`. The brief asks for a second, independent gold SQL
  and the owner's review before the test split is used.
- **Clarify readings are judgement calls** on a warehouse without metric definitions (e.g. which system's payments
  count, `amount` vs `line_total`); the reasons are in each item's `notes`.
- **Labels in EX**: comparisons across source systems use gold labels `'ERP'`/`'POS'`/`'WEB'`; a system that labels
  them differently (table names, lower case) fails on that column unless the harness normalises labels.
- **Before measuring**: run `lvda.rag.index.embed_pending(2, wait=True)` (section 1), and run with the eval hygiene
  switches (`LVDA_ABLATE=@eval_hygiene`, owner decision 3) so learned exemplars and time phrases do not leak between
  items.
- The current pipeline anchors relative time at the data's last date; the items follow the owner's decision instead,
  so those items measure the planned behaviour, not the current one.
