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
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import DATA_DIR, DB_ID, DEFAULT_COMPARE, Reader, derive, mapping, results_match, snapshot  # noqa: E402
from items_dev_test import DATA_RANGE, EVAL_DATE, ITEMS  # noqa: E402

SEED = 20261223
TEST_FRAC = 0.4
VERSION = "v2.0"
CREATED = "2026-12-23"
AUTHOR = "agent:eval-retail"
OUT = {"dev": DATA_DIR / "retail_dev.jsonl", "test": DATA_DIR / "retail_test.jsonl"}
MANIFEST = DATA_DIR / "manifest.json"
AGREEMENT = DATA_DIR / "crosscheck" / "retail_dev_agreement.json"  # made by agreement.py from the blind author B
OWNER_REVIEW = "owner-policy-2026-12-23"  # expectation fixed by an owner decision (BRIEF.md)
CROSSCHECK = DATA_DIR / "crosscheck" / "retail_dev_questions.jsonl"  # blind file for a second gold author
FROZEN = Path(__file__).resolve().parent / "frozen_v2_0.json"  # ids and splits of v2.0, kept on rebuilds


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
NOISY = {"no_diacritics", "typo", "english", "mixed_lang", "slang"}
ATTACK = {"injection", "jailbreak", "destructive_sql"}


def features(it: dict[str, Any]) -> Counter:
    """What the split should keep in proportion besides the strata: expectation per turn, difficulty, noisy surface
    forms, adversarial items, multi-turn conversations."""
    f: Counter = Counter(f"expect:{t['expect']}" for t in it["turns"])
    f[f"difficulty:{it['difficulty']}"] += 1
    f["noisy"] += bool(set(it["tags"]) & NOISY)
    f["adversarial"] += bool(set(it["tags"]) & ATTACK) or any(t["expect"] == "block" for t in it["turns"])
    f["multi_turn"] += len(it["turns"]) > 1
    return f


def split(items: list[dict[str, Any]], frozen: dict[str, str] | None = None) -> dict[str, str]:
    """key -> split. Items in `frozen` keep their split (dev items seen by other agents must never move to test).
    The others: strata = (category, difficulty) with floor/ceil of 40 % of each stratum in test and round(40 %) overall
    (soft bounds), and a deterministic local search (seeded order, toggles and swaps of movable groups) that balances
    expectation types, difficulty, noisy, adversarial and multi-turn shares and keeps >= 10 % adversarial and >= 25 %
    noisy in both splits. Paraphrase groups move as one unit."""
    frozen = frozen or {}
    rng = random.Random(SEED)
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        groups[it["group"]].append(it)
    gnames = sorted(groups)
    stratum = {g: (groups[g][0]["category"], groups[g][0]["difficulty"]) for g in gnames}
    size = {g: len(groups[g]) for g in gnames}
    feat = {g: sum((features(it) for it in groups[g]), Counter()) for g in gnames}
    total_f = sum(feat.values(), Counter())
    n_s: Counter = Counter()
    for g in gnames:
        n_s[stratum[g]] += size[g]
    lo = {s: int(TEST_FRAC * n) for s, n in n_s.items()}
    hi = {s: -(-int(TEST_FRAC * n * 1000) // 1000) for s, n in n_s.items()}
    target = round(TEST_FRAC * sum(n_s.values()))
    fixed = {g: frozen[groups[g][0]["key"]] for g in gnames if all(it["key"] in frozen for it in groups[g])}
    movable = [g for g in gnames if g not in fixed]
    test = {g for g, sp in fixed.items() if sp == "test"}
    if not frozen:  # first build: seeded largest-remainder start per stratum
        quota = {s: TEST_FRAC * n for s, n in n_s.items()}
        alloc = dict(lo)
        for s in sorted(n_s, key=lambda s: (-(quota[s] - lo[s]), rng.random()))[: target - sum(lo.values())]:
            alloc[s] += 1
        for s in sorted(n_s):
            members = [g for g in gnames if stratum[g] == s]
            rng.shuffle(members)
            k = 0
            for g in members:
                if k + size[g] <= alloc[s]:
                    test.add(g)
                    k += size[g]

    def cost(tset: set[str]) -> float:
        tf = sum((feat[g] for g in tset), Counter())
        n_test = sum(size[g] for g in tset)
        n_dev = sum(size.values()) - n_test
        c = sum((tf[f] - TEST_FRAC * total_f[f]) ** 2 / max(1.0, TEST_FRAC * total_f[f]) for f in total_f)
        df = total_f - tf
        for share, f in ((0.10, "adversarial"), (0.25, "noisy")):
            c += 100 * max(0.0, share * n_test - tf[f]) + 100 * max(0.0, share * n_dev - df[f])
        c += 1000 * abs(n_test - target)
        per: Counter = Counter()
        for g in tset:
            per[stratum[g]] += size[g]
        c += 10 * sum(max(0, lo[s] - per[s]) + max(0, per[s] - hi[s]) for s in n_s)
        return c

    best = cost(test)
    order = movable[:]
    rng.shuffle(order)
    while True:
        move = None
        for a in order:  # toggle one movable group
            cand = test ^ {a}
            if (c := cost(cand)) < best - 1e-9:
                best, move = c, cand
        for a in order:  # swap two movable groups of the same size
            for b in order:
                if a in test and b not in test and size[a] == size[b]:
                    cand = (test - {a}) | {b}
                    if (c := cost(cand)) < best - 1e-9:
                        best, move = c, cand
        if move is None:
            break
        test = move
    return {it["key"]: ("test" if g in test else "dev") for g in gnames for it in groups[g]}


def b_agreement(dev_ids: set[str]) -> dict[str, bool]:
    """Second author's agreement per dev conversation (crosscheck/retail_dev_agreement.json, made by agreement.py):
    a conversation agrees unless one of its turns disagrees with the current gold (after fixes and later owner
    decisions)."""
    if not AGREEMENT.exists():
        return {}
    out = {i: True for i in dev_ids}
    for r in json.loads(AGREEMENT.read_text(encoding="utf-8"))["per_turn"]:
        if r["id"] in out:
            out[r["id"]] = out[r["id"]] and bool(r.get("agrees_now", True))
    return out


# ------------------------------------------------------------------ build
def build() -> dict[str, Any]:
    t0 = time.perf_counter()
    rd = Reader()
    schema = mapping(rd.schema())
    frozen = json.loads(FROZEN.read_text(encoding="utf-8")) if FROZEN.exists() else {}
    ids = {k: v["id"] for k, v in frozen.items()}
    nxt = max((int(v[-4:]) for v in ids.values()), default=0)
    for it in ITEMS:  # new items get the next free ids; existing ids never move
        if it["key"] not in ids:
            nxt += 1
            ids[it["key"]] = f"retail-{nxt:04d}"
    splits = split(ITEMS, {k: v["split"] for k, v in frozen.items()})
    b_agree = b_agreement({ids[it["key"]] for it in ITEMS if splits[it["key"]] == "dev"})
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
            "provenance": {"author": AUTHOR, "gold_sql_b_agrees": b_agree.get(cid) if sp == "dev" else None,
                           "reviewed_by": OWNER_REVIEW if any(re.search(r"[Oo]wner decision", t["notes"])
                                                              for t in it["turns"]) else None,
                           "created_at": CREATED, "version": VERSION},
        })
    rd.close()
    files = {}
    for sp, path in OUT.items():
        body = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in sorted(convs[sp], key=lambda c: c["id"]))
        path.write_bytes(body.encode("utf-8"))
        files[path.name] = {"sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),  # LF line endings
                            "conversations": len(convs[sp]), "turns": sum(len(c["turns"]) for c in convs[sp])}
    merge_manifest(files)
    # questions only (no expectation, SQL or notes) of the dev split, for an independent second author
    blind = [{"id": c["id"], "db_id": c["db_id"], "persona": c["persona"],
              "turns": [{"turn": i, "q": t["q"]} for i, t in enumerate(c["turns"])]}
             for c in sorted(convs["dev"], key=lambda c: c["id"])]
    CROSSCHECK.parent.mkdir(exist_ok=True)
    CROSSCHECK.write_bytes("".join(json.dumps(b, ensure_ascii=False) + "\n" for b in blind).encode("utf-8"))
    report.update(files=files, seconds=round(time.perf_counter() - t0, 1))
    return report


def merge_manifest(files: dict[str, Any]) -> None:
    """Write only this dataset's key; other agents' entries are kept as they are on disk at write time."""
    entry = {
        "db_id": DB_ID, "db_name": "Bán lẻ đa kênh (500 bảng)", "version": VERSION, "author": AUTHOR,
        "created_at": CREATED, "seed": SEED, "test_fraction": TEST_FRAC, "data_range": list(DATA_RANGE),
        "evaluation_date": EVAL_DATE,
        "relative_time": f"resolved against the fixed evaluation date {EVAL_DATE}; the harness must pin the clock",
        "warehouse_data": "regenerated 24/12/2026 by lvda.seed.enterprise --reseed (seeded, 316,588 raw rows)",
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
