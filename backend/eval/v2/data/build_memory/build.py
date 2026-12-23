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
TEST_SHARE = 0.4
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
    """Seeded, pattern-stratified: each pattern gets ≥ round(40 %) of its conversations in test (at least 1), and dev
    keeps at least 1; then test is filled to 40 % in seeded order."""
    rng = random.Random(SEED)
    order = list(range(len(convs)))
    rng.shuffle(order)
    have = {p: [i for i in order if p in convs[i]["patterns"]] for p in PATTERNS}
    target = round(TEST_SHARE * len(convs))
    test: set[int] = set()
    for p in sorted(PATTERNS, key=lambda p: len(have[p])):
        need = max(1, round(TEST_SHARE * len(have[p])))
        for i in have[p]:
            if sum(1 for j in have[p] if j in test) >= need:
                break
            if i not in test and sum(1 for j in have[p] if j not in test) > 1:
                test.add(i)
    for i in order:
        if len(test) >= target:
            break
        test.add(i)
    for i, c in enumerate(convs):
        c["split"] = "test" if i in test else "dev"
    for p in PATTERNS:
        sides = Counter(convs[i]["split"] for i in have[p])
        if not sides["dev"] or not sides["test"]:
            raise ValueError(f"pattern {p} not covered by both splits: {dict(sides)}")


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
