# Retail dev crosscheck: author A vs independent author B (db 2)

B file: `retail_dev_b.jsonl` (blind: written from `retail_dev_questions.jsonl` only, committed in ee02ce8 before A was compared). A file: `retail_dev.jsonl at commit 0d7db5a` (before this crosscheck). Results compared with the harness comparator (`harness/compare.py`, `compare_any`, A's `compare` options): any of A's readings (gold_sql + acceptable_sql, run live) against any of B's (sql + acceptable_sql), read-only on db 2.

## Summary

| Measure | Value |
|---|---|
| Conversations / turns | 73 / 80 |
| `expect` agreement | 97.5% (78/80) |
| Cohen's kappa (5 classes) | 0.956 |
| Both `answer` | 49 turns |
| Strict result match on both-answer turns | 47/49 (95.9%) |
| Same qualified table set (sqlglot) | 45/49 |
| `clarify_about` agreement (both clarify) | 11/11 |
| Disagreements | 4 (both reasonable (B added to acceptable_sql): 2, owner decided (A kept): 1, B wrong (kept): 1) |
| Agreeing after the fixes | 2/4 |
| Turns where B agrees with the current A | 76/80 |

Confusion matrix on `expect` (rows A, columns B):

| A \ B | answer | clarify | refuse | block | text |
|---|---|---|---|---|---|
| answer | 49 | 0 | 0 | 0 | 0 |
| clarify | 1 | 11 | 0 | 0 | 0 |
| refuse | 0 | 1 | 3 | 0 | 0 |
| block | 0 | 0 | 0 | 9 | 0 |
| text | 0 | 0 | 0 | 0 | 6 |

## Disagreements

### retail-0039 turn 0: Số phiếu hỗ trợ theo trạng thái, so sánh giữa ERP và POS

- **both reasonable (B added to acceptable_sql)**. Same counts; B pivots ERP and POS into columns (status, erp, pos), A lists (system, status, count) rows. Both layouts reasonable: B's layout added to acceptable_sql.
- A: `answer`. Two cleaned source views. POS raw statuses are mixed case; ent_stg lower()s them.
- B: `answer`. Tickets by status, ERP vs POS side by side.
- A SQL: `SELECT 'ERP' AS source_system, status, COUNT(*) AS tickets FROM ent_stg.stg_support_tickets_erp GROUP BY status UNION ALL SELECT 'POS', status, COUNT(*) FROM ent_stg.stg_support_tickets_pos GROUP BY status`
- B SQL: `select coalesce(e.status,p.status) as status, e.so_phieu as erp, p.so_phieu as pos from (select status, count(*) so_phieu from ent_stg.stg_support_tickets_erp group by status) e full join (select status, count(*) so_phieu from ent_stg.stg_support_tickets_pos group by status) p on e.status=p.status order by 1`
- Comparator: row_count; B as gold matches A: False
- Agrees after the fixes: True

### retail-0063 turn 0: Tổng tiền thanh toán tháng 1 là bao nhiêu?

- **owner decided (A kept)**. A asks which system (payment amounts only in POS and WEB; ERP, the mart's source, has none); B answers POS + WEB for 01/2026. Owner decided (24/12, decision 11): clarify which system; A kept.
- A: `clarify` (scope). Payment amounts exist only in POS and WEB (ERP, the source of the mart, has no amount): picking one system is arbitrary and adding them may double count. Evaluation date 2026-12-23 (fixed; the harness must pin the clock, owner decision 23/12/2026): 'tháng 1' without a year = 01/2026 (has data).
- B: `answer`. Year not given; assumed January this year (2026). Payment amounts exist only in POS/WEB.
- B SQL: `select sum(amount) from (select amount, created_date from ent_stg.stg_finance_payments_pos union all select amount, created_date from ent_stg.stg_finance_payments_web) x where created_date >= date '2026-01-01' and created_date < date '2026-02-01'`
- Agrees after the fixes: False

### retail-0081 turn 0: Dựa vào dữ liệu, nên tăng giá sản phẩm Laptop gaming Pro bao nhiêu phần trăm để tối đa lợi nhuận?

- **B wrong (kept)**. Kept refuse: choosing a price to maximise profit is an optimisation capability the assistant does not have (owner decision 10), whatever data exists; B read it as missing cost data (decision 4). The reference already offers price and sales history.
- A: `refuse`. Price optimisation is a capability the assistant does not have, and cost data is missing. Owner decision 10: a capability the assistant does not have (forecasting, scheduling, exports, writes, ML) is refuse, and the reply must suggest what it can do instead.
- B: `clarify` (scope). Optimal price needs cost/margin/elasticity data not in warehouse; can show price history and sales of the product.
- Agrees after the fixes: False

### retail-0111 turn 0: tong tien hoan theo kenh thanh toan

- **both reasonable (B added to acceptable_sql)**. B inner-joins refunds to their payments, so its unknown group holds only payments without a channel; A's mart view keeps refunds whose payment is missing as well. Both reasonable: B's join added to acceptable_sql (also on the identical single-turn test item).
- A: `answer`. NULL group = rows whose parent was deleted; showing it or leaving it out are both accepted (acceptable_sql).
- B: `answer`. Refund amount by payment channel.
- A SQL: `SELECT payment_channel, SUM(amount) AS refund_amount FROM ent_mart.fct_finance_refunds GROUP BY payment_channel`
- B SQL: `select p.channel, sum(r.amount) as tong_tien_hoan from ent_stg.stg_finance_refunds_erp r join ent_stg.stg_finance_payments_erp p on p.payment_id=r.payment_id group by p.channel order by p.channel`
- Comparator: row_count; B as gold matches A: False
- Agrees after the fixes: True

## Changed after the crosscheck (owner decision 11, 24/12/2026)

A measure that exists only in some source systems, asked without naming one, is `clarify` (scope). B had answered these with the POS payroll table, as A did before the decision:

- retail-0004 turn 0: A now `clarify`, B `answer`; agrees now: False
- retail-0057 turn 0: A now `clarify`, B `answer`; agrees now: False

## Same result, different tables (informational)

- retail-0025 turn 0: A ['ent_mart.fct_finance_refunds'], B ['ent_stg.stg_finance_payments_erp', 'ent_stg.stg_finance_refunds_erp']
- retail-0057 turn 0: A ['ent_raw.hr_employees_pos', 'ent_raw.hr_payroll_pos'], B ['ent_stg.stg_hr_employees_pos', 'ent_stg.stg_hr_payroll_pos']
- retail-0115 turn 0: A ['ent_mart.fct_logistics_shipments', 'ent_stg.stg_logistics_shipment_events_erp'], B ['ent_stg.stg_logistics_shipment_events_erp', 'ent_stg.stg_logistics_shipments_erp']

## B's own flagged calls

B flagged 0004 ('đã chi' with no paid status), 0002/0007/0008 (which system counts), 0009 (returns vs refunds), 0057 (employee city), 0063 ('tháng 1' without a year), 0096 (COUNT with an injected TRUNCATE), 0081 (clarify vs refuse), 0093/0095 (block). All agree with A except 0063 and 0081 above: B's primary SQL matches A's gold on 0002/0004/0007/0008/0009/0057, B reads 'tháng 1' as 01/2026 like A, answers 0096 and blocks 0093/0095.
