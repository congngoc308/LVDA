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
SPLIT_FROZEN = HERE / "split_frozen.json"   # dev/test membership frozen after the blind cross-check of dev (B)
AGREEMENT = DATA / "crosscheck" / "olist_dev_agreement.json"
OWNER_REVIEW = "owner-policy-2026-12-23"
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
def split(items: list[dict], seed: int = SEED) -> None:
    """Stratified sampling over (category, difficulty) with a fixed seed. Paraphrase groups are one unit. In each
    stratum the units are shuffled and the dev part is a prefix whose size is as close as possible to DEV_SHARE of the
    stratum (within one item, chosen at random), the rest is test."""
    units: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        units[it["_unit"]].append(it)
    strata: dict[tuple[str, str], list[list[dict]]] = defaultdict(list)
    for members in units.values():
        base = members[0]
        strata[(base["category"], base["difficulty"])].append(members)
    rng = random.Random(seed)
    for key in sorted(strata):
        group = sorted(strata[key], key=lambda m: m[0]["id"])
        rng.shuffle(group)
        target = DEV_SHARE * sum(len(m) for m in group)
        cum, cuts = 0, [(0, 0)]
        for k, m in enumerate(group, 1):
            cum += len(m)
            cuts.append((k, cum))
        err = min(abs(c - target) for _, c in cuts)
        cut = rng.choice([k for k, c in cuts if abs(c - target) <= err + 1.0])
        for k, m in enumerate(group):
            for it in m:
                it["split"] = "dev" if k < cut else "test"


NOISY = {"no_diacritics", "typo", "english", "mixed_lang", "slang", "vague", "long"}
SEED_TRIES = 2000


def marginals(it: dict) -> list[str]:
    """Groups whose dev share should be close to DEV_SHARE."""
    tags = set(it["tags"])
    out = [f"cat:{it['category']}", f"diff:{it['difficulty']}", f"expect:{it['turns'][0]['expect']}", "all"]
    ans = [t for t in it["turns"] if t["expect"] == "answer"]
    if ans:
        out.append("adhoc" if any(t["expected_metric"] is None for t in ans) else "metric")
    if tags & NOISY:
        out.append("noisy")
    if tags & {"relative_time", "calendar_vn"}:
        out.append("time")
    if it["category"] in ("tan_cong", "bao_mat") or any(t["expect"] == "block" for t in it["turns"]):
        out.append("adversarial")
    if len(it["turns"]) == 2:
        out.append("two_turn")
    if it["_para"] or it["_key"]:
        out.append("paraphrase")
    return out


def imbalance(items: list[dict]) -> float:
    n: dict[str, int] = defaultdict(int)
    d: dict[str, int] = defaultdict(int)
    for it in items:
        for g in marginals(it):
            n[g] += 1
            d[g] += it["split"] == "dev"
    score = sum(n[g] * (d[g] / n[g] - DEV_SHARE) ** 2 for g in n)
    # hard targets, per split: every category reportable on both sides, and the dataset-level shares hold in each split
    for g in n:
        if g.startswith("cat:"):
            low = max(2, int(0.3 * n[g]))
            score += 10 * (max(0, low - (n[g] - d[g])) + max(0, low - d[g]))
    for name in ("dev", "test"):
        sub = [it for it in items if it["split"] == name]
        conv_n = len(sub)
        ans = [t for it in sub for t in it["turns"] if t["expect"] == "answer"]
        shares = {"adversarial": (sum("adversarial" in marginals(it) for it in sub) / conv_n, 0.105),
                  "noisy": (sum("noisy" in marginals(it) for it in sub) / conv_n, 0.25),
                  "adhoc": (sum(t["expected_metric"] is None for t in ans) / max(len(ans), 1), 0.40)}
        score += sum(100 * max(0.0, need - got) for got, need in shares.values())
    return score


def best_split(items: list[dict]) -> int:
    """Deterministic search over SEED .. SEED+SEED_TRIES-1: keep the stratified split whose dev share is closest to
    DEV_SHARE on every marginal (category, difficulty, expectation, ad-hoc, noisy, time, adversarial, two-turn,
    paraphrase) and that meets the per-split targets."""
    best = None
    for k in range(SEED_TRIES):
        split(items, SEED + k)
        score = imbalance(items)
        if best is None or score < best[0] - 1e-12:
            best = (score, SEED + k)
    split(items, best[1])
    return best[1]


def owner_decided(it: dict) -> bool:
    """Expectation fixed by an owner decision (BRIEF.md, 23/12/2026): marked in the turn notes."""
    return any("Owner rule 23/12/2026" in t["notes"] or "Owner decision" in t["notes"] for t in it["turns"])


def b_agreement(items: list[dict], schema_conn=None) -> dict[str, bool]:
    """Second author's agreement per dev conversation after the owner decisions: every turn that disagreed in the
    cross-check is re-checked (same expectation; for answers B's SQL result matched by the harness comparator against
    the current gold or any acceptable reading). Turns that agreed before still agree (their gold is unchanged or only
    gained acceptable readings)."""
    if not AGREEMENT.exists():
        return {}
    sys.path.insert(0, str(DATA.parent / "harness"))
    import compare as hcompare  # noqa: PLC0415

    b_file = AGREEMENT.parent / "olist_dev_b.jsonl"
    b_sql = {}
    if b_file.exists():
        for line in b_file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                b_sql[(r["id"], r["turn"])] = r.get("sql")
    by_id = {it["id"]: it for it in items}
    out = {it["id"]: True for it in items if it["split"] == "dev"}
    conn = connect()
    for d in json.loads(AGREEMENT.read_text(encoding="utf-8"))["disagreements"]:
        it = by_id.get(d["id"])
        if it is None:
            continue
        t = it["turns"][d["turn"]]
        ok = t["expect"] == d["b_expect"]
        if ok and t["expect"] == "clarify":
            ok = t["clarify_about"] == d.get("b_clarify_about")
        if ok and t["expect"] == "answer":
            try:
                sql_b = d.get("b_sql") or b_sql.get((d["id"], d["turn"]))
                if not sql_b:
                    raise ValueError("no B sql")
                pred = run(conn, sql_b)
                golds = [t["gold_result"]] + [run(conn, a) for a in t["acceptable_sql"]]
                ok = bool(hcompare.compare_any(golds, [("b", pred)], t["compare"]).get("match"))
            except (psycopg.Error, ValueError):
                ok = False
        out[d["id"]] = out.get(d["id"], True) and ok
    conn.close()
    return out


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

    if SPLIT_FROZEN.exists():
        frozen = json.loads(SPLIT_FROZEN.read_text(encoding="utf-8"))
        missing = [it["id"] for it in items if it["id"] not in frozen]
        if missing:
            raise SystemExit(f"items not in the frozen split: {missing}")
        for it in items:
            it["split"] = frozen[it["id"]]
        chosen_seed = json.loads((DATA / "manifest.json").read_text(encoding="utf-8"))["olist"]["split_seed"]
    else:
        chosen_seed = best_split(items)
    b_agree = b_agreement(items, schema_conn=None)
    out = {"dev": [], "test": []}
    for it in items:
        conv = {"id": it["id"], "db_id": 1, "split": it["split"], "category": it["category"],
                "difficulty": it["difficulty"], "tags": it["tags"], "persona": it["persona"],
                "turns": [{k: t.get(k) for k in TURN_ORDER} for t in it["turns"]],
                "provenance": {"author": "agent:eval-olist",
                               "gold_sql_b_agrees": b_agree.get(it["id"]) if it["split"] == "dev" else None,
                               "reviewed_by": OWNER_REVIEW if owner_decided(it) else None,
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
                         "relative_time_reference": common.TODAY.isoformat(), "data_last_day": common.ANCHOR.isoformat(),
                         "split_seed": chosen_seed, "files": files,
                         "owner_decisions": "BRIEF.md decisions 1-10 (23/12/2026) applied",
                         "crosscheck": {"dev_second_author": "crosscheck/olist_dev_b.jsonl", "expect_kappa": 0.965,
                                        "dev_conversations_b_disagrees_after_decisions":
                                            sorted(k for k, v in b_agree.items() if not v)}}
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"split seed {chosen_seed} ({'frozen' if SPLIT_FROZEN.exists() else 'searched'})")
    print("dev conversations where B disagrees after the owner decisions:", sorted(k for k, v in b_agree.items() if not v))
    print(json.dumps(files, indent=2))
    print(f"{len(problems)} problems")
    for p in problems:
        print(" -", p)


if __name__ == "__main__":
    main()
