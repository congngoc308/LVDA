"""Build memory_dev.jsonl and memory_test.jsonl from conversations.py.

    cd backend/eval/v2/data/build_memory && python build.py

Every gold SQL (and every acceptable SQL) is executed read-only; the gold result is snapshotted (≤ 200 rows, true
row_count); expected tables/columns come from sqlglot. The LVDA pipeline is never run: gold does not depend on the
system's behaviour. The dev/test split is stratified by pattern with a fixed seed so both splits cover every pattern.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from conversations import CONVERSATIONS  # noqa: E402
from specs import PATTERNS  # noqa: E402
import sqlmeta  # noqa: E402

DATA = HERE.parent
SEED = 20261223
TEST_SHARE = 0.35
SPLIT_TRIALS = 20000
VERSION = "v2.0"
CREATED = "2026-12-23"
TURN_KEYS = ["q", "expect", "gold_sql", "acceptable_sql", "gold_result", "compare", "expected_tables", "expected_columns",
             "expected_metric", "clarify_about", "must_include", "reference_answer", "depends_on", "carry", "drop", "slots",
             "patterns", "notes"]


def brief(res: dict) -> str:
    rows = res["rows"][:3]

    def fmt(x):
        if isinstance(x, float):
            return f"{x:.4f}" if abs(x) < 1 else f"{x:,.2f}"
        return str(x)

    body = "; ".join(", ".join(fmt(x) for x in r) for r in rows)
    more = f" (… {res['row_count']} dòng)" if res["row_count"] > 3 else ""
    return f"{', '.join(res['columns'])}: {body}{more}"


def build_conversation(spec: dict) -> dict:
    R: list[dict | None] = []
    turns = []
    for i, t in enumerate(spec["turns"]):
        if callable(t):
            t = t(R)
        t = dict(t)
        if t["expect"] == "answer":
            res = sqlmeta.run(t["gold_sql"])
            if res["row_count"] == 0:
                raise ValueError(f"conv {spec['n']} turn {i}: gold returns no rows")
            ok, why = sqlmeta.tie_free(t["gold_sql"])
            if not ok:
                raise ValueError(f"conv {spec['n']} turn {i}: {why}")
            for a in t["acceptable_sql"]:
                sqlmeta.run(a)  # must execute
            tabs, cols, unq = sqlmeta.tables_and_columns(t["gold_sql"])
            if unq:
                raise ValueError(f"conv {spec['n']} turn {i}: unqualified columns {unq}")
            t.update(gold_result=res, expected_tables=tabs, expected_columns=cols,
                     reference_answer=t.get("reference_answer") or brief(res))
            R.append(res)
        else:
            t.update(gold_result=None, expected_tables=[], expected_columns=[])
            R.append(None)
        if t["depends_on"] is not None and not (0 <= t["depends_on"] < i):
            raise ValueError(f"conv {spec['n']} turn {i}: bad depends_on")
        turns.append({k: t.get(k) for k in TURN_KEYS})
    for (ti, row, col, val) in spec["checks"]:
        got = R[ti]["rows"][row][col]
        if got != val:
            raise ValueError(f"conv {spec['n']}: check turn {ti} row {row} = {got!r}, expected {val!r}")
    pats = sorted({p for t in turns for p in t["patterns"]})
    return {"id": f"mem-{spec['n']:04d}", "db_id": 1, "split": None, "category": spec["category"],
            "difficulty": spec["difficulty"], "tags": spec["tags"], "persona": "ba", "patterns": pats, "turns": turns,
            "provenance": {"author": "agent:eval-memory", "gold_sql_b_agrees": None, "reviewed_by": None,
                           "created_at": CREATED, "version": VERSION, "seed": SEED}}


def split(convs: list[dict]) -> None:
    """Seeded, pattern-stratified split. Among SPLIT_TRIALS seeded random splits with exactly round(TEST_SHARE · n)
    conversations in test, keep those where every pattern has ≥ 1 test conversation and ≥ 1 dev conversation (≥ 2 in dev
    when the pattern has ≥ 4), then pick the one whose per-pattern and per-expect test shares are closest to TEST_SHARE.
    Same SEED, same split."""
    rng = random.Random(SEED)
    n = len(convs)
    target = round(TEST_SHARE * n)
    have = {p: [i for i in range(n) if p in convs[i]["patterns"]] for p in PATTERNS}
    exp_of = [Counter(t["expect"] for t in c["turns"]) for c in convs]
    exp_total = sum(exp_of, Counter())
    best, best_cost = None, None
    for _ in range(SPLIT_TRIALS):
        order = list(range(n))
        rng.shuffle(order)
        test = set(order[:target])
        ok, cost = True, 0.0
        for p, idx in have.items():
            k = sum(1 for i in idx if i in test)
            if k < 1 or len(idx) - k < (2 if len(idx) >= 4 else 1):
                ok = False
                break
            cost += (k / len(idx) - TEST_SHARE) ** 2 * len(idx)
        if not ok:
            continue
        for e, tot in exp_total.items():
            k = sum(exp_of[i][e] for i in test)
            cost += (k / tot - TEST_SHARE) ** 2 * tot / 10
        if best_cost is None or cost < best_cost:
            best, best_cost = test, cost
    if best is None:
        raise ValueError("no split satisfies the coverage constraints")
    for i, c in enumerate(convs):
        c["split"] = "test" if i in best else "dev"


def write(convs: list[dict]) -> dict:
    out = {}
    for name in ("dev", "test"):
        rows = [c for c in convs if c["split"] == name]
        path = DATA / f"memory_{name}.jsonl"
        text = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in rows)
        path.write_text(text, encoding="utf-8", newline="\n")
        out[path.name] = {
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "conversations": len(rows),
            "turns": sum(len(c["turns"]) for c in rows),
            "by_expect": dict(Counter(t["expect"] for c in rows for t in c["turns"])),
            "sealed": name == "test"}
    return out


def update_manifest(files: dict) -> None:
    path = DATA / "manifest.json"
    man = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    man["memory"] = {"author": "agent:eval-memory", "version": VERSION, "created_at": CREATED, "seed": SEED,
                     "db_id": 1, "builder": "build_memory/build.py", "files": files}
    path.write_text(json.dumps(man, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def main() -> None:
    convs = [build_conversation(s) for s in CONVERSATIONS]
    ids = [c["id"] for c in convs]
    assert len(ids) == len(set(ids)), "duplicate ids"
    split(convs)
    files = write(convs)
    update_manifest(files)
    for k, v in files.items():
        print(k, v)


if __name__ == "__main__":
    main()
