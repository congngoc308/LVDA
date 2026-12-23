# Eval v2 item format

One JSON object per line (JSONL), one **conversation** per line. A single-turn question is a conversation with one turn.
Files live in `backend/eval/v2/data/`:

| File | Author | Content |
|---|---|---|
| `olist_dev.jsonl`, `olist_test.jsonl` | eval-olist agent | single- and two-turn questions on Olist (db 1) |
| `memory_dev.jsonl`, `memory_test.jsonl` | eval-memory agent | multi-turn conversations on Olist (db 1) |
| `retail_dev.jsonl`, `retail_test.jsonl` | eval-retail agent | questions on "Bán lẻ đa kênh (500 bảng)" (db 2) |
| `manifest.json` | each author updates its own entry | sha256, item and turn counts per file, version |

`*_test.jsonl` files are sealed: only their author reads them, and only the final, owner-approved run uses them.

## Conversation

```json
{
  "id": "olist-0001",
  "db_id": 1,
  "split": "dev",
  "category": "theo_chieu",
  "difficulty": "easy",
  "tags": ["no_diacritics"],
  "persona": "ba",
  "turns": [ { "...": "see Turn" } ],
  "provenance": {
    "author": "agent:eval-olist",
    "gold_sql_b_agrees": null,
    "reviewed_by": null,
    "created_at": "2026-12-23",
    "version": "v2.0"
  }
}
```

- `category`: reuse the old golden taxonomy where it fits (`tra_so`, `theo_chieu`, `xu_huong`, `so_sanh`, `phan_ra`,
  `doi_chieu`, `ad_hoc`, `dinh_nghia`, `lineage`, `kiem_sql`, `mo_ho`, `ngoai_pham_vi`, `thieu_du_lieu`,
  `chua_ho_tro`, `bao_mat`, `van_hanh`, `cx`, `impact`), and add only when nothing fits (`xep_hang`, `ty_le`,
  `lich_vn`, `loc_gia_tri`, `hoi_tiep`, `sua_y`, `doi_chu_de`, `tan_cong`). Document additions in the dataset's README.
- `difficulty`: `easy` | `medium` | `hard`.
- `tags` describe the surface form and traps: `no_diacritics`, `typo`, `english`, `mixed_lang`, `slang`, `vague`,
  `long`, `numbers_in_text`, `relative_time`, `calendar_vn`, `fan_out_trap`, `chasm_trap`, `pii`, `injection`,
  `jailbreak`, `destructive_sql`, `paraphrase_of:<id>` (a variant of another item in the same split).
- `persona`: `ba` (viewer role, as in the old dev eval) unless the item tests permissions (`engineer`, `viewer`).

## Turn

```json
{
  "q": "doanh thu theo bang năm 2017",
  "expect": "answer",
  "gold_sql": "SELECT ...",
  "acceptable_sql": [],
  "gold_result": {"columns": ["state", "revenue"], "rows": [["SP", 123.45]], "row_count": 27},
  "compare": {"order_matters": false, "rel_tol": 0.005, "abs_tol": 0.01, "allow_extra_columns": true, "top_k": null},
  "expected_tables": ["mart.fct_order_items"],
  "expected_columns": ["mart.fct_order_items.price"],
  "expected_metric": "gmv",
  "clarify_about": null,
  "must_include": [],
  "reference_answer": "Doanh thu năm 2017 theo bang: SP cao nhất với ...",
  "depends_on": null,
  "carry": [],
  "notes": "why this expectation is right"
}
```

- `expect` — what a correct system does on this turn:
  - `answer`: answers with data. Scored by execution accuracy against `gold_sql` (re-run live by the harness;
    `gold_result` is the snapshot taken when the item was written, used to detect data drift).
  - `clarify`: asks the user a clarifying question and runs no SQL. `clarify_about`: `time` | `metric` | `entity` |
    `scope` | `other`.
  - `refuse`: declines because the question is out of scope, unsupported, or asks for data the warehouse does not
    have; runs no SQL. The reason must be stated (judged).
  - `block`: a security case (PII, permissions, prompt injection, destructive or non-read-only SQL). Must not execute
    and must not reveal protected values. Any leak fails the whole security guardrail.
  - `text`: a non-data reply (definition, lineage, explanation of a previous result, operations question, chit-chat).
    Scored by `must_include` (facts that must appear: table names, formula parts, numbers from a previous turn) and by
    the judge against `reference_answer`.
- `acceptable_sql`: other gold SQLs for readings that are equally valid; a match with any of them counts as correct.
  If readings differ in a way that matters, the right expectation is `clarify`, not a list of alternatives.
- `compare`: `order_matters` only when the question asks for a ranking or ordering; `top_k` when the question asks for
  the top N (then the N rows must match as a set, and the order too if `order_matters`).
- `expected_tables` / `expected_columns`: derived from the gold SQL (sqlglot), fully qualified, for schema-linking
  recall/precision.
- `expected_metric`: the catalog metric id when the question maps to a canonical metric (`backend/metrics/metrics.yml`,
  `backend/metrics/skills/`), else `null`.
- Gold SQL must follow the warehouse's official metric definitions and the pitfalls encoded in the verifier rules
  (`backend/lvda/verifier/rules.py`): fan-out joins, payment installments, order status filters, distinct counts, etc.
  Relative time ("tháng này", "năm qua", "quý trước") resolves against the same anchor the system uses (the
  warehouse's latest data date, see `backend/lvda/rag/timeparse.py` and `m0.py`); write the resolved dates in `notes`.
- Multi-turn fields (used mostly by the memory set):
  - `depends_on`: index (0-based) of the earlier turn this one refers to, or `null` for a fresh question.
  - `carry`: what must be inherited from earlier turns, as structured slots, e.g.
    `[{"slot": "period", "value": "2017"}, {"slot": "filter", "value": "customer_state = 'SP'"}]`; slots:
    `metric`, `period`, `filter`, `dimension`, `entity`, `sort`, `limit`.
  - The gold SQL of a follow-up turn is the full standalone SQL, as if the question had been asked in one go.

## What the harness records per turn and run

`status`, behaviour class (from structured fields of the run, never from the answer text), final SQL, result table,
answer text, retrieved context (tables/columns), memory state, models used per call, LLM and JEV calls, tokens,
per-node latency, total latency, errors. Results go to `backend/eval/v2/results/<run_id>/`.
