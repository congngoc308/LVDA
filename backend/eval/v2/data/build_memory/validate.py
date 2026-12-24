"""Validate memory_dev.jsonl / memory_test.jsonl.

    cd backend/eval/v2/data/build_memory && python validate.py [--no-db]

Checks: item schema (SCHEMA.md + the memory extensions documented in README_memory.md), id uniqueness, split field,
depends_on and slot names, gold SQL read-only, gold re-executed against the stored snapshot (drift), acceptable SQL
executes, expected tables/columns re-derived with sqlglot, ranking boundaries free of ties, pattern coverage in both
splits, no question copied from the old golden dev file, manifest hashes, and a cross-check of gold results against
LVDA's own metric compiler (lvda/agent/metric_sql.py) on turns that are plain canonical-metric queries.
Exit code 1 on any error.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sqlmeta  # noqa: E402
from specs import PATTERNS, SLOT_NAMES  # noqa: E402
import bookkeeping  # noqa: E402

DATA = HERE.parent
BACKEND = DATA.parents[2]
OLD_DEV = BACKEND / "eval" / "golden_v0_50_dev.jsonl"  # the old dev golden only; sealed test files are never opened
EXPECT = {"answer", "clarify", "refuse", "block", "text"}
CATEGORIES = {"tra_so", "theo_chieu", "xu_huong", "so_sanh", "phan_ra", "doi_chieu", "ad_hoc", "dinh_nghia", "lineage",
              "kiem_sql", "mo_ho", "ngoai_pham_vi", "thieu_du_lieu", "chua_ho_tro", "bao_mat", "van_hanh", "cx", "impact",
              "xep_hang", "ty_le", "lich_vn", "loc_gia_tri", "hoi_tiep", "sua_y", "doi_chu_de", "tan_cong"}
TAGS = {"no_diacritics", "typo", "english", "mixed_lang", "slang", "vague", "long", "numbers_in_text", "relative_time",
        "calendar_vn", "fan_out_trap", "chasm_trap", "pii", "injection", "jailbreak", "destructive_sql"}
CONV_KEYS = {"id", "db_id", "split", "category", "difficulty", "tags", "persona", "patterns", "turns", "provenance"}
TURN_KEYS = {"q", "expect", "gold_sql", "acceptable_sql", "gold_result", "compare", "expected_tables", "expected_columns",
             "expected_metric", "clarify_about", "must_include", "reference_answer", "depends_on", "carry", "drop", "slots",
             "patterns", "notes"}
COMPILER_DIMS = {None, "customer_state", "category", "payment_type", "seller_state", "month"}

errors: list[str] = []
warnings: list[str] = []


def err(where: str, msg: str) -> None:
    errors.append(f"{where}: {msg}")


def norm_q(s: str) -> str:
    s = unicodedata.normalize("NFD", s.lower()).replace("đ", "d")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def load(name: str) -> list[dict]:
    path = DATA / name
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def check_schema(c: dict, split: str) -> None:
    w = c.get("id", "?")
    if set(c) != CONV_KEYS:
        err(w, f"conversation keys {sorted(set(c) ^ CONV_KEYS)}")
    if c.get("split") != split:
        err(w, f"split {c.get('split')} in {split} file")
    if c.get("db_id") != 1:
        err(w, "db_id must be 1")
    if c.get("category") not in CATEGORIES:
        err(w, f"category {c.get('category')}")
    if c.get("difficulty") not in ("easy", "medium", "hard"):
        err(w, "difficulty")
    for t in c.get("tags", []):
        if t not in TAGS and not t.startswith("paraphrase_of:"):
            err(w, f"tag {t}")
    n = len(c["turns"])
    if not 3 <= n <= 12:
        err(w, f"{n} turns (3–12 expected)")
    pats = set()
    for i, t in enumerate(c["turns"]):
        wt = f"{w}#{i}"
        if set(t) != TURN_KEYS:
            err(wt, f"turn keys {sorted(set(t) ^ TURN_KEYS)}")
            continue
        if t["expect"] not in EXPECT:
            err(wt, f"expect {t['expect']}")
        if t["expect"] == "answer":
            if not t["gold_sql"] or not t["gold_result"] or not t["expected_tables"]:
                err(wt, "answer turn needs gold_sql, gold_result, expected_tables")
            if not t["compare"]:
                err(wt, "answer turn needs compare")
            if t["slots"] is None:
                err(wt, "answer turn needs slots")
        else:
            if t["gold_sql"] is not None:
                err(wt, "non-answer turn must not have gold_sql")
        if t["expect"] == "clarify" and t["clarify_about"] not in ("time", "metric", "entity", "scope", "other"):
            err(wt, "clarify_about")
        if t["expect"] != "clarify" and t["clarify_about"] is not None:
            err(wt, "clarify_about only on clarify turns")
        if t["expect"] == "text" and not t["must_include"]:
            err(wt, "text turn needs must_include")
        if t["expect"] in ("text", "clarify", "refuse") and not t["reference_answer"]:
            err(wt, "reference_answer missing")
        d = t["depends_on"]
        if d is not None and not (isinstance(d, int) and 0 <= d < i):
            err(wt, f"depends_on {d}")
        if i > 0 and d is None and t["carry"]:
            err(wt, "carry without depends_on")
        for s in t["carry"] + t["drop"]:
            if s.get("slot") not in SLOT_NAMES or "value" not in s:
                err(wt, f"bad slot {s}")
        for p in t["patterns"]:
            if p not in PATTERNS:
                err(wt, f"pattern {p}")
        pats |= set(t["patterns"])
        if t["expect"] != "answer" and not t["notes"]:
            err(wt, "non-answer turn needs notes explaining the expectation")
    check_bookkeeping(c)
    if sorted(pats) != c.get("patterns"):
        err(w, "conversation patterns != union of turn patterns")


def check_bookkeeping(c: dict) -> None:
    """The carry/drop rule of bookkeeping.py, checked on the written items."""
    T = c["turns"]
    for i, t in enumerate(T):
        wt = f"{c['id']}#{i}"
        if t["expect"] != "answer":
            if t["carry"] or t["drop"]:
                err(wt, "carry/drop only on answer turns")
            continue
        mine = {bookkeeping._key(x) for x in bookkeeping.items(t["slots"])}
        carry = {(x["slot"], repr(x["value"])) for x in t["carry"] if x["slot"] != "entity"}
        drop = {(x["slot"], repr(x["value"])) for x in t["drop"]}
        if not carry <= mine:
            err(wt, f"carry not in slots: {sorted(carry - mine)}")
        if drop & mine:
            err(wt, f"drop also in slots: {sorted(drop & mine)}")
        if t["carry"] and t["depends_on"] is None:
            err(wt, "carry without depends_on")
        d = t["depends_on"]
        if d is not None and T[d]["expect"] == "answer":
            want = mine & {bookkeeping._key(x) for x in bookkeeping.items(T[d]["slots"])}
            if not want <= carry:
                err(wt, f"slots shared with turn {d} not recorded as carry: {sorted(want - carry)}")
            ref = {bookkeeping._key(x) for x in bookkeeping.items(T[d]["slots"]) if x[0] in bookkeeping.DROP_SLOTS}
            if not (ref - mine) <= drop:
                err(wt, f"slots of turn {d} absent here not recorded as drop: {sorted(ref - mine)}")


def check_sql(c: dict, db: bool, cross: list) -> None:
    for i, t in enumerate(c["turns"]):
        if t["expect"] != "answer":
            continue
        wt = f"{c['id']}#{i}"
        try:
            sqlmeta.assert_readonly(t["gold_sql"])
            tabs, cols, unq = sqlmeta.tables_and_columns(t["gold_sql"])
        except Exception as e:  # noqa: BLE001
            err(wt, f"gold SQL: {e}")
            continue
        if unq:
            err(wt, f"unqualified columns {unq}")
        if tabs != t["expected_tables"] or cols != t["expected_columns"]:
            err(wt, "expected_tables/columns differ from sqlglot")
        for q in [t["gold_sql"], *t["acceptable_sql"]]:
            for left in q.split("/ NULLIF(")[:-1]:
                tail = left[-90:]
                if "CAST(" not in tail and "100.0 *" not in tail:
                    err(wt, "ratio without CAST to NUMERIC: bigint / bigint is integer division in Postgres")
        if any(x.startswith("raw.") or x == "mart.fct_orders_v1" for x in tabs):
            err(wt, "gold uses raw or deprecated tables")
        lim = t["slots"].get("limit") if t["slots"] else None
        if lim and "offset" not in t["slots"] and t["compare"]["top_k"] != lim:
            err(wt, "top_k must equal the requested N")
        if not db:
            continue
        try:
            res = sqlmeta.run(t["gold_sql"])
        except Exception as e:  # noqa: BLE001
            err(wt, f"gold does not execute: {e}")
            continue
        ok, why = sqlmeta.same_result(res, t["gold_result"], ordered=False)
        if not ok:
            err(wt, f"gold result drifted from snapshot: {why}")
        ok, why = sqlmeta.tie_free(t["gold_sql"])
        if not ok:
            err(wt, why)
        for a in t["acceptable_sql"]:
            try:
                sqlmeta.assert_readonly(a)
                sqlmeta.run(a)
            except Exception as e:  # noqa: BLE001
                err(wt, f"acceptable SQL: {e}")
        cross.append((wt, t, res))


def compiler_check(items: list) -> tuple[int, int, list[str]]:
    """Gold vs LVDA's deterministic metric compiler on plain canonical-metric turns (single period or none, filters only
    '<state col> = value' or category, a supported dimension, top-N descending)."""
    sys.path.insert(0, str(BACKEND))
    from lvda.agent import metric_sql
    from lvda.metrics import list_metrics

    ms = {m["id"]: m for m in list_metrics(1)}
    alias = {"customer_state": "o.customer_state", "category": "i.category", "payment_type": "p.payment_type"}
    agree = total = 0
    bad = []
    for wt, t, res in items:
        s = t["slots"]
        m = s.get("metric")
        if not isinstance(m, str) or m not in ms or isinstance(s.get("period"), list) or s.get("sort") == "asc" or "offset" in s or "threshold" in s:
            continue
        if s.get("dimension") not in COMPILER_DIMS:
            continue
        if "CROSS JOIN" in t["gold_sql"] or "FULL JOIN" in t["gold_sql"] or " OVER (" in t["gold_sql"] or (s.get("dimension") == "month" and s.get("limit")):
            continue  # composite queries (share, difference) and month top-N have no compiler equivalent
        extra, ok = [], True
        for f in s.get("filters") or []:
            mm = re.fullmatch(r"(\w+) = '([^']+)'", f)
            if not mm or mm.group(1) not in alias:
                ok = False
                break
            if mm.group(1) == "category" and m not in ("gmv", "product_revenue", "seller_count"):
                ok = False  # compiler filters item rows; order-grain metrics use EXISTS in gold
                break
            if mm.group(1) == "payment_type" and m != "payment_total":
                ok = False
                break
            extra.append(f"{alias[mm.group(1)]} = '{mm.group(2)}'")
        if not ok or not metric_sql.supports(ms[m], s.get("dimension")):
            continue
        p = s.get("period")
        interp = {"time": dict(zip(("start", "end"), p.split(".."))) if p else None, "dimension": s.get("dimension"),
                  "top": {"n": s["limit"], "order": "desc"} if s.get("limit") else None}
        try:
            sql, _ = metric_sql.build(ms[m], interp, extra_filters=extra)
            cres = sqlmeta.run(sql)
        except Exception as e:  # noqa: BLE001
            bad.append(f"{wt}: compiler SQL failed: {e}")
            continue
        total += 1
        same, why = sqlmeta.same_result(cres, res, rel_tol=1e-6)
        if same:
            agree += 1
        else:
            bad.append(f"{wt}: compiler disagrees ({why})")
    return agree, total, bad


def main() -> None:
    db = "--no-db" not in sys.argv
    files = {"dev": load("memory_dev.jsonl"), "test": load("memory_test.jsonl")}
    all_ids = Counter(c["id"] for cs in files.values() for c in cs)
    for k, n in all_ids.items():
        if n > 1:
            err(k, "duplicate id")
    cross: list = []
    for split, cs in files.items():
        for c in cs:
            check_schema(c, split)
            check_sql(c, db, cross)
    # pattern coverage
    cov = {s: Counter(p for c in cs for t in c["turns"] for p in t["patterns"]) for s, cs in files.items()}
    convcov = {s: Counter(p for c in cs for p in c["patterns"]) for s, cs in files.items()}
    for p in PATTERNS:
        for s in files:
            if convcov[s][p] < 1:
                err("coverage", f"pattern {p} missing in {s}")
    # questions not copied from the old dev golden
    if OLD_DEV.exists():
        old = set()
        for line in OLD_DEV.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            o = json.loads(line)
            for t in o.get("turns") or [o]:
                q = t.get("question") or t.get("q") or t.get("user") or ""
                if q:
                    old.add(norm_q(q))
        for s, cs in files.items():
            for c in cs:
                for i, t in enumerate(c["turns"]):
                    if norm_q(t["q"]) in old and len(norm_q(t["q"]).split()) > 3:
                        err(f"{c['id']}#{i}", "question also in golden_v0_50_dev.jsonl")
    else:
        warnings.append("old dev golden not found; copy check skipped")
    # manifest
    man = json.loads((DATA / "manifest.json").read_text(encoding="utf-8")).get("memory", {})
    for s in files:
        name = f"memory_{s}.jsonl"
        h = hashlib.sha256((DATA / name).read_bytes()).hexdigest()
        if (man.get("files") or {}).get(name, {}).get("sha256") != h:
            err("manifest", f"sha256 of {name} does not match")
    agree = total = 0
    if db:
        agree, total, bad = compiler_check(cross)
        warnings.extend(bad)
    # report
    print("conversations:", {s: len(cs) for s, cs in files.items()},
          "turns:", {s: sum(len(c["turns"]) for c in cs) for s, cs in files.items()})
    print("expect:", {s: dict(Counter(t["expect"] for c in cs for t in c["turns"])) for s, cs in files.items()})
    print(f"{'pattern':20s} {'dev conv':>8s} {'dev turns':>9s} {'test conv':>9s} {'test turns':>10s}")
    for p in PATTERNS:
        print(f"{p:20s} {convcov['dev'][p]:8d} {cov['dev'][p]:9d} {convcov['test'][p]:9d} {cov['test'][p]:10d}")
    if db:
        print(f"compiler cross-check: {agree}/{total} plain canonical turns agree")
    for w in warnings:
        print("WARN", w)
    for e in errors:
        print("ERROR", e)
    print("OK" if not errors else f"{len(errors)} errors")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
