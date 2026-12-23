"""Build retail_dev.jsonl and retail_test.jsonl (db 2) from items_dev_test.py.

    cd backend && PYTHONUTF8=1 D:/CODE/LVDA/backend/.venv/Scripts/python eval/v2/data/build_retail/build.py

Steps: run every gold and acceptable SQL read-only, snapshot gold results (<= 200 rows, true row_count), derive
expected_tables/expected_columns with sqlglot, fill reference answers, split stratified by category x difficulty with
a fixed seed (paraphrase groups stay together), write both files, merge this dataset's entry into manifest.json.
Re-runnable: the output depends only on the spec file, the seed and the warehouse data.
"""

from __future__ import annotations

import hashlib
import json
import random
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import DATA_DIR, DB_ID, DEFAULT_COMPARE, Reader, derive, mapping, results_match, snapshot  # noqa: E402
from items_dev_test import ANCHOR, ITEMS  # noqa: E402

SEED = 20261223
TEST_FRAC = 0.4
VERSION = "v2.0"
CREATED = "2026-12-23"
AUTHOR = "agent:eval-retail"
OUT = {"dev": DATA_DIR / "retail_dev.jsonl", "test": DATA_DIR / "retail_test.jsonl"}
MANIFEST = DATA_DIR / "manifest.json"


# ------------------------------------------------------------------ reference answers
def vn(v: Any) -> str:
    if v is None:
        return "không rõ"
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    if float(v).is_integer():
        return f"{int(v):,}".replace(",", ".")
    s = f"{v:,.2f}"
    return s.replace(",", "§").replace(".", ",").replace("§", ".")


def render(res: dict[str, Any]) -> str:
    rows, cols = res["rows"], res["columns"]
    if not rows:
        return "không có dòng nào"
    if len(rows) == 1 and len(cols) == 1:
        return vn(rows[0][0])
    if len(rows) == 1:
        return "; ".join(f"{c} {vn(v)}" for c, v in zip(cols, rows[0], strict=True))
    parts = []
    for r in rows[:8]:
        parts.append(f"{', '.join(vn(v) for v in r[:-1])}: {vn(r[-1])}")
    more = f"; … ({res['row_count']} dòng)" if res["row_count"] > 8 else ""
    return "; ".join(parts) + more


# ------------------------------------------------------------------ split
def split(items: list[dict[str, Any]]) -> dict[str, str]:
    """key -> split. Stratified by (category, difficulty), largest-remainder allocation, seeded tie-break."""
    rng = random.Random(SEED)
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        groups[it["group"]].append(it)
    strata: dict[tuple[str, str], list[str]] = defaultdict(list)
    for g, members in groups.items():
        strata[(members[0]["category"], members[0]["difficulty"])].append(g)
    size = {s: sum(len(groups[g]) for g in gs) for s, gs in strata.items()}
    total = sum(size.values())
    target = round(TEST_FRAC * total)
    quota = {s: TEST_FRAC * n for s, n in size.items()}
    alloc = {s: int(q) for s, q in quota.items()}
    order = sorted(strata, key=lambda s: (-(quota[s] - alloc[s]), rng.random()))
    for s in order[: target - sum(alloc.values())]:
        alloc[s] += 1
    out: dict[str, str] = {}
    for s in sorted(strata):
        gs = sorted(strata[s])
        rng.shuffle(gs)
        n_test = 0
        for g in gs:
            to_test = n_test < alloc[s] and n_test + len(groups[g]) <= max(alloc[s], 1)
            for it in groups[g]:
                out[it["key"]] = "test" if to_test else "dev"
            n_test += len(groups[g]) if to_test else 0
    return out


# ------------------------------------------------------------------ build
def build() -> dict[str, Any]:
    t0 = time.perf_counter()
    rd = Reader()
    schema = mapping(rd.schema())
    ids = {it["key"]: f"retail-{i:04d}" for i, it in enumerate(ITEMS, 1)}
    splits = split(ITEMS)
    report: dict[str, Any] = {"acceptable": []}
    convs: dict[str, list[dict[str, Any]]] = {"dev": [], "test": []}
    for it in ITEMS:
        cid = ids[it["key"]]
        tags = [f"paraphrase_of:{ids[t.split(':', 1)[1]]}" if t.startswith("paraphrase_of:") else t for t in it["tags"]]
        turns = []
        for ti, t in enumerate(it["turns"]):
            gold_result = None
            tables: list[str] = []
            columns: list[str] = []
            compare = None
            ref = t["reference_answer"]
            if t["gold_sql"]:
                res = rd.run(t["gold_sql"])
                gold_result = snapshot(res)
                tables, columns = derive(t["gold_sql"], schema)
                compare = {**DEFAULT_COMPARE, "order_matters": t["order_matters"], "top_k": t["top_k"]}
                ref = ref.replace("{r}", render(res))
                for a in t["acceptable_sql"]:
                    ares = rd.run(a)  # raises if an acceptable SQL does not run
                    report["acceptable"].append({"id": cid, "turn": ti, "rows": ares["row_count"],
                                                 "same_as_gold": results_match(res, ares, compare)})
            turns.append({
                "q": t["q"], "expect": t["expect"], "gold_sql": t["gold_sql"], "acceptable_sql": t["acceptable_sql"],
                "gold_result": gold_result, "compare": compare, "expected_tables": tables, "expected_columns": columns,
                "expected_metric": None, "clarify_about": t["clarify_about"], "must_include": t["must_include"],
                "reference_answer": ref, "depends_on": t["depends_on"], "carry": t["carry"], "notes": t["notes"],
            })
        sp = splits[it["key"]]
        convs[sp].append({
            "id": cid, "db_id": DB_ID, "split": sp, "category": it["category"], "difficulty": it["difficulty"],
            "tags": tags, "persona": "ba", "turns": turns,
            "provenance": {"author": AUTHOR, "gold_sql_b_agrees": None, "reviewed_by": None, "created_at": CREATED,
                           "version": VERSION},
        })
    rd.close()
    files = {}
    for sp, path in OUT.items():
        body = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in sorted(convs[sp], key=lambda c: c["id"]))
        path.write_bytes(body.encode("utf-8"))
        files[path.name] = {"sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),  # LF line endings
                            "conversations": len(convs[sp]), "turns": sum(len(c["turns"]) for c in convs[sp])}
    merge_manifest(files)
    report.update(files=files, seconds=round(time.perf_counter() - t0, 1))
    return report


def merge_manifest(files: dict[str, Any]) -> None:
    """Write only this dataset's key; other agents' entries are kept as they are on disk at write time."""
    entry = {
        "db_id": DB_ID, "db_name": "Bán lẻ đa kênh (500 bảng)", "version": VERSION, "author": AUTHOR,
        "created_at": CREATED, "seed": SEED, "test_fraction": TEST_FRAC, "anchor_date": ANCHOR,
        "builder": "backend/eval/v2/data/build_retail/build.py", "files": files,
    }
    for _ in range(5):
        data = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
        data["retail"] = entry
        tmp = MANIFEST.with_suffix(".json.retail.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            tmp.replace(MANIFEST)
            return
        except PermissionError:
            time.sleep(1)
    raise SystemExit("could not write manifest.json")


if __name__ == "__main__":
    r = build()
    print(json.dumps({"files": r["files"], "seconds": r["seconds"]}, ensure_ascii=False, indent=1))
    bad = [a for a in r["acceptable"]]
    print("acceptable_sql checked:", len(bad), "| identical to gold:", sum(a["same_as_gold"] for a in bad))
