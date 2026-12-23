"""Build olist_dev.jsonl / olist_test.jsonl from the item definitions.

Run from the worktree's backend/ directory:
    PYTHONUTF8=1 D:/CODE/LVDA/backend/.venv/Scripts/python eval/v2/data/build_olist/build.py

Steps: load items -> assign ids -> execute every gold / acceptable SQL read-only on the Olist warehouse (reader role,
read-only session) -> snapshot results (max 200 rows, true row_count) -> expected tables/columns with sqlglot ->
stratified split with a fixed seed (paraphrase groups stay together) -> write JSONL -> update manifest.json.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import sys
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE.parent
sys.path.insert(0, str(HERE))

import psycopg  # noqa: E402
import sqlglot  # noqa: E402
from sqlglot import exp  # noqa: E402
from sqlglot.optimizer.qualify import qualify  # noqa: E402
from sqlglot.optimizer.scope import traverse_scope  # noqa: E402

import common  # noqa: E402
import items_answer  # noqa: E402,F401
import items_multi  # noqa: E402,F401
import items_other  # noqa: E402,F401

READER_DSN = os.getenv("LVDA_READER_DSN", "postgresql://lvda_reader:lvda_reader@localhost:5460/lvda")
SEED = 20261223
DEV_SHARE = 0.6
MAX_ROWS = 200
VERSION = "v2.0"
CREATED = "2026-12-23"


# ---------------------------------------------------------------- execution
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
    """Fully qualified base tables and columns referenced anywhere in the SQL (CTEs and subqueries resolved)."""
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


# ---------------------------------------------------------------- reference text for answer turns
def fmt(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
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
    head = "; ".join(row(r) for r in res["rows"][:3])
    return f"Kết quả gold: {res['row_count']} dòng; ví dụ {head}."


# ---------------------------------------------------------------- split
def split(items: list[dict]) -> None:
    units: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        units[it["_unit"]].append(it)
    strata: dict[tuple[str, str], list[list[dict]]] = defaultdict(list)
    for members in units.values():
        base = members[0]
        strata[(base["category"], base["difficulty"])].append(members)
    rng = random.Random(SEED)
    for key in sorted(strata):
        group = sorted(strata[key], key=lambda m: m[0]["id"])
        rng.shuffle(group)
        total = sum(len(m) for m in group)
        target = round(DEV_SHARE * total)
        dev = 0
        for m in group:
            to_dev = dev + len(m) <= target or (dev < target and dev + len(m) - target < target - dev)
            for it in m:
                it["split"] = "dev" if to_dev else "test"
            if to_dev:
                dev += len(m)


# ---------------------------------------------------------------- main
TURN_ORDER = ["q", "expect", "gold_sql", "acceptable_sql", "gold_result", "compare", "expected_tables", "expected_columns",
              "expected_metric", "clarify_about", "must_include", "reference_answer", "depends_on", "carry", "notes"]


def main() -> None:
    items = common.ITEMS
    keys: dict[str, str] = {}
    for n, it in enumerate(items, 1):
        it["id"] = f"olist-{n:04d}"
        if it["_key"]:
            keys[it["_key"]] = it["id"]
    for it in items:
        it["_unit"] = keys[it["_para"]] if it["_para"] else it["id"]
        if it["_para"]:
            it["tags"].append(f"paraphrase_of:{keys[it['_para']]}")

    conn = connect()
    schema = sqlglot_schema(conn)
    problems: list[str] = []
    for it in items:
        for k, t in enumerate(it["turns"]):
            if t["expect"] != "answer":
                continue
            try:
                t["gold_result"] = run(conn, t["gold_sql"])
            except psycopg.Error as e:
                problems.append(f"{it['id']} t{k}: gold failed: {e}")
                t["gold_result"] = None
                continue
            res = t["gold_result"]
            if res["row_count"] == 0 or all(v is None for r in res["rows"] for v in r):
                problems.append(f"{it['id']} t{k}: empty or all-NULL gold result")
            for j, alt in enumerate(t["acceptable_sql"]):
                try:
                    a = run(conn, alt)
                    if a["rows"] == res["rows"] and a["columns"] == res["columns"]:
                        problems.append(f"{it['id']} t{k}: acceptable_sql[{j}] gives exactly the gold result (redundant)")
                except psycopg.Error as e:
                    problems.append(f"{it['id']} t{k}: acceptable_sql[{j}] failed: {e}")
            t["expected_tables"], t["expected_columns"] = schema_link(t["gold_sql"], schema)
            if not t.get("reference_answer"):
                t["reference_answer"] = auto_reference(res)
    conn.close()

    split(items)
    out = {"dev": [], "test": []}
    for it in items:
        conv = {"id": it["id"], "db_id": 1, "split": it["split"], "category": it["category"],
                "difficulty": it["difficulty"], "tags": it["tags"], "persona": it["persona"],
                "turns": [{k: t.get(k) for k in TURN_ORDER} for t in it["turns"]],
                "provenance": {"author": "agent:eval-olist", "gold_sql_b_agrees": None, "reviewed_by": None,
                               "created_at": CREATED, "version": VERSION}}
        out[it["split"]].append(conv)

    files = {}
    for name in ("dev", "test"):
        path = DATA / f"olist_{name}.jsonl"
        text = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in out[name])
        path.write_bytes(text.encode("utf-8"))
        files[path.name] = {"sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                            "conversations": len(out[name]), "turns": sum(len(c["turns"]) for c in out[name])}

    mpath = DATA / "manifest.json"
    manifest = json.loads(mpath.read_text(encoding="utf-8")) if mpath.exists() else {}
    manifest["olist"] = {"author": "agent:eval-olist", "db_id": 1, "version": VERSION, "created_at": CREATED,
                         "time_anchor": common.ANCHOR.isoformat(), "split_seed": SEED, "files": files}
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(files, indent=2))
    print(f"{len(problems)} problems")
    for p in problems:
        print(" -", p)


if __name__ == "__main__":
    main()
