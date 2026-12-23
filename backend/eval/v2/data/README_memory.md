# Memory set: multi-turn conversations on Olist (database 1)

Files: `memory_dev.jsonl` (tuning and ablations), `memory_test.jsonl` (**sealed**: only the owner-approved final run reads
it). Built by `build_memory/build.py` from `build_memory/conversations.py`; checked by `build_memory/validate.py`.
Hashes and counts are in `manifest.json` under `"memory"`. Design background:
`docs/refactor/memory-context-audit.md`.

```
cd backend/eval/v2/data/build_memory
PYTHONUTF8=1 D:/CODE/LVDA/backend/.venv/Scripts/python build.py      # executes every gold SQL read-only, writes both files + manifest
PYTHONUTF8=1 D:/CODE/LVDA/backend/.venv/Scripts/python validate.py   # schema, gold re-execution, coverage, hashes
```

The LVDA pipeline was never run on these items; gold is independent of the system's current behaviour. Questions were
written for this set (the validator checks none appears in `golden_v0_50_dev.jsonl`).

## Format

Items follow `backend/eval/v2/SCHEMA.md`, one conversation per line. Extensions used by the memory metrics:

| Field | Level | Meaning |
|---|---|---|
| `patterns` | conversation | union of the turn patterns, for stratification |
| `patterns` | turn | memory behaviours the turn exercises (list below) |
| `slots` | turn (answer) | the full structured interpretation a correct system holds for the turn: `metric` (catalog id or `null` for ad-hoc), `period` (`"start..end"`, ISO, end exclusive; a list for comparisons), `filters` (`"col op value"`, short column names), `dimension`, `sort`, `limit`, and `offset` / `threshold` when used |
| `carry` | turn | slots that must be **inherited** from earlier turns (SCHEMA.md); `entity` holds the referent a coreference resolves to ("bang đó" → `SP`) |
| `drop` | turn | slots of earlier turns that must **not** be present on this turn (topic switch, reset, removed filter, corrected value) |
| `must_include` | turn (text) | facts that must appear; `a|b|c` means any one of the alternatives; match case- and diacritics-insensitively |
| `provenance.seed` | conversation | seed of the dev/test split |

Value conventions: dimensions `customer_state` (customer's state, the default meaning of "bang"/"tỉnh"),
`seller_state`, `customer_city`, `category`, `payment_type`, `month`, `quarter`, `year`, `day`; time keys in gold results
are DATE values (`2018-06-01` for June 2018). Rates (`late_delivery_rate`, `cancel_rate`) and shares are fractions;
for ad-hoc share and growth questions an `acceptable_sql` gives the ×100 variant. Comparisons ("so với năm trước") are
gold in long format (one row per period), with the wide format (one row, one column per period) in `acceptable_sql`;
"tăng bao nhiêu" gold is the difference, with both-period tables accepted.

## Gold conventions

- Metric definitions from `backend/metrics/metrics.yml`: GMV / product revenue / AOV / late rate / delivery days on
  delivered orders; order, customer, seller counts and payment total exclude `canceled` and `unavailable`; cancel rate
  over all orders; customers by `customer_unique_id`; review score on the latest review only.
- Time column `mart.fct_orders.purchased_at`; review score uses `mart.fct_reviews.created_at` (verifier V08 trap).
- No fan-out (V05): a filter on a child table of an order-level measure (category on reviews or order counts, payment type
  on GMV) is an `EXISTS` subquery, never a multiplying join (tag `fan_out_trap`).
- Category groups use `COALESCE(i.category, 'unknown')`; full category breakdowns accept the variant without COALESCE.
- Relative time resolves on the warehouse's latest data date, **2018-08-29** (`m0.anchor_now(1)`): "tháng này" = 8/2018,
  "tháng trước" = 7/2018, "quý trước" = quý 2/2018. Resolved dates are in each turn's `notes` (tag `relative_time`).
- A self-contained new question (own metric and own period) does not inherit one-off filters of the previous topic; a
  scope set with "từ giờ…/các câu sau…/from now on…" persists until removed or reset (both written into `drop`/`carry`).
- A user's explicit override of a definition ("từ giờ chỉ tính đơn đã giao" for order counts) wins over the definition
  until reset (conversation mem-0057).
- Roll-ups recompute the metric over the larger period (distinct customers over a half-year are recounted, not summed).
- Referents ("cái thứ 2", "tháng ấy", "bang đó") are read from the referenced turn's gold result at build time, and
  ranked gold queries are checked to have no tie at the N/N+1 boundary.

## Patterns

| Pattern | Definition |
|---|---|
| `ellipsis` | follow-up without metric or subject ("thế theo bang thì s?", "còn 2018?") |
| `change_period` / `change_filter` / `change_dimension` / `change_metric` | one slot replaced, the rest inherited |
| `add_filter` / `remove_filter` | a filter added to / removed from the inherited ones |
| `drill_down` / `roll_up` | finer grain or a new breakdown / back to a total or a longer period |
| `result_op` | an operation on the previous result (top/bottom, threshold, N-th row, rank, share) |
| `compare_previous` | comparison with an earlier result (other period, other group, difference, growth) |
| `correction` | the user corrects the previous turn ("nhầm, …", "không, …", "ý t là …") |
| `topic_switch` / `topic_return` | a new analysis / back to an earlier one ("quay lại …") |
| `coreference` | "bang đó", "tháng ấy", "cái thứ 2", "danh mục đó", "năm đó", "bang kia" |
| `persist_constraint` | a scope set earlier still applies several turns later |
| `drop_after_switch` | a one-off filter must disappear after a topic change |
| `reset` | explicit reset ("bỏ hết điều kiện cũ", "làm lại từ đầu") and the turns right after it |
| `long_range` | turn index ≥ 7 that still depends on turn 0 or 1 |
| `clarify_reply` | the reply to the system's clarifying question (the previous turn is `expect: clarify`) |
| `text_followup` | follow-up on, or after, a text reply (how computed, filters, period, source, definition, why) |
| `noisy` | no diacritics, typos, slang, English or mixed language (conversation tags say which) |

Categories used: `hoi_tiep` (follow-ups), `sua_y` (corrections), `doi_chu_de` (topic changes and resets), `mo_ho`
(clarifications), `thieu_du_lieu` (a refusal mid-conversation).

COVERAGE_TABLE

## Memory metrics (computed by the harness)

Notation: a run gives, per turn, the behaviour class (from structured fields), the final result table, and the system's
structured interpretation (metric id, period start/end, filters, dimension, sort/limit; `interpretation.memory_v2.frame`
once the lean design lands, `interpretation` fields today).

1. **Turn EX**: share of `expect=answer` turns whose result matches `gold_sql` or one of `acceptable_sql` (SCHEMA.md
   comparison rules, `compare` per turn).
2. **EX by turn index** (0, 1, 2, 3–4, 5–6, ≥ 7) and **by pattern** (a turn counts for every pattern it lists).
3. **Conditional EX**: EX of turn *k* restricted to conversations where every earlier answer turn on its `depends_on`
   chain was correct; the gap to plain EX is error propagation, not memory. Optional replay mode: feed the gold history
   (gold questions with gold results stored as the previous turns) and score each turn in isolation.
4. **Carry accuracy**: for each `carry` item, 1 if the interpretation holds the slot with the same value (period by
   start/end, filters by column + operator + value set, entity by membership in the filters or result keys); averaged
   over items, reported per slot type.
5. **False-carry rate**: share of `drop` items still present in the interpretation (topic switch, reset, removed or
   corrected value); also the share of answer turns whose interpretation holds any filter not in `slots.filters`.
6. **Behaviour accuracy** on `clarify`, `text`, `refuse` turns (from structured fields, never from answer text) and
   `must_include` hit rate on text turns; **clarify-reply success** = EX on `clarify_reply` turns.
7. **Conversation success rate**: share of conversations where every turn is correct (EX for answer turns, behaviour
   plus `must_include` for the others).
8. **Latency of follow-up vs fresh turns**: p50/p95 end-to-end latency of turns with `depends_on` set vs turns without,
   plus resolver/LLM/JEV calls and tokens per turn for each group.

Report each with the 95 % CI over 3 runs per configuration; compare versions with paired tests on the same turns
(McNemar on turn EX, paired bootstrap on rates), as in the brief.

## Limits and open points

- One author: `gold_sql_b_agrees` and `reviewed_by` are `null`. The validator cross-checks gold against LVDA's
  deterministic metric compiler on the plain canonical turns (count printed by `validate.py`); a second independent
  author is still needed per the brief.
- Relative-time turns (tag `relative_time`) expect an answer on the 2018-08-29 anchor; today LVDA asks back because the
  data is stale (`graph._stale_relative`). The owner decides which behaviour is right.
- `expect: clarify` is used only where two readings differ materially or a required slot is missing (no metric, no
  period, "2 bang đó" with no two states named).
