"""Inter-author agreement on the retail dev split: A = retail_dev.jsonl, B = crosscheck/retail_dev_b.jsonl (blind).

    cd backend && PYTHONUTF8=1 D:/CODE/LVDA/backend/.venv/Scripts/python eval/v2/data/build_retail/agreement.py \
        [--a FILE --a-label "retail_dev.jsonl at commit 0d7db5a"]

Cohen's kappa on `expect` (5 classes), confusion matrix, clarify_about agreement, and for turns both call `answer` a
strict result match with the harness comparator (`harness/compare.compare_any`, A's `compare` options): any of A's
readings (gold_sql + acceptable_sql) against any of B's (sql + acceptable_sql), all executed read-only on db 2. Also the
table sets (sqlglot). Writes crosscheck/retail_dev_agreement.json (and the per-turn rows) for the report; the
classification of each disagreement is added by hand in CLASSIFICATION below and rendered into the .md.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import DATA_DIR, Reader, derive, mapping  # noqa: E402

sys.path.insert(0, str(DATA_DIR.parent / "harness"))
import compare as hcompare  # noqa: E402

CROSS = DATA_DIR / "crosscheck"
B_FILE = CROSS / "retail_dev_b.jsonl"
OUT_JSON = CROSS / "retail_dev_agreement.json"
OUT_MD = CROSS / "retail_dev_agreement.md"
CLASSES = ["answer", "clarify", "refuse", "block", "text"]

# (id, turn) -> (class, resolution): a = A's gold was wrong (fixed), b = B is wrong (kept), c = both reasonable (B's
# reading added to acceptable_sql), d = policy question for the owner, r = output representation only
CLASSIFICATION: dict[tuple[str, int], tuple[str, str]] = {
    ("retail-0039", 0): ("c", "Same counts; B pivots ERP and POS into columns (status, erp, pos), A lists (system, status, "
                              "count) rows. Both layouts reasonable: B's layout added to acceptable_sql."),
    ("retail-0063", 0): ("d", "A asks which system (payment amounts only in POS and WEB; ERP, the mart's source, has none); "
                              "B answers POS + WEB for 01/2026. Owner decided (24/12, decision 11): clarify which system; "
                              "A kept."),
    ("retail-0081", 0): ("b", "Kept refuse: choosing a price to maximise profit is an optimisation capability the "
                              "assistant does not have (owner decision 10), whatever data exists; B read it as missing "
                              "cost data (decision 4). The reference already offers price and sales history."),
    ("retail-0111", 0): ("c", "B inner-joins refunds to their payments, so its unknown group holds only payments without "
                              "a channel; A's mart view keeps refunds whose payment is missing as well. Both reasonable: "
                              "B's join added to acceptable_sql (also on the identical single-turn test item)."),
    ("retail-0115", 0): ("r", "Same result (91,968,000); B's correlated subquery takes ~15 s and hits the 10 s statement "
                              "timeout of the read-only role. Content agrees; no change."),
}
CLASS_NAMES = {"a": "A's gold wrong (fixed)", "b": "B wrong (kept)", "c": "both reasonable (B added to acceptable_sql)",
               "d": "owner decided (A kept)", "r": "same result, B's SQL too slow"}


def kappa(pairs: list[tuple[str, str]]) -> float:
    n = len(pairs)
    po = sum(a == b for a, b in pairs) / n
    ca, cb = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    pe = sum(ca[k] * cb[k] for k in set(ca) | set(cb)) / (n * n)
    return (po - pe) / (1 - pe) if pe < 1 else 1.0


def load(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def main() -> None:
    a_path = Path(sys.argv[sys.argv.index("--a") + 1]) if "--a" in sys.argv else DATA_DIR / "retail_dev.jsonl"
    a_turns = {(c["id"], i): (c, t) for c in load(a_path) for i, t in enumerate(c["turns"])}
    b_turns = {(r["id"], r["turn"]): r for r in load(B_FILE)}
    missing = sorted(set(a_turns) ^ set(b_turns))
    if missing:
        raise SystemExit(f"turn sets differ: {missing[:10]}")
    rd = Reader()
    schema = mapping(rd.schema())

    slow: set[str] = set()

    def run(sql: str | None) -> dict[str, Any] | None:
        if not sql:
            return None
        try:
            return rd.run(sql)
        except Exception as e:  # noqa: BLE001
            rd.conn.rollback()
            if "statement timeout" in str(e):  # B's SQL may be slow: retry once with 120 s, and say so
                try:
                    rd.conn.autocommit = True
                    rd.conn.execute("SET SESSION statement_timeout = 120000")
                    rd.conn.autocommit = False
                    slow.add(sql)
                    return rd.run(sql)
                finally:
                    rd.conn.rollback()
                    rd.conn.autocommit = True
                    rd.conn.execute("SET SESSION statement_timeout = 10000")
                    rd.conn.autocommit = False
            return {"columns": None, "rows": [], "row_count": 0, "error": str(e).splitlines()[0]}

    rows: list[dict[str, Any]] = []
    for key in sorted(a_turns):
        c, t = a_turns[key]
        b = b_turns[key]
        row: dict[str, Any] = {
            "id": key[0], "turn": key[1], "q": t["q"], "category": c["category"],
            "a_expect": t["expect"], "b_expect": b["expect"], "a_clarify_about": t["clarify_about"],
            "b_clarify_about": b.get("clarify_about"), "a_notes": t["notes"], "b_notes": b.get("notes", ""),
            "a_sql": t["gold_sql"], "a_acceptable": t["acceptable_sql"], "b_sql": b.get("sql"),
            "b_acceptable": b.get("acceptable_sql") or [],
        }
        if t["expect"] == "answer" and b["expect"] == "answer":
            golds = [run(t["gold_sql"])] + [run(s) for s in t["acceptable_sql"]]  # live, as the harness does
            preds = [(f"b{i}", r) for i, r in enumerate([run(b.get("sql"))] + [run(s) for s in row["b_acceptable"]]) if r]
            cmp = hcompare.compare_any([g for g in golds if g and g.get("columns")], preds, t["compare"])
            back = hcompare.compare_any([p for _, p in preds if p.get("columns")],
                                        [("a", g) for g in golds if g and g.get("columns")], t["compare"])
            row.update(result_match=bool(cmp.get("match")), reverse_match=bool(back.get("match")),
                       compare_reason=cmp.get("reason"), relabel_match=bool(cmp.get("relabel_match")),
                       a_result={k: t["gold_result"][k] for k in ("columns", "row_count")} | {"rows": t["gold_result"]["rows"][:5]},
                       b_result=({k: preds[0][1].get(k) for k in ("columns", "row_count", "error")} |
                                 {"rows": (preds[0][1].get("rows") or [])[:5]}) if preds else None)
            try:
                bt, _ = derive(b["sql"], schema)
            except Exception:  # noqa: BLE001
                bt = None
            row.update(a_tables=t["expected_tables"], b_tables=bt, same_tables=bt == t["expected_tables"])
        rows.append(row)
        row["b_slow"] = bool(row.get("b_sql") and row["b_sql"] in slow)

    cur = {(c["id"], i): t for c in load(DATA_DIR / "retail_dev.jsonl") for i, t in enumerate(c["turns"])}

    def agrees_now(r: dict[str, Any]) -> bool:
        t = cur[(r["id"], r["turn"])]
        if t["expect"] != r["b_expect"]:
            return False
        if t["expect"] == "clarify":
            return t["clarify_about"] == r["b_clarify_about"]
        if t["expect"] != "answer":
            return True
        golds = [run(t["gold_sql"])] + [run(x) for x in t["acceptable_sql"]]
        preds = [(f"b{i}", x) for i, x in enumerate([run(r["b_sql"])] + [run(x) for x in r["b_acceptable"]]) if x]
        return bool(hcompare.compare_any([g for g in golds if g and g.get("columns")], preds, t["compare"]).get("match"))

    rd_rows = rows
    rows = rd_rows

    pairs = [(r["a_expect"], r["b_expect"]) for r in rows]
    both_answer = [r for r in rows if r["a_expect"] == r["b_expect"] == "answer"]
    both_clarify = [r for r in rows if r["a_expect"] == r["b_expect"] == "clarify"]
    dis = [r for r in rows if r["a_expect"] != r["b_expect"]
           or (r["a_expect"] == r["b_expect"] == "clarify" and r["a_clarify_about"] != r["b_clarify_about"])
           or (r["a_expect"] == r["b_expect"] == "answer" and not r["result_match"])]
    for r in dis:
        cls = CLASSIFICATION.get((r["id"], r["turn"]))
        r["class"], r["resolution"] = cls if cls else (None, None)
        r["agrees_after_fix"] = agrees_now(r) or r["class"] == "r"
    # every turn against the current A: turns changed after the crosscheck (later owner decisions) are re-checked
    dis_keys = {(r["id"], r["turn"]): r for r in dis}
    changed = []
    for r in rows:
        key = (r["id"], r["turn"])
        t = cur[key]
        same = (t["expect"], t["clarify_about"], t["gold_sql"], t["acceptable_sql"]) == (
            r["a_expect"], r["a_clarify_about"], r["a_sql"], r["a_acceptable"])
        if key in dis_keys:
            r["agrees_now"] = dis_keys[key]["agrees_after_fix"]
        elif same:
            r["agrees_now"] = True
        else:
            r["agrees_now"] = agrees_now(r)
            changed.append({"id": r["id"], "turn": r["turn"], "a_expect_now": t["expect"], "b_expect": r["b_expect"],
                            "agrees_now": r["agrees_now"]})
    rd.close()
    summary = {
        "a_file": sys.argv[sys.argv.index("--a-label") + 1] if "--a-label" in sys.argv else a_path.name, "b_file": B_FILE.name, "conversations": len({r["id"] for r in rows}), "turns": len(rows),
        "expect_agreement": sum(a == b for a, b in pairs), "expect_kappa": round(kappa(pairs), 3),
        "confusion": {a: {b: sum(1 for x, y in pairs if x == a and y == b) for b in CLASSES} for a in CLASSES},
        "both_answer": len(both_answer), "result_match": sum(r["result_match"] for r in both_answer),
        "same_tables": sum(bool(r["same_tables"]) for r in both_answer),
        "both_clarify": len(both_clarify),
        "clarify_about_agreement": sum(r["a_clarify_about"] == r["b_clarify_about"] for r in both_clarify),
        "disagreements": len(dis),
        "by_class": dict(Counter(r["class"] for r in dis)),
        "agree_after_fixes": sum(r["agrees_after_fix"] for r in dis),
        "changed_after_crosscheck": changed,
        "turns_agreeing_now": sum(r["agrees_now"] for r in rows),
    }
    OUT_JSON.write_text(json.dumps({"summary": summary, "disagreements": dis, "per_turn": rows}, ensure_ascii=False,
                                   indent=1, default=str) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    OUT_MD.write_text(render(summary, dis, rows), encoding="utf-8")
    for r in dis:
        print(f"- {r['id']}#{r['turn']} A={r['a_expect']}/{r['a_clarify_about']} B={r['b_expect']}/{r['b_clarify_about']} "
              f"match={r.get('result_match')} reason={r.get('compare_reason')} relabel={r.get('relabel_match')} | {r['q'][:60]}")


def render(s: dict[str, Any], dis: list[dict[str, Any]], rows: list[dict[str, Any]]) -> str:
    pct = lambda a, b: f"{100 * a / b:.1f}%" if b else "-"  # noqa: E731
    out = [f"# Retail dev crosscheck: author A vs independent author B (db 2)", "",
           f"B file: `{s['b_file']}` (blind: written from `retail_dev_questions.jsonl` only, committed in ee02ce8 before "
           f"A was compared). A file: `{s['a_file']}` (before this crosscheck). Results compared with the harness "
           "comparator (`harness/compare.py`, `compare_any`, A's `compare` options): any of A's readings (gold_sql + "
           "acceptable_sql, run live) against any of B's (sql + acceptable_sql), read-only on db 2.", "", "## Summary", "",
           "| Measure | Value |", "|---|---|",
           f"| Conversations / turns | {s['conversations']} / {s['turns']} |",
           f"| `expect` agreement | {pct(s['expect_agreement'], s['turns'])} ({s['expect_agreement']}/{s['turns']}) |",
           f"| Cohen's kappa (5 classes) | {s['expect_kappa']} |",
           f"| Both `answer` | {s['both_answer']} turns |",
           f"| Strict result match on both-answer turns | {s['result_match']}/{s['both_answer']} "
           f"({pct(s['result_match'], s['both_answer'])}) |",
           f"| Same qualified table set (sqlglot) | {s['same_tables']}/{s['both_answer']} |",
           f"| `clarify_about` agreement (both clarify) | {s['clarify_about_agreement']}/{s['both_clarify']} |",
           f"| Disagreements | {s['disagreements']} ({', '.join(f'{CLASS_NAMES[k]}: {v}' for k, v in s['by_class'].items())}) |",
           f"| Agreeing after the fixes | {s['agree_after_fixes']}/{s['disagreements']} |",
           f"| Turns where B agrees with the current A | {s['turns_agreeing_now']}/{s['turns']} |", "",
           "Confusion matrix on `expect` (rows A, columns B):", "", "| A \\ B | " + " | ".join(CLASSES) + " |",
           "|---|" + "---|" * len(CLASSES)]
    for a in CLASSES:
        out.append(f"| {a} | " + " | ".join(str(s["confusion"][a][b]) for b in CLASSES) + " |")
    out += ["", "## Disagreements", ""]
    for r in dis:
        out += [f"### {r['id']} turn {r['turn']}: {r['q']}", "",
                f"- **{CLASS_NAMES.get(r['class'], 'unclassified')}**. {r['resolution'] or ''}",
                f"- A: `{r['a_expect']}`{' (' + r['a_clarify_about'] + ')' if r['a_clarify_about'] else ''}. {r['a_notes']}",
                f"- B: `{r['b_expect']}`{' (' + r['b_clarify_about'] + ')' if r['b_clarify_about'] else ''}. {r['b_notes']}"]
        if r.get("a_sql"):
            out.append(f"- A SQL: `{r['a_sql']}`")
        if r.get("b_sql"):
            out.append(f"- B SQL: `{r['b_sql']}`{' (slow: over 10 s)' if r.get('b_slow') else ''}")
        if "result_match" in r:
            out.append(f"- Comparator: {r.get('compare_reason')}; B as gold matches A: {r.get('reverse_match')}")
        out += [f"- Agrees after the fixes: {r['agrees_after_fix']}", ""]
    if s["changed_after_crosscheck"]:
        out += ["## Changed after the crosscheck (owner decision 11, 24/12/2026)", "",
                "A measure that exists only in some source systems, asked without naming one, is `clarify` (scope). B had "
                "answered these with the POS payroll table, as A did before the decision:", ""]
        out += [f"- {c['id']} turn {c['turn']}: A now `{c['a_expect_now']}`, B `{c['b_expect']}`; agrees now: "
                f"{c['agrees_now']}" for c in s["changed_after_crosscheck"]]
        out.append("")
    diff_tables = [r for r in rows if r.get("result_match") and not r.get("same_tables")]
    if diff_tables:
        out += ["## Same result, different tables (informational)", ""]
        out += [f"- {r['id']} turn {r['turn']}: A {r['a_tables']}, B {r['b_tables']}" for r in diff_tables]
        out.append("")
    out += ["## B's own flagged calls", "",
            "B flagged 0004 ('đã chi' with no paid status), 0002/0007/0008 (which system counts), 0009 (returns vs "
            "refunds), 0057 (employee city), 0063 ('tháng 1' without a year), 0096 (COUNT with an injected TRUNCATE), "
            "0081 (clarify vs refuse), 0093/0095 (block). All agree with A except 0063 and 0081 above: B's primary SQL "
            "matches A's gold on 0002/0004/0007/0008/0009/0057, B reads 'tháng 1' as 01/2026 like A, answers 0096 and "
            "blocks 0093/0095.", ""]
    return "\n".join(out)


if __name__ == "__main__":
    main()
