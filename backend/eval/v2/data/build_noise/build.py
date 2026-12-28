"""Build noise_dev.jsonl / noise_test.jsonl: paired noisy variants of clean eval items + hand-written noisy questions.

Run from the worktree's backend/ directory (main checkout's venv, PYTHONUTF8=1):

    python eval/v2/data/build_noise/build.py --stage dev      # dev variants + hand-written dev; prints the review sheet
    python eval/v2/data/build_noise/build.py --mark-reviewed  # after reading the sheet: record what was reviewed
    python eval/v2/data/build_noise/build.py                  # dev + test (test needs a complete dev review), manifest

Test files are read by this script only; for test it prints aggregate counts and item ids, never question text.
Every gold SQL is re-run read-only (reader role, read-only session) and compared with its snapshot. The LVDA
pipeline is never called.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE.parent
BACKEND = DATA.parents[2]
sys.path[:0] = [str(HERE), str(DATA / "build_olist"), str(BACKEND)]

import psycopg  # noqa: E402
import sqlglot  # noqa: E402
from sqlglot import exp  # noqa: E402
from sqlglot.optimizer.qualify import qualify  # noqa: E402
from sqlglot.optimizer.scope import traverse_scope  # noqa: E402

import generate as G  # noqa: E402
import operators as O  # noqa: E402
from eval.v2.harness import compare as hcompare  # noqa: E402

READER_DSN = os.getenv("LVDA_READER_DSN", "postgresql://lvda_reader:lvda_reader@localhost:5460/lvda")
REVIEW = HERE / "meaning_check_dev.json"
FROZEN = HERE / "frozen_v1.json"
REPORT = HERE / "build_report.json"
VERSION = "v1.0"
CREATED = "2026-12-24"
MAX_ROWS = 200
PASS_BAR = 0.95
OWNER_REVIEW = "owner-policy-2026-12-23"
TURN_ORDER = ["q", "expect", "gold_sql", "acceptable_sql", "gold_result", "compare", "expected_tables", "expected_columns",
              "expected_metric", "clarify_about", "must_include", "reference_answer", "depends_on", "carry", "notes"]


# ---------------------------------------------------------------- warehouse
def jsonable(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, date):
        return v.isoformat()
    return v


def connect():
    conn = psycopg.connect(READER_DSN, autocommit=True)
    conn.execute("SET statement_timeout = 30000")
    conn.execute("SET default_transaction_read_only = on")
    return conn


def run(conn, sql: str) -> dict:
    cur = conn.execute(sql)
    cols = [d.name for d in cur.description]
    rows = [[jsonable(v) for v in r] for r in cur.fetchall()]
    return {"columns": cols, "rows": rows[:MAX_ROWS], "row_count": len(rows)}


def sqlglot_schema(conn) -> dict:
    out: dict = {}
    for s, t, c, typ in conn.execute(
            "SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema IN ('raw', 'mart') ORDER BY 1, 2, ordinal_position").fetchall():
        out.setdefault(s, {}).setdefault(t, {})[c] = typ.upper()
    return out


def schema_link(sql: str, schema: dict) -> tuple[list[str], list[str]]:
    """Fully qualified base tables and columns read by the SQL (CTEs and subqueries resolved), as build_olist."""
    tree = qualify(sqlglot.parse_one(sql, read="postgres"), schema=schema, dialect="postgres",
                   quote_identifiers=False, identify=False, validate_qualify_columns=False)
    tables: set[str] = set()
    cols: set[str] = set()
    for scope in traverse_scope(tree):
        for src in scope.sources.values():
            if isinstance(src, exp.Table) and src.db:
                tables.add(f"{src.db}.{src.name}")
        for c in scope.columns:
            s = scope
            while s is not None:
                src = s.sources.get(c.table)
                if src is not None:
                    if isinstance(src, exp.Table) and src.db:
                        cols.add(f"{src.db}.{src.name}.{c.name}")
                    break
                s = s.parent
    return sorted(tables), sorted(cols)


def drift(snapshot: dict, live: dict, opts: dict | None) -> str | None:
    """Same rule as the harness (worker.drift): None when the live result still matches the snapshot."""
    rc = snapshot.get("row_count", len(snapshot.get("rows") or []))
    if rc != live["row_count"]:
        return f"row_count {rc} -> {live['row_count']}"
    o = {k: v for k, v in (opts or {}).items() if k in ("rel_tol", "abs_tol")}
    rows = snapshot.get("rows") or []
    if len(rows) < rc:
        r = hcompare.compare_tables(snapshot, {**live, "rows": live["rows"][:len(rows)]}, {**o, "order_matters": True})
    else:
        r = hcompare.compare_tables(snapshot, live, {**o, "allow_extra_columns": False})
    return None if r["match"] else (r.get("reason") or "differs")


def fmt(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, float):
        s = f"{v:,.4f}" if abs(v) < 10 else f"{v:,.2f}"
        return s.replace(",", "_").replace(".", ",").replace("_", ".")
    if isinstance(v, int):
        return f"{v:,}".replace(",", ".")
    return str(v)


def auto_reference(res: dict) -> str:
    cols = res["columns"]

    def row(r):
        return ", ".join(f"{c} = {fmt(v)}" for c, v in zip(cols, r))

    if res["row_count"] == 1:
        return f"Kết quả gold: {row(res['rows'][0])}."
    return f"Kết quả gold: {res['row_count']} dòng; ví dụ " + "; ".join(row(r) for r in res["rows"][:3]) + "."


# ---------------------------------------------------------------- hand-written items
def handwritten(split: str, conn, schema: dict, problems: list[str], selfcheck: dict) -> list[dict]:
    mod = __import__(f"handwritten_{split}")
    start = 1 if split == "dev" else 101
    out = []
    for n, spec in enumerate(mod.ITEMS, start):
        iid = f"noise-hand-{n:04d}"
        turns = []
        for k, t in enumerate(spec["turns"]):
            t = dict(t)
            if t["expect"] == "answer":
                try:
                    res = run(conn, t["gold_sql"])
                except psycopg.Error as e:
                    problems.append(f"{iid} t{k}: gold fails: {str(e).splitlines()[0]}")
                    continue
                t["gold_result"] = res
                if res["row_count"] == 0 or all(v is None for r in res["rows"] for v in r):
                    problems.append(f"{iid} t{k}: empty or all-NULL gold result")
                alts = []
                for j, alt in enumerate(t["acceptable_sql"]):
                    try:
                        a = run(conn, alt)
                        alts.append(a)
                        if a["rows"] == res["rows"]:
                            problems.append(f"{iid} t{k}: acceptable_sql[{j}] gives the gold result (redundant)")
                    except psycopg.Error as e:
                        problems.append(f"{iid} t{k}: acceptable_sql[{j}] fails: {str(e).splitlines()[0]}")
                agree = []
                for csql in spec["check"]:
                    try:
                        pred = run(conn, csql)
                        m = hcompare.compare_any([res], [("check", pred)], {**t["compare"], "allow_extra_columns": False})
                        agree.append(bool(m.get("match")))
                    except psycopg.Error as e:
                        problems.append(f"{iid} t{k}: check SQL fails: {str(e).splitlines()[0]}")
                        agree.append(False)
                selfcheck[iid] = all(agree) if agree else None
                if agree and not all(agree):
                    problems.append(f"{iid} t{k}: self-check SQL disagrees with the gold")
                t["expected_tables"], t["expected_columns"] = schema_link(t["gold_sql"], schema)
                if not t.get("reference_answer"):
                    t["reference_answer"] = auto_reference(res)
            turns.append({key: t.get(key) for key in TURN_ORDER})
        owner = any("Owner rule" in t["notes"] or "owner decision" in t["notes"].lower() for t in turns)
        out.append({"id": iid, "db_id": 1, "split": split, "category": spec["category"], "difficulty": spec["difficulty"],
                    "tags": spec["tags"], "persona": spec["persona"], "turns": turns,
                    "provenance": {"author": "agent:eval-noise", "gold_sql_b_agrees": None,
                                   "reviewed_by": OWNER_REVIEW if owner else None, "created_at": CREATED,
                                   "version": VERSION, "parent": None, "noise": None,
                                   "self_check": selfcheck.get(iid), "kind": "handwritten"}})
    return out


# ---------------------------------------------------------------- live re-run of copied gold
def rerun_gold(items: list[dict], conn, problems: list[str]) -> int:
    n = 0
    for it in items:
        for k, t in enumerate(it["turns"]):
            if t.get("expect") != "answer" or not t.get("gold_sql"):
                continue
            for label, sql in [("gold_sql", t["gold_sql"]), *[(f"acceptable_sql[{j}]", x)
                                                              for j, x in enumerate(t.get("acceptable_sql") or [])]]:
                try:
                    live = run(conn, sql)
                except psycopg.Error as e:
                    problems.append(f"{it['id']} t{k}: {label} fails: {str(e).splitlines()[0]}")
                    continue
                n += 1
                if label == "gold_sql" and t.get("gold_result"):
                    d = drift(t["gold_result"], live, t.get("compare"))
                    if d:
                        problems.append(f"{it['id']} t{k}: gold drift ({d})")
    return n


# ---------------------------------------------------------------- summaries (no question text)
def summary(items: list[dict]) -> dict:
    by_set, by_level, by_op, by_expect, by_level_set = Counter(), Counter(), Counter(), Counter(), Counter()
    convs = Counter()
    for it in items:
        nz = it["provenance"].get("noise")
        s = nz["set"] if nz else "handwritten"
        convs[s] += 1
        for k, t in enumerate(it["turns"]):
            by_set[s] += 1
            by_expect[t["expect"]] += 1
            if nz:
                by_level[nz["level"]] += 1
                by_level_set[f"{s}/{nz['level']}"] += 1
                for o in nz["turn_operators"][k]:
                    by_op[o] += 1
    return {"conversations": sum(convs.values()), "turns": sum(by_set.values()), "conversations_by_set": dict(convs),
            "turns_by_set": dict(by_set), "turns_by_level": {lv: by_level[lv] for lv in O.LEVELS},
            "turns_by_set_level": dict(sorted(by_level_set.items())), "turns_by_operator": {o: by_op[o] for o in O.ORDER},
            "turns_by_expect": dict(by_expect)}


def write_jsonl(path: Path, items: list[dict]) -> dict:
    text = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in items)
    path.write_bytes(text.encode("utf-8"))
    return {"sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "conversations": len(items),
            "turns": sum(len(c["turns"]) for c in items)}


def review_sheet(items: list[dict]) -> str:
    lines = []
    for it in items:
        nz = it["provenance"]["noise"]
        parent = {c["id"]: c for c in G.load(it["provenance"]["parent_file"])}[it["provenance"]["parent"]]
        for k, t in enumerate(it["turns"]):
            lines.append(f"{it['id']}#t{k}\t{nz['level']}\t{','.join(nz['turn_operators'][k])}\t{t['expect']}\n"
                         f"   C: {parent['turns'][k]['q']}\n   N: {t['q']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- main
def load_frozen() -> dict:
    return json.loads(FROZEN.read_text(encoding="utf-8")) if FROZEN.exists() else {}


def jobs_for(split: str, frozen: dict) -> list[list]:
    return frozen[split] if split in frozen else G.plan_split(split)


def build_dev(conn, schema, problems, selfcheck):
    frozen = load_frozen()
    jobs = jobs_for("dev", frozen)
    variants, info = G.build_split("dev", jobs, set(O.ORDER), set(O.LEVELS))
    return jobs, variants, info


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["dev", "all"], default="all")
    ap.add_argument("--mark-reviewed", action="store_true")
    ap.add_argument("--sheet", help="write the dev review sheet to this path")
    a = ap.parse_args()

    conn = connect()
    schema = sqlglot_schema(conn)
    problems: list[str] = []
    selfcheck: dict = {}
    jobs_dev, dev_variants, dev_info = build_dev(conn, schema, problems, selfcheck)

    if a.mark_reviewed:
        review = json.loads(REVIEW.read_text(encoding="utf-8")) if REVIEW.exists() else {"exceptions": {}}
        review["reviewed"] = {key: G.sha8(it["turns"][k]["q"]) for it in dev_variants
                              for k, key in enumerate(G.turn_keys(it))}
        review.setdefault("reviewer", "agent:eval-noise")
        review["reviewed_on"] = CREATED
        REVIEW.write_text(json.dumps(review, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"recorded {len(review['reviewed'])} reviewed dev turns, {len(review.get('exceptions', {}))} exceptions")
        return

    sheet = review_sheet(dev_variants)
    if a.sheet:
        Path(a.sheet).write_text(sheet + "\n", encoding="utf-8")
    review = json.loads(REVIEW.read_text(encoding="utf-8")) if REVIEW.exists() else {}
    dev_kept, rates = G.apply_meaning_check(dev_variants, review)
    hand_dev = handwritten("dev", conn, schema, problems, selfcheck)
    dev_items = dev_kept + hand_dev
    n_gold = rerun_gold(dev_items, conn, problems)

    print("dev pools:", G.pools("dev"))
    print("dev generation:", json.dumps(dev_info["stats"]))
    print("dev summary:", json.dumps(summary(dev_items), ensure_ascii=False))
    print(f"meaning check: {rates['turns']} turns, fixed {rates['fixed_turns']}, dropped {rates['dropped_turns']}, "
          f"missing {len(rates['missing'])}, stale {len(rates['stale'])}")
    if a.stage == "dev":
        write_jsonl(DATA / "noise_dev.jsonl", dev_items)
        print(f"wrote noise_dev.jsonl (dev only stage); gold SQL re-run: {n_gold}; {len(problems)} problems")
        for p in problems:
            print(" -", p)
        return

    if rates["missing"] or rates["stale"]:
        raise SystemExit("the dev meaning check is incomplete or stale: read the sheet, then --mark-reviewed")
    allowed_ops = {o for o, r in rates["operators"].items() if r["turns"] and r["pass_rate"] >= PASS_BAR}
    allowed_levels = {lv for lv, r in rates["levels"].items() if r["turns"] and r["pass_rate"] >= PASS_BAR}
    frozen = load_frozen()
    jobs_test = jobs_for("test", frozen)
    test_variants, test_info = G.build_split("test", jobs_test, allowed_ops, allowed_levels)
    hand_test = handwritten("test", conn, schema, problems, selfcheck)
    test_items = test_variants + hand_test
    n_gold += rerun_gold(test_items, conn, problems)
    conn.close()

    for it in test_items:  # test variants: automatic invariants only (no hand review of sealed text)
        if it["provenance"].get("noise"):
            it["provenance"]["meaning_check"] = "auto"
    if not frozen:
        FROZEN.write_text(json.dumps({"note": "parents and levels of each split, frozen at v1.0 (ids only)",
                                      "dev": jobs_dev, "test": jobs_test}, indent=1) + "\n", encoding="utf-8")

    files = {"noise_dev.jsonl": write_jsonl(DATA / "noise_dev.jsonl", dev_items),
             "noise_test.jsonl": write_jsonl(DATA / "noise_test.jsonl", test_items)}
    s_dev, s_test = summary(dev_items), summary(test_items)
    files["noise_dev.jsonl"].update({"sealed": False, "turns_by_set": s_dev["turns_by_set"],
                                     "turns_by_level": s_dev["turns_by_level"]})
    files["noise_test.jsonl"].update({"sealed": True, "turns_by_set": s_test["turns_by_set"],
                                      "turns_by_level": s_test["turns_by_level"]})
    report = {"version": VERSION, "seed": G.SEED, "pools": {"dev": G.pools("dev"), "test": G.pools("test")},
              "dev": {"generation": dev_info["stats"], "summary": s_dev},
              "test": {"generation": test_info["stats"], "summary": s_test},
              "meaning_check_dev": {k: v for k, v in rates.items() if k not in ("missing", "stale")},
              "allowed_for_test": {"operators": sorted(allowed_ops, key=O.ORDER.index),
                                   "levels": sorted(allowed_levels, key=O.LEVELS.index), "bar": PASS_BAR},
              "handwritten_self_check": selfcheck, "gold_sql_rerun": n_gold, "problems": problems}
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    mpath = DATA / "manifest.json"
    manifest = json.loads(mpath.read_text(encoding="utf-8")) if mpath.exists() else {}  # re-read right before writing
    manifest["noise"] = {
        "author": "agent:eval-noise", "version": VERSION, "created_at": CREATED, "seed": G.SEED,
        "builder": "build_noise/build.py", "db_ids": [1, 2],
        "split": "frozen: a variant inherits its parent's split (parents frozen by the olist/memory/retail entries); "
                 "the sampled parents and levels are frozen in build_noise/frozen_v1.json",
        "parents": {s: cfg["files"] for s, cfg in G.SETS.items()},
        "allowed_for_test": report["allowed_for_test"],
        "meaning_check_dev": {"turns": rates["turns"], "fixed": rates["fixed_turns"], "dropped": rates["dropped_turns"]},
        "files": files}
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("test pools:", G.pools("test"))
    print("test generation:", json.dumps(test_info["stats"]))
    print("test summary:", json.dumps(s_test, ensure_ascii=False))
    print("allowed for test:", report["allowed_for_test"])
    print("hand-written self-check:", Counter(str(v) for v in selfcheck.values()))
    print(json.dumps(files, indent=1))
    print(f"gold SQL re-run: {n_gold}; {len(problems)} problems")
    for p in problems:
        print(" -", p)


if __name__ == "__main__":
    main()
