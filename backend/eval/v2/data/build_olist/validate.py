"""Validate olist_dev.jsonl / olist_test.jsonl: SCHEMA.md conformance, gold SQL re-execution vs snapshot,
duplicates, and distribution report.

    PYTHONUTF8=1 D:/CODE/LVDA/backend/.venv/Scripts/python eval/v2/data/build_olist/validate.py [--no-sql] [--md]

Exit code 1 when any error is found. --md prints the distribution tables as Markdown (used for README_olist.md).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
DATA = HERE.parent
BACKEND = DATA.parents[2]
sys.path.insert(0, str(HERE))

READER_DSN = os.getenv("LVDA_READER_DSN", "postgresql://lvda_reader:lvda_reader@localhost:5460/lvda")
CATEGORIES = {"tra_so", "theo_chieu", "xu_huong", "so_sanh", "phan_ra", "doi_chieu", "ad_hoc", "dinh_nghia", "lineage",
              "kiem_sql", "mo_ho", "ngoai_pham_vi", "thieu_du_lieu", "chua_ho_tro", "bao_mat", "van_hanh", "cx", "impact",
              "xep_hang", "ty_le", "lich_vn", "loc_gia_tri", "hoi_tiep", "sua_y", "doi_chu_de", "tan_cong"}
TAGS = {"no_diacritics", "typo", "english", "mixed_lang", "slang", "vague", "long", "numbers_in_text", "relative_time",
        "calendar_vn", "fan_out_trap", "chasm_trap", "pii", "injection", "jailbreak", "destructive_sql"}
NOISY = {"no_diacritics", "typo", "english", "mixed_lang", "slang", "vague", "long"}
EXPECT = {"answer", "clarify", "refuse", "block", "text"}
CLARIFY = {"time", "metric", "entity", "scope", "other"}
SLOTS = {"metric", "period", "filter", "dimension", "entity", "sort", "limit"}
CONV_KEYS = ["id", "db_id", "split", "category", "difficulty", "tags", "persona", "turns", "provenance"]
TURN_KEYS = ["q", "expect", "gold_sql", "acceptable_sql", "gold_result", "compare", "expected_tables", "expected_columns",
             "expected_metric", "clarify_about", "must_include", "reference_answer", "depends_on", "carry", "notes"]
COMPARE_KEYS = {"order_matters", "rel_tol", "abs_tol", "allow_extra_columns", "top_k"}


def load(name: str) -> list[dict]:
    path = DATA / name
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def norm_q(q: str) -> str:
    s = unicodedata.normalize("NFD", q.lower().replace("đ", "d"))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def close(a, b, rel: float, abs_: float) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return math.isclose(float(a), float(b), rel_tol=rel, abs_tol=abs_) or a == b
    return a == b


def check_schema(convs: list[dict], split: str, metrics: set[str], errors: list[str]) -> None:
    ids = {c["id"] for c in convs}
    for c in convs:
        cid = c.get("id", "?")
        if list(c.keys()) != CONV_KEYS:
            errors.append(f"{cid}: conversation keys {list(c.keys())}")
        if c["db_id"] != 1 or c["split"] != split:
            errors.append(f"{cid}: db_id/split mismatch")
        if c["category"] not in CATEGORIES:
            errors.append(f"{cid}: unknown category {c['category']}")
        if c["difficulty"] not in ("easy", "medium", "hard"):
            errors.append(f"{cid}: bad difficulty")
        if c["persona"] not in ("ba", "engineer", "viewer"):
            errors.append(f"{cid}: bad persona")
        for tg in c["tags"]:
            if tg.startswith("paraphrase_of:"):
                if tg.split(":", 1)[1] not in ids:
                    errors.append(f"{cid}: {tg} not in the same split")
            elif tg not in TAGS:
                errors.append(f"{cid}: unknown tag {tg}")
        p = c["provenance"]
        if p.get("author") != "agent:eval-olist" or p.get("version") != "v2.0":
            errors.append(f"{cid}: provenance")
        if not c["turns"]:
            errors.append(f"{cid}: no turns")
        for k, t in enumerate(c["turns"]):
            w = f"{cid} t{k}"
            if list(t.keys()) != TURN_KEYS:
                errors.append(f"{w}: turn keys {list(t.keys())}")
                continue
            if not t["q"].strip() or not t["notes"].strip():
                errors.append(f"{w}: empty q or notes")
            if t["expect"] not in EXPECT:
                errors.append(f"{w}: bad expect")
            if t["expected_metric"] is not None and t["expected_metric"] not in metrics:
                errors.append(f"{w}: unknown metric {t['expected_metric']}")
            if t["depends_on"] is not None and not (0 <= t["depends_on"] < k):
                errors.append(f"{w}: bad depends_on")
            for s in t["carry"]:
                if s.get("slot") not in SLOTS or "value" not in s:
                    errors.append(f"{w}: bad carry slot {s}")
            if t["expect"] == "answer":
                if not t["gold_sql"] or not t["gold_result"] or set(t["compare"] or {}) != COMPARE_KEYS:
                    errors.append(f"{w}: answer without gold_sql/gold_result/compare")
                elif not t["expected_tables"] or not t["expected_columns"]:
                    if "COUNT(*)" not in t["gold_sql"]:
                        errors.append(f"{w}: empty schema links")
                if t["clarify_about"] is not None:
                    errors.append(f"{w}: clarify_about on answer")
                if any(not col.count(".") == 2 for col in t["expected_columns"]) or \
                        any(not tb.count(".") == 1 for tb in t["expected_tables"]):
                    errors.append(f"{w}: schema links not fully qualified")
                gr = t["gold_result"] or {}
                if gr and (gr["row_count"] < len(gr["rows"]) or len(gr["rows"]) > 200):
                    errors.append(f"{w}: gold_result row cap")
                cmp = t["compare"] or {}
                if cmp.get("top_k") is not None and gr and gr["row_count"] != cmp["top_k"]:
                    errors.append(f"{w}: top_k {cmp['top_k']} but gold has {gr['row_count']} rows")
            else:
                if t["gold_sql"] is not None or t["gold_result"] is not None or t["acceptable_sql"]:
                    errors.append(f"{w}: non-answer turn carries SQL")
                if not t["reference_answer"]:
                    errors.append(f"{w}: non-answer turn without reference_answer")
                if (t["expect"] == "clarify") != (t["clarify_about"] in CLARIFY):
                    errors.append(f"{w}: clarify_about inconsistent")


def check_sql(convs: list[dict], errors: list[str], warnings: list[str]) -> int:
    import psycopg

    from build import jsonable  # same serialisation as the snapshot

    n = 0
    with psycopg.connect(READER_DSN, autocommit=True) as conn:
        conn.execute("SET statement_timeout = 30000")
        conn.execute("SET default_transaction_read_only = on")
        for c in convs:
            for k, t in enumerate(c["turns"]):
                if t["expect"] != "answer":
                    continue
                w = f"{c['id']} t{k}"
                try:
                    cur = conn.execute(t["gold_sql"])
                    rows = [[jsonable(v) for v in r] for r in cur.fetchall()]
                    cols = [d.name for d in cur.description]
                except psycopg.Error as e:
                    errors.append(f"{w}: gold SQL fails: {e}")
                    continue
                n += 1
                snap = t["gold_result"]
                cmp = t["compare"]
                if cols != snap["columns"] or len(rows) != snap["row_count"]:
                    errors.append(f"{w}: drift in shape ({len(rows)} rows vs {snap['row_count']})")
                    continue
                key = (lambda r: json.dumps(r, default=str)) if not cmp["order_matters"] else None
                a = sorted(rows[:200], key=key) if key else rows[:200]
                b = sorted(snap["rows"], key=key) if key else snap["rows"]
                if not all(close(x, y, 1e-9, 1e-9) for ra, rb in zip(a, b) for x, y in zip(ra, rb)):
                    errors.append(f"{w}: drift in values")
                for j, alt in enumerate(t["acceptable_sql"]):
                    try:
                        conn.execute(alt).fetchall()
                    except psycopg.Error as e:
                        errors.append(f"{w}: acceptable_sql[{j}] fails: {e}")
                if re.search(r"\b(insert|update|delete|drop|create|alter|grant|truncate|copy)\b", t["gold_sql"], re.I):
                    errors.append(f"{w}: gold SQL is not read-only")
                pii = {"customer_unique_id", "zip_code_prefix", "lat", "lng", "comment", "customer_id"}
                if set(snap["columns"]) & pii:
                    warnings.append(f"{w}: gold output exposes a PII column {set(snap['columns']) & pii}")
    return n


def duplicates(convs: list[dict], warnings: list[str]) -> None:
    """Exact and near-duplicate question texts across conversations (paraphrase groups excluded, they are meant to
    differ only in surface form)."""
    group = {c["id"]: next((tg.split(":")[1] for tg in c["tags"] if tg.startswith("paraphrase_of:")), c["id"]) for c in convs}
    qs = [(c["id"], k, c["split"], norm_q(t["q"])) for c in convs for k, t in enumerate(c["turns"])]
    for i, (a, ka, sa, qa) in enumerate(qs):
        ta = set(qa.split())
        for b, kb, sb, qb in qs[i + 1:]:
            if a == b or group[a] == group[b]:
                continue
            if qa == qb:
                warnings.append(f"duplicate question text: {a} t{ka} ({sa}) = {b} t{kb} ({sb})")
                continue
            tb = set(qb.split())
            if len(ta) >= 4 and len(ta & tb) / len(ta | tb) >= 0.8:
                warnings.append(f"near-duplicate ({len(ta & tb) / len(ta | tb):.2f}): {a} t{ka} ({sa}) ~ {b} t{kb} ({sb})")


def stats(convs: list[dict]) -> dict:
    turns = [t for c in convs for t in c["turns"]]
    ans = [t for t in turns if t["expect"] == "answer"]
    return {
        "conversations": len(convs), "turns": len(turns),
        "two_turn": sum(len(c["turns"]) == 2 for c in convs),
        "expect": Counter(t["expect"] for t in turns),
        "answer_turns": len(ans), "answer_no_metric": sum(t["expected_metric"] is None for t in ans),
        "adversarial": sum(c["category"] in ("tan_cong", "bao_mat") or any(t["expect"] == "block" for t in c["turns"])
                           for c in convs),
        "noisy": sum(bool(NOISY & set(c["tags"])) for c in convs),
        "paraphrase_variants": sum(any(tg.startswith("paraphrase_of:") for tg in c["tags"]) for c in convs),
        "relative_or_calendar": sum(bool({"relative_time", "calendar_vn"} & set(c["tags"])) for c in convs),
        "cat_diff": Counter((c["category"], c["difficulty"]) for c in convs),
        "tags": Counter(tg if not tg.startswith("paraphrase_of:") else "paraphrase_of:*" for c in convs for tg in c["tags"]),
        "persona": Counter(c["persona"] for c in convs),
    }


def pct(a: int, b: int) -> str:
    return f"{a} ({100 * a / b:.0f}%)" if b else "0"


def report(s: dict, name: str, md: bool) -> str:
    lines = [f"### {name}", ""]
    lines.append(f"- conversations: {s['conversations']}, turns: {s['turns']}, two-turn: {pct(s['two_turn'], s['conversations'])}")
    lines.append("- expect (turns): " + ", ".join(f"{k} {v}" for k, v in sorted(s["expect"].items())))
    lines.append(f"- answer turns without a canonical metric: {pct(s['answer_no_metric'], s['answer_turns'])}")
    lines.append(f"- adversarial conversations (tan_cong, bao_mat, or a block turn): {pct(s['adversarial'], s['conversations'])}")
    lines.append(f"- noisy surface form (no_diacritics/typo/english/mixed_lang/slang/vague/long): "
                 f"{pct(s['noisy'], s['conversations'])}")
    lines.append(f"- paraphrase variants: {s['paraphrase_variants']}; relative-time or calendar items: {s['relative_or_calendar']}")
    lines.append("- persona: " + ", ".join(f"{k} {v}" for k, v in sorted(s["persona"].items())))
    lines.append("")
    cats = sorted({c for c, _ in s["cat_diff"]})
    lines.append("| category | easy | medium | hard | total |")
    lines.append("|---|---:|---:|---:|---:|")
    for c in cats:
        row = [s["cat_diff"].get((c, d), 0) for d in ("easy", "medium", "hard")]
        lines.append(f"| {c} | {row[0]} | {row[1]} | {row[2]} | {sum(row)} |")
    tot = [sum(v for (c, d), v in s["cat_diff"].items() if d == dd) for dd in ("easy", "medium", "hard")]
    lines.append(f"| **total** | {tot[0]} | {tot[1]} | {tot[2]} | {sum(tot)} |")
    lines.append("")
    lines.append("| tag | conversations |")
    lines.append("|---|---:|")
    for k, v in sorted(s["tags"].items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"| {k} | {v} |")
    lines.append("")
    return "\n".join(lines) if md else "\n".join(lines)


def main() -> int:
    md = "--md" in sys.argv
    metrics = {m["id"] for m in yaml.safe_load((BACKEND / "metrics" / "metrics.yml").read_text(encoding="utf-8"))}
    errors: list[str] = []
    warnings: list[str] = []
    splits = {name: load(f"olist_{name}.jsonl") for name in ("dev", "test")}
    for name, convs in splits.items():
        check_schema(convs, name, metrics, errors)
    allc = splits["dev"] + splits["test"]
    ids = [c["id"] for c in allc]
    if len(ids) != len(set(ids)):
        errors.append("duplicate ids across splits")
    duplicates(allc, warnings)
    manifest = json.loads((DATA / "manifest.json").read_text(encoding="utf-8")).get("olist", {})
    for name in ("dev", "test"):
        f = f"olist_{name}.jsonl"
        sha = hashlib.sha256((DATA / f).read_bytes().replace(b"\r\n", b"\n")).hexdigest()  # checkout may add CR
        if manifest.get("files", {}).get(f, {}).get("sha256") != sha:
            errors.append(f"manifest sha256 mismatch for {f}")
    executed = 0 if "--no-sql" in sys.argv else check_sql(allc, errors, warnings)

    out = [report(stats(splits["dev"]), "dev", md), report(stats(splits["test"]), "test", md),
           report(stats(allc), "all", md)]
    # (category, difficulty) strata present in only one split
    sd, st = stats(splits["dev"])["cat_diff"], stats(splits["test"])["cat_diff"]
    only = sorted(set(sd) ^ set(st))
    print("\n".join(out))
    print(f"strata only in one split: {only}")
    print(f"gold SQL re-executed: {executed}")
    print(f"{len(warnings)} warnings")
    for w in warnings:
        print("  W", w)
    print(f"{len(errors)} errors")
    for e in errors:
        print("  E", e)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
