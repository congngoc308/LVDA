# Retail dev crosscheck: author A vs independent author B

B file: `retail_dev_b.jsonl` (frozen in commit dff34f5). A file: `retail_dev.jsonl`. 68 conversations, 75 turns.

## Summary

| Measure | Value |
|---|---|
| expect agreement | 97.3% (73/75) |
| Cohen's kappa (5 classes) | 0.958 |
| Both answer | 41 turns |
| Result agreement (A gold + acceptable_sql vs B, A's compare settings) | 41/41 |
| Table-set agreement (same qualified tables) | 41/41 |
| clarify_about agreement (turns both clarify) | 13/13 |

Confusion matrix (rows A, columns B): answer/answer 41, answer/clarify 2, clarify/clarify 13, refuse/refuse 4, block/block 9, text/text 6; all other cells 0.

Caveat: the data are tiny and synthetic (40 rows per table, values generated from the row number), so equal results do not prove equal table choice; table agreement is therefore reported separately and also holds for all 41 turns.

## Disagreements (2, both on `expect`)

### retail-0004 turn 0: "Tổng quỹ lương đã chi là bao nhiêu?"
- A: answer. `SELECT SUM(amount) AS payroll_amount FROM ent_stg.stg_hr_payroll_pos` (result 7869.70; table ent_stg.stg_hr_payroll_pos).
- B: clarify (scope). No SQL. B found no amount/salary column in hr_payroll_erp.
- Difference: A uses the POS payroll table, the only one with an amount; B asked the user back.
- **Clear error: B.** ent_raw.hr_payroll_pos has `amount` (sum 7869.70). B inspected only the `*_erp` tables and missed POS/WEB columns. The measure exists, so `answer` is right.

### retail-0057 turn 0: "Tổng lương theo thành phố của nhân viên"
- A: answer. `SELECT e.city, SUM(p.amount) FROM ent_raw.hr_payroll_pos p JOIN ent_raw.hr_employees_pos e ON e.id = p.employee_id WHERE both status <> 'deleted' GROUP BY e.city` (acceptable_sql: same join over ent_stg POS views).
- B: clarify (scope). No SQL. Same reason as above.
- **Clear error: B**, same cause (POS payroll amount and POS employees city exist).

## Differences that are not disagreements (informational)

- NULL group (rows whose parent was deleted) in retail-0019, 0053, 0111 (both turns): B drops it with `IS NOT NULL`, A keeps it; A lists both as acceptable, so results agree under A's settings.
- retail-0042, 0061: B also returns `item_id` (extra column, allowed).
- Every other answer turn has identical tables and equal results.

No clear errors found on A's side. Per-turn detail is in `retail_dev_agreement.json`.
