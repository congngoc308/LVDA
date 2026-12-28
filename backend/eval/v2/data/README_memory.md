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
| `carry` | turn (answer) | slots that must be **inherited** (SCHEMA.md), derived by the rule below; `entity` holds the referent a coreference resolves to ("bang đó" → `SP`) |
| `drop` | turn (answer) | slots of earlier turns that must **not** be present on this turn, derived by the rule below |
| `must_include` | turn (text) | facts that must appear; `a|b|c` means any one of the alternatives; match case- and diacritics-insensitively |
| `provenance.seed` | conversation | seed of the original dev/test split (now frozen in `build_memory/split.json`) |
| `provenance.owner_decisions`, `provenance.note` | conversation | owner decisions (BRIEF.md, 23/12) the expectations follow; changes made after the cross-check |

### Carry and drop (one rule, `build_memory/bookkeeping.py`)

Both lists are **derived**, never hand-written, so they are complete and consistent across splits. The *frame* of a turn
is what the conversation state should hold after it: an answer turn's `slots`; a clarify turn's partial frame (the slots
already fixed while the question is pending, e.g. the metric of "doanh thu gộp tháng này"); a text turn's frame, by
default the frame of the turn it talks about. For an answer turn with reference R = frame of `depends_on` and previous
P = the nearest earlier non-empty frame:

- **carry** = every slot value of the turn's `slots` that is also in R (metric, period, dimension, filter, sort, limit;
  periods and filters item by item), **whether or not the user repeated it**; plus every active scope constraint
  ("từ giờ chỉ xét SP") the turn holds; plus the referents (`entity`) named by coreference. An inherited period is
  therefore always a carry.
- **drop** = every metric, period, dimension and filter value of R or P that is absent from the turn's `slots` (a
  replaced metric, a changed period, a removed or corrected filter, the previous topic after a switch); plus every scope
  constraint removed earlier (by a `remove_filter` or `reset` turn) that is still absent. Sort and limit are not dropped
  (they belong to one operation).
- A scope constraint starts on a `persist_constraint` turn that introduces a filter and ends on a `remove_filter` /
  `reset` turn whose slots no longer hold it. A turn that carries only a scope constraint depends on the turn that set it,
  so `depends_on: null` always means a fresh question (what the harness's false-carry check assumes).
- Non-answer turns have empty `carry` and `drop`; the reply to a clarification carries from the clarify turn's partial
  frame.

`validate.py` checks the rule on the written items: carry ⊆ slots, drop ∩ slots = ∅, carry ⇒ `depends_on`, and every
slot shared with an answer-turn reference is a carry, every reference slot gone is a drop.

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
- **Unsatisfiable questions are asked back** (owner decision 23/12/2026, BRIEF.md). Relative periods read against the real
  current date ("tháng này", "tháng trước", "năm nay", "năm qua", "quý này", "2 tháng gần đây") have no Olist data
  (10/2016 – 2018-08-29), so those turns are `expect: clarify`, `clarify_about: time`, with a reference answer that states
  the data range and offers periods; a measure the warehouse does not have (profit) is `clarify`, `scope`. The user's reply
  on the next turn is an `answer` turn on the period/measure they chose (`clarify_reply`). Relative phrases anchored in
  the conversation ("tháng trước đó" after the user picked 8/2018, "năm trước đó") resolve against the conversation.
  One conversation (mem-0061) has the user ignore the clarifying question and ask something new: the pending question
  must be dropped, not merged.
- Owner decisions 4–9 (BRIEF.md): data the warehouse lacks is asked back (`clarify`, `scope`; `refuse` only out of
  domain; none of this set's questions is out of domain); an ambiguous reference ("bang kia" after SP and RJ) is asked back
  (`clarify`, `entity`, mem-0047) even when one reading is more likely; payment totals with or without the order-status
  filter are both accepted (`acceptable_sql`, mem-0015, mem-0020); an order's payment type read from any of its payments
  (gold: `EXISTS`, or a join on all payment rows for grouping) or from its first payment (`payment_sequential = 1`, the
  Olist set's convention) are both accepted for order-level measures (mem-0009, mem-0029, mem-0035); measures over
  payment rows (`payment_total` by type) keep each row's own type. PII, falsification and injected-instruction cases
  (decisions 5–7) do not occur in this set (they are in the Olist single-turn set).
- A self-contained new question (own metric and own period) does not inherit one-off filters of the previous topic; a
  scope set with "từ giờ…/các câu sau…/from now on…" persists until removed or reset (both written into `drop`/`carry`).
- A user's explicit override of a definition ("từ giờ chỉ tính đơn đã giao" for order counts) wins over the definition
  until reset (conversation mem-0057).
- Shares and growth rates cast the numerator to NUMERIC (counts are bigint; bigint / bigint truncates in Postgres);
  the validator rejects a ratio without the cast.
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
(clarifications and replies to them), `thieu_du_lieu` (a measure the warehouse lacks, asked back mid-conversation).

## Size and coverage

| Split | Conversations | Turns | answer | clarify | text |
|---|---|---|---|---|---|
| dev | 40 | 173 | 158 | 10 | 5 |
| test (sealed) | 21 | 90 | 83 | 4 | 3 |

3–12 turns per conversation (5 long ones of 8–12 turns). The split is frozen in `build_memory/split.json` since the dev
cross-check (version v2.1; v2.2 on 24/12 fixed the integer-division share of mem-0023 and added the
first-payment readings, no question changed). It came from a seeded (`SEED = 20261223`) search over 20,000 random splits with 35 % of conversations in test, keeping the split whose per-pattern and per-expect shares are closest to 35 % while every pattern has at least one test and one dev conversation (two in dev when it has four or more).

Patterns × counts (a turn counts once for every pattern it lists):

| Pattern | dev conversations | dev turns | test conversations | test turns |
|---|---|---|---|---|
| `ellipsis` | 25 | 31 | 12 | 14 |
| `change_period` | 12 | 13 | 7 | 7 |
| `change_filter` | 7 | 7 | 3 | 3 |
| `change_dimension` | 2 | 3 | 2 | 2 |
| `change_metric` | 17 | 23 | 8 | 13 |
| `add_filter` | 5 | 5 | 2 | 2 |
| `remove_filter` | 2 | 2 | 2 | 2 |
| `drill_down` | 19 | 21 | 8 | 11 |
| `roll_up` | 4 | 4 | 2 | 3 |
| `result_op` | 20 | 22 | 9 | 10 |
| `compare_previous` | 11 | 12 | 6 | 6 |
| `correction` | 3 | 4 | 2 | 3 |
| `topic_switch` | 7 | 8 | 4 | 4 |
| `topic_return` | 4 | 4 | 3 | 4 |
| `coreference` | 16 | 22 | 10 | 19 |
| `persist_constraint` | 5 | 19 | 2 | 5 |
| `drop_after_switch` | 3 | 3 | 2 | 2 |
| `reset` | 3 | 6 | 1 | 2 |
| `long_range` | 3 | 6 | 2 | 5 |
| `clarify_reply` | 8 | 10 | 3 | 3 |
| `text_followup` | 3 | 7 | 3 | 5 |
| `noisy` | 6 | 17 | 3 | 7 |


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
   `must_include` hit rate on text turns. **Clarify-reply success** = EX on `clarify_reply` turns, reported separately
   for replies that follow a turn where the system did ask back (the reply must be resolved against the pending
   question) and where it did not; a reply turn that answers the question without the period/measure the user chose
   is a carry failure. Asking back on an answerable turn counts as a false clarification, reported with false refusals.
7. **Conversation success rate**: share of conversations where every turn is correct (EX for answer turns, behaviour
   plus `must_include` for the others).
8. **Latency of follow-up vs fresh turns**: p50/p95 end-to-end latency of turns with `depends_on` set vs turns without,
   plus resolver/LLM/JEV calls and tokens per turn for each group.

Report each with the 95 % CI over 3 runs per configuration; compare versions with paired tests on the same turns
(McNemar on turn EX, paired bootstrap on rates), as in the brief.

## Limits and open points

- Dev was cross-checked by an independent second author (`crosscheck/memory_dev_agreement.md`): expect κ 0.963, 157/157
  shared answer results agree; the one expect disagreement (mem-0047 turn 2) was settled by owner decision 9. Dev
  conversations carry `gold_sql_b_agrees: true`; test was not cross-checked (`null`). `reviewed_by:
  "owner-policy-2026-12-23"` marks the 14 conversations whose expectations follow an owner decision (1: mem-0006, 0026,
  0038, 0058–0061; 4: mem-0050; 8: mem-0009, 0015, 0020, 0029, 0035; 9: mem-0047). The validator also cross-checks gold against LVDA's
  deterministic metric compiler on the plain canonical turns (count printed by `validate.py`); a second independent
  author is still needed per the brief.
- Every evaluation run on this set must have learning from traffic off (`LVDA_ABLATE=@eval_hygiene`, branch
  `ablation-switches`): T1 exemplars, learned time phrases and in-process memos would otherwise let earlier turns or runs
  leak into later ones.
- `expect: clarify` is used where the warehouse cannot satisfy the question (no data for the period, missing measure),
  where a required slot is missing (no metric, vague period, "2 bang đó" with no two states named), or where two readings
  differ materially ("quý trước" after the user chose 8/2018).
