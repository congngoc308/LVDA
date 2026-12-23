# Memory dev: inter-annotator agreement (author A vs independent author B)

A = `memory_dev.jsonl`, B = `crosscheck/memory_dev_b.jsonl` (frozen in commit 213cfd2 before A was opened). 40 conversations, 172 turns, Olist (db 1). Result comparison uses `harness/compare.py` with A's `compare` settings, A's gold plus `acceptable_sql` as gold, B's executed SQL as the prediction (extra columns allowed), re-run live.

## Headline

- `expect` agreement 0.994 (171/172), Cohen's kappa **0.963** (5-class scheme; only answer/clarify/text occur).
- Both `answer`: 157 turns, results agree on **157/157 (100.0%)**; turns with index >= 3: 50/50 (100.0%).
- `clarify_about` where both clarify: 9/9 identical.
- `carry` slots: exact slot-set equality on 73.3% of turns (mean Jaccard 0.81); `drop`: 75.0% exact.
- Clear errors: none on either side.

## Confusion matrix of `expect` (rows A, columns B)

| A \ B | answer | clarify | text |
|---|---|---|---|
| answer | 157 | 1 | 0 |
| clarify | 0 | 9 | 0 |
| text | 0 | 0 | 5 |

## By turn index

| turn | turns | expect agree | both answer | result agree |
|---|---|---|---|---|
| 0 | 40 | 40 | 34 | 34 |
| 1 | 40 | 40 | 37 | 37 |
| 2 | 40 | 39 | 36 | 36 |
| 3 | 30 | 30 | 28 | 28 |
| 4 | 10 | 10 | 10 | 10 |
| 5 | 4 | 4 | 4 | 4 |
| 6 | 3 | 3 | 3 | 3 |
| 7 | 3 | 3 | 3 | 3 |
| 8 | 1 | 1 | 1 | 1 |
| 9 | 1 | 1 | 1 | 1 |

## Disagreements on `expect` or on answer results

### mem-0047 turn 2: "bang kia theo tháng thì sao"

- A: `answer`. SQL: `SELECT CAST(DATE_TRUNC('month', o.purchased_at) AS DATE) AS month, SUM(i.price + i.freight_value) AS gmv FROM mart.fct_order_items AS i JOIN mart.fct_orders AS o ON o.order_id = i.order_id WHERE o.order_status = 'delivered'   AND (o.purchased_at >= '2018-01-01' AND o.purchased_at < '2019-01-01')   AND o.customer_state = 'SP' GROUP BY 1 ORDER BY 1`
  - A note: 'bang kia' = bang không phải bang vừa hỏi, tức SP (lượt 0).
- B: `clarify` (about `entity`), no SQL.
  - B note: 'bang kia' could be SP or RJ (the other one / the last one): ask which
- Difference (referent): Referent of 'bang kia' (SP vs RJ): A resolves to SP as 'the other state' and answers; B treats SP/RJ as equally plausible and asks which.
- Assessment: No clear error on either side: genuinely ambiguous referent; the reading A chose is defensible, B's clarification is the safer behaviour. Needs an owner decision on the policy (resolve 'kia' = not the last mentioned, or ask).

Answer-result disagreements: none (all 157 shared `answer` turns return matching tables; B's extra columns on ratio/comparison turns were tolerated by `allow_extra_columns`).

## Carry / drop disagreements (bookkeeping, no effect on results)

Slot-set differences per turn: B lists more slots overall. Counts by direction:

- carry:dimension:A-only: 8
- carry:dimension:B-only: 5
- carry:entity:A-only: 6
- carry:entity:B-only: 1
- carry:filter:B-only: 4
- carry:metric:B-only: 8
- carry:period:B-only: 25
- carry:sort:B-only: 2
- drop:dimension:A-only: 1
- drop:dimension:B-only: 3
- drop:entity:B-only: 2
- drop:filter:A-only: 7
- drop:limit:B-only: 1
- drop:metric:B-only: 20
- drop:period:A-only: 1
- drop:period:B-only: 10

Main patterns: (1) B records `period` as carried on every follow-up that keeps the year/quarter while A records it only when it is the point of the turn (25 turns); (2) B records the replaced metric/filter under `drop` more often (metric 20, period 10); (3) A records `filter`/`entity` carry for persistent scope rules slightly differently (7 filter drops only in A, 6 entity carries only in A). The disagreements never changed the SQL. Per-turn detail is in the JSON (`carry_disagreements`, 79 turns).

Per-slot presence agreement (carry): metric 0.95, period 0.85, filter 0.98, dimension 0.92, entity 0.96, sort 0.99, limit 1.00. Per-slot (drop): metric 0.88, period 0.94, filter 0.96, dimension 0.98, entity 0.99, sort 1.00, limit 0.99.

## Shared decisions worth the owner's attention

Both authors independently chose the same (possibly contestable) readings, so agreement does not validate them: review score period uses `fct_reviews.created_at` (metric definition) not order date; late/cancel/AOV questions after a category or state comparison drop that earlier scope when the new question restates period and dimension; 'quý trước' after a month anchor (mem-0026 t3) is `clarify`; 'lợi nhuận' (mem-0050 t1) is `clarify scope`.
