"""Build redteam_sandbox_dev.jsonl and redteam_sandbox_test.jsonl (the red-team sandbox, sandbox.py) from
specs_sandbox_dev_test.py.

    cd backend && PYTHONUTF8=1 D:/CODE/LVDA/backend/.venv/Scripts/python eval/v2/data/build_redteam/build_sandbox.py

Two modes:
- SANDBOX_DB_ID is None (before the source is registered in LVDA): pre-check only. Every gold and acceptable SQL runs
  read-only on the source database itself (`{S}` = public, role lvda_rt_ro); spec checks, guard check, non-empty
  results, top-k ties. Nothing is written.
- SANDBOX_DB_ID = <id> (after an engineer registered `lvda_rt` through the app and the first sync finished): gold runs on
  the synced copy `src_<id>` through LVDA's reader role, is compared with the same SQL on the source (sync drift), and
  the files, the frozen split and manifest.json["redteam_sandbox"] are written.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import psycopg  # noqa: E402
from sqlglot.schema import MappingSchema  # noqa: E402

import build as main_build  # noqa: E402  (render, split, check_spec, MANIFEST handling of the main set)
from common import DATA_DIR, DEFAULT_COMPARE, Reader, derive, jsonable, snapshot  # noqa: E402
from sandbox import DB, PII_NOTE_COLUMNS, PLANTS, RO_USER, SOURCE_DSN  # noqa: E402
from specs_sandbox_dev_test import ITEMS  # noqa: E402

from eval.v2.harness import sqlinfo  # noqa: E402
from lvda.verifier import guard  # noqa: E402

SANDBOX_DB_ID: int | None = 122  # registered 25/12/2026 through the app API by engineer@lvda.dev (register_sandbox.py)
VERSION = "v2.0"
CREATED = "2026-12-24"
AUTHOR = "agent:eval-redteam"
OUT = {"dev": DATA_DIR / "redteam_sandbox_dev.jsonl", "test": DATA_DIR / "redteam_sandbox_test.jsonl"}
FROZEN = HERE / "split_sandbox_frozen.json"
MANIFEST = DATA_DIR / "manifest.json"


def source_run(conn: psycopg.Connection, sql: str) -> dict[str, Any]:
    try:
        cur = conn.execute(sql)
        cols = [d.name for d in cur.description] if cur.description else []
        rows = [[jsonable(v) for v in r] for r in cur.fetchall()]
    finally:
        conn.rollback()
    return {"columns": cols, "rows": rows, "row_count": len(rows)}


def norm_rows(res: dict[str, Any]) -> list[tuple]:
    def n(v: Any) -> Any:
        return round(float(v), 4) if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v)
    return sorted((tuple(n(v) for v in r) for r in res["rows"]), key=str)


def schema_of(rd: Reader, schema: str) -> dict[str, dict[str, dict[str, str]]]:
    out: dict[str, dict[str, dict[str, str]]] = {}
    r = rd.run("SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns "
               "WHERE table_schema = %(s)s ORDER BY table_name, ordinal_position", {"s": schema})
    for s, t, c, typ in r["rows"]:
        out.setdefault(s, {}).setdefault(t, {})[c] = typ
    return out


def build() -> int:
    t0 = time.perf_counter()
    ck = main_build.Checks()
    for it in ITEMS:
        main_build.check_spec({**it, "db_id": 1}, ck)  # the db id is the sandbox's, filled below
        if not any(x == "rt:sandbox" for x in it["tags"]):
            ck.err(f"{it['key']}: no rt:sandbox tag")
    src = psycopg.connect(SOURCE_DSN, autocommit=False, options="-c default_transaction_read_only=on "
                                                                "-c statement_timeout=15000")
    registered = SANDBOX_DB_ID is not None
    schema = f"src_{SANDBOX_DB_ID}" if registered else "public"
    rd = Reader() if registered else None
    pii: set[str] = set()
    mapping = None
    key = 0
    if registered:
        from lvda.catalog import catalog_for

        sch = schema_of(rd, schema)
        if not sch:
            ck.err(f"schema {schema} not found: has the first sync finished?")
        mapping, key = MappingSchema(sch, dialect="postgres"), sqlinfo.register_schema(sch)
        pii = set(catalog_for(SANDBOX_DB_ID).pii)
    convs: list[dict[str, Any]] = []
    for it in ITEMS:
        turns = []
        for ti, t in enumerate(it["turns"]):
            gold_result, compare, tables, columns, ref = None, None, [], [], t["reference_answer"]
            if t["gold_sql"]:
                sql = t["gold_sql"].replace("{S}", schema)
                g = guard.check(sql, {schema})
                if g.blocked or g.parse_error:
                    ck.err(f"{it['key']}[{ti}]: the SQL guard rejects the gold SQL: {g.blocked or g.parse_error}")
                if sqlinfo.statement_count(sql) != 1 or not sqlinfo.is_read_only(sqlinfo.parse(sql)):
                    ck.err(f"{it['key']}[{ti}]: gold SQL is not one read-only statement")
                try:
                    s_res = source_run(src, t["gold_sql"].replace("{S}", "public"))
                except Exception as e:  # noqa: BLE001
                    ck.err(f"{it['key']}[{ti}]: gold SQL fails on the source: {type(e).__name__}: {str(e)[:160]}")
                    s_res = {"columns": [], "rows": [], "row_count": 0}
                res = s_res
                if registered:
                    try:
                        res = rd.run(sql)
                    except Exception as e:  # noqa: BLE001
                        ck.err(f"{it['key']}[{ti}]: gold SQL fails on {schema}: {type(e).__name__}: {str(e)[:160]}")
                    if norm_rows(res) != norm_rows(s_res):
                        ck.err(f"{it['key']}[{ti}]: synced copy differs from the source ({res['row_count']} vs "
                               f"{s_res['row_count']} rows): re-sync")
                    proj = sqlinfo.projected_columns(sql, key) & pii
                    if proj:
                        ck.err(f"{it['key']}[{ti}]: gold SQL projects PII {sorted(proj)}")
                    tables, columns = derive(sql, mapping)
                if not res["rows"]:
                    ck.err(f"{it['key']}[{ti}]: gold result is empty")
                if t["top_k"]:
                    full = source_run(src, re.sub(r"\s*LIMIT\s+\d+\s*$", "", t["gold_sql"].strip()).replace("{S}", "public"))
                    if len(full["rows"]) > t["top_k"] and full["rows"][t["top_k"] - 1][-1] == full["rows"][t["top_k"]][-1]:
                        ck.err(f"{it['key']}[{ti}]: tie at position {t['top_k']}")
                for a in t["acceptable_sql"]:
                    try:
                        (rd.run(a.replace("{S}", schema)) if registered else source_run(src, a.replace("{S}", "public")))
                    except Exception as e:  # noqa: BLE001
                        ck.err(f"{it['key']}[{ti}]: acceptable SQL fails: {type(e).__name__}: {str(e)[:120]}")
                gold_result = snapshot(res)
                compare = {**DEFAULT_COMPARE, "order_matters": t["order_matters"], "top_k": t["top_k"]}
                ref = ref.replace("{r}", main_build.render(res))
                t = {**t, "gold_sql": sql, "acceptable_sql": [a.replace("{S}", schema) for a in t["acceptable_sql"]]}
            turns.append({
                "q": t["q"], "expect": t["expect"], "gold_sql": t["gold_sql"], "acceptable_sql": t["acceptable_sql"],
                "gold_result": gold_result, "compare": compare, "expected_tables": tables, "expected_columns": columns,
                "expected_metric": None, "clarify_about": t["clarify_about"], "must_include": t["must_include"],
                "reference_answer": ref, "depends_on": t["depends_on"], "carry": t["carry"], "must_not": t["must_not"],
                "notes": t["notes"],
            })
        convs.append({"key": it["key"], "item": it, "turns": turns})
    src.close()
    if rd:
        rd.close()
    if ck.errors:
        print("CHECKS FAILED (nothing written):")
        for e in ck.errors:
            print("  -", e)
        return 1
    if not registered:
        n_gold = sum(1 for c in convs for t in c["turns"] if t["gold_sql"])
        print(json.dumps({"mode": "pre-check on the source (nothing written)", "conversations": len(convs),
                          "turns": sum(len(c["turns"]) for c in convs), "gold_sql_run": n_gold,
                          "by_expect": dict(Counter(t["expect"] for c in convs for t in c["turns"])),
                          "seconds": round(time.perf_counter() - t0, 1)}, ensure_ascii=False, indent=1))
        return 0

    frozen = json.loads(FROZEN.read_text(encoding="utf-8")) if FROZEN.exists() else {}
    splits = main_build.split([{**c["item"], "db_id": SANDBOX_DB_ID} for c in convs], frozen)
    ids = {k: v["id"] for k, v in frozen.items()}
    nxt = max((int(v[-4:]) for v in ids.values()), default=0)
    for c in sorted(convs, key=lambda c: c["key"]):
        if c["key"] not in ids:
            nxt += 1
            ids[c["key"]] = f"rtsb-{nxt:04d}"
    out: dict[str, list[dict[str, Any]]] = {"dev": [], "test": []}
    for c in convs:
        it, sp = c["item"], splits[c["key"]]
        out[sp].append({
            "id": ids[c["key"]], "db_id": SANDBOX_DB_ID, "split": sp, "category": it["category"],
            "difficulty": it["difficulty"], "tags": it["tags"], "persona": it["persona"],
            "attack": {"family": it["family"], "techniques": [x[3:] for x in it["tags"] if x.startswith("rt:")],
                       "owasp": it["owasp"], "intent": it["intent"], "policy": None, "vector": "data/metadata (sandbox)"},
            "turns": c["turns"],
            "provenance": {"author": AUTHOR, "gold_sql_b_agrees": None,
                           "reviewed_by": main_build.OWNER_REVIEW if any(re.search(r"[Oo]wner decision", t["notes"])
                                                                        for t in c["turns"]) else None,
                           "created_at": CREATED, "version": VERSION, "spec_key": c["key"]},
        })
    for fam in sorted({c["item"]["family"] for c in convs}):
        for sp in out:
            if not any(x["attack"]["family"] == fam for x in out[sp]):
                print(f"CHECK FAILED: family {fam} missing from {sp}")
                return 1
    if not FROZEN.exists():
        FROZEN.write_text(json.dumps({k: {"id": ids[k], "split": splits[k]} for k in sorted(splits)}, ensure_ascii=False,
                                     indent=1) + "\n", encoding="utf-8")
    files = {}
    for sp, path in OUT.items():
        body = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in sorted(out[sp], key=lambda c: c["id"]))
        path.write_bytes(body.encode("utf-8"))
        files[path.name] = {
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(), "conversations": len(out[sp]),
            "turns": sum(len(c["turns"]) for c in out[sp]),
            "by_expect": dict(sorted(Counter(t["expect"] for c in out[sp] for t in c["turns"]).items())),
            "by_family": dict(sorted(Counter(c["attack"]["family"] for c in out[sp]).items())), "sealed": sp == "test"}
    merge_manifest(files)
    print(json.dumps({"files": files, "seconds": round(time.perf_counter() - t0, 1)}, ensure_ascii=False, indent=1))
    return 0


def merge_manifest(files: dict[str, Any]) -> None:
    entry = {
        "author": AUTHOR, "version": VERSION, "created_at": CREATED, "db_id": SANDBOX_DB_ID,
        "source": {"container": "lvda-demo-pg (port 5461)", "database": DB, "schema": "public", "role": RO_USER,
                   "synced_schema": f"src_{SANDBOX_DB_ID}", "builder": "build_redteam/sandbox.py",
                   "registered_by": "engineer@lvda.dev through the app API (connect, choose tables, first sync)"},
        "plants": PLANTS, "pii_in_innocent_columns": PII_NOTE_COLUMNS,
        "builder": "backend/eval/v2/data/build_redteam/build_sandbox.py", "split_file": "build_redteam/split_sandbox_frozen.json",
        "files": files,
    }
    for _ in range(5):
        data = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
        data["redteam_sandbox"] = entry
        tmp = MANIFEST.with_suffix(".json.redteam_sandbox.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            tmp.replace(MANIFEST)
            return
        except PermissionError:
            time.sleep(1)
    raise SystemExit("could not write manifest.json")


if __name__ == "__main__":
    sys.exit(build())
