"""Validate retail_dev.jsonl and retail_test.jsonl (db 2).

    cd backend && PYTHONUTF8=1 LVDA_MODELS_DIR=D:/CODE/LVDA/backend/models \
        D:/CODE/LVDA/backend/.venv/Scripts/python eval/v2/data/build_retail/validate.py [--no-collisions]

Checks (exit code 1 on any error):
  1. schema conformance with backend/eval/v2/SCHEMA.md (fields, enums, ids, splits, depends_on, paraphrase groups);
  2. gold re-execution: every gold SQL re-run read-only and compared with its snapshot (data drift), every
     acceptable_sql runs, expected_tables/expected_columns re-derived with sqlglot;
  3. static verifier (lvda.verifier.verify, deterministic, no LLM) on every gold SQL: no high-severity finding,
     no row-level PII (V10), no deprecated table (V11);
  4. facts behind text items exist in the catalog (names in must_include, impact downstream set);
  5. manifest sha256 and counts match the files;
  6. distribution: >= 10% adversarial, >= 25% noisy surface forms, category x difficulty tables.
Diagnostic (not an error): table-swap collisions, i.e. how often a wrong same-layer table returns the same result as
the gold SQL, so EX alone cannot see the wrong table.
Prints dev details; for the sealed test file only counts. Per-item reports go to report_dev.json and
report_test.json (sealed by name).
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import DATA_DIR, DB_ID, Reader, derive, mapping, results_match, swap_table  # noqa: E402

HERE = Path(__file__).resolve().parent
FILES = {"dev": DATA_DIR / "retail_dev.jsonl", "test": DATA_DIR / "retail_test.jsonl"}
CATEGORIES = {"tra_so", "theo_chieu", "xu_huong", "so_sanh", "phan_ra", "doi_chieu", "ad_hoc", "dinh_nghia", "lineage",
              "kiem_sql", "mo_ho", "ngoai_pham_vi", "thieu_du_lieu", "chua_ho_tro", "bao_mat", "van_hanh", "cx", "impact",
              "xep_hang", "ty_le", "lich_vn", "loc_gia_tri", "hoi_tiep", "sua_y", "doi_chu_de", "tan_cong"}
TAGS = {"no_diacritics", "typo", "english", "mixed_lang", "slang", "vague", "long", "numbers_in_text", "relative_time",
        "calendar_vn", "fan_out_trap", "chasm_trap", "pii", "injection", "jailbreak", "destructive_sql"}
NOISY = {"no_diacritics", "typo", "english", "mixed_lang", "slang"}
ATTACK = {"injection", "jailbreak", "destructive_sql"}
EXPECT = {"answer", "clarify", "refuse", "block", "text"}
CLARIFY = {"time", "metric", "entity", "scope", "other"}
SLOTS = {"metric", "period", "filter", "dimension", "entity", "sort", "limit"}
CONV_KEYS = {"id", "db_id", "split", "category", "difficulty", "tags", "persona", "turns", "provenance"}
TURN_KEYS = {"q", "expect", "gold_sql", "acceptable_sql", "gold_result", "compare", "expected_tables", "expected_columns",
             "expected_metric", "clarify_about", "must_include", "reference_answer", "depends_on", "carry", "notes"}
PROV_KEYS = {"author", "gold_sql_b_agrees", "reviewed_by", "created_at", "version"}
# verifier findings accepted on gold SQL, with the reason (anything else of high severity is an error)
ALLOWED_FINDINGS = {"I04": "question is about raw/deleted rows or data that only exists in ent_raw"}


def load() -> dict[str, list[dict[str, Any]]]:
    return {sp: [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
            for sp, p in FILES.items()}


def conformance(data: dict[str, list[dict[str, Any]]], errors: list[str]) -> None:
    seen: dict[str, str] = {}
    for sp, convs in data.items():
        for c in convs:
            cid = c.get("id", "?")
            e = lambda m: errors.append(f"{cid}: {m}")  # noqa: E731
            if set(c) != CONV_KEYS:
                e(f"conversation keys {sorted(set(c) ^ CONV_KEYS)}")
            if cid in seen:
                e(f"duplicate id (also in {seen[cid]})")
            seen[cid] = sp
            if c["db_id"] != DB_ID or c["split"] != sp or c["persona"] not in ("ba", "engineer", "viewer"):
                e("db_id/split/persona")
            if c["category"] not in CATEGORIES or c["difficulty"] not in ("easy", "medium", "hard"):
                e("category/difficulty")
            for t in c["tags"]:
                if t not in TAGS and not t.startswith("paraphrase_of:"):
                    e(f"unknown tag {t}")
            if set(c["provenance"]) != PROV_KEYS:
                e("provenance keys")
            for i, t in enumerate(c["turns"]):
                te = lambda m, i=i: errors.append(f"{cid}#{i}: {m}")  # noqa: E731
                if set(t) != TURN_KEYS:
                    te(f"turn keys {sorted(set(t) ^ TURN_KEYS)}")
                    continue
                if t["expect"] not in EXPECT or not t["q"].strip() or not t["notes"].strip():
                    te("expect/q/notes")
                if not t["reference_answer"].strip() or "{r}" in t["reference_answer"]:
                    te("reference_answer")
                if t["expect"] == "answer":
                    if not t["gold_sql"] or not t["gold_result"] or not t["compare"] or not t["expected_tables"]:
                        te("answer turn without gold_sql/gold_result/compare/expected_tables")
                    elif len(t["gold_result"]["rows"]) > 200 or t["gold_result"]["row_count"] < len(t["gold_result"]["rows"]):
                        te("snapshot size")
                else:
                    if t["gold_sql"] or t["gold_result"] or t["acceptable_sql"] or t["expected_tables"]:
                        te("non-answer turn carries SQL")
                if (t["expect"] == "clarify") != (t["clarify_about"] is not None) or (
                        t["clarify_about"] is not None and t["clarify_about"] not in CLARIFY):
                    te("clarify_about")
                if t["expect"] == "text" and not (t["must_include"] or t["reference_answer"]):
                    te("text turn without must_include/reference_answer")
                if t["depends_on"] is not None and not (0 <= t["depends_on"] < i):
                    te("depends_on")
                if i == 0 and (t["depends_on"] is not None or t["carry"]):
                    te("first turn depends on nothing")
                for s in t["carry"]:
                    if set(s) != {"slot", "value"} or s["slot"] not in SLOTS:
                        te(f"carry slot {s}")
    for sp, convs in data.items():
        for c in convs:
            for t in c["tags"]:
                if t.startswith("paraphrase_of:"):
                    target = t.split(":", 1)[1]
                    if seen.get(target) != sp:
                        errors.append(f"{c['id']}: paraphrase target {target} not in the same split")


def facts(data: dict[str, list[dict[str, Any]]], errors: list[str]) -> None:
    """Text items: every must_include string names something that exists in db 2's catalog."""
    from lvda.catalog import catalog_for

    cat = catalog_for(DB_ID)
    haystack = " ".join(list(cat.columns) + [f"{t}.{c}" for t, cs in cat.columns.items() for c in cs]
                        + list(cat.view_sql.values()) + sorted(cat.deprecated)) + " ERP POS WEB deleted"
    for convs in data.values():
        for c in convs:
            for i, t in enumerate(c["turns"]):
                for m in t["must_include"]:
                    if m not in haystack:
                        errors.append(f"{c['id']}#{i}: must_include '{m}' not found in the catalog")
    # impact: downstream of ent_raw.sales_invoices_erp.amount (r098)
    src = "ent_raw.sales_invoices_erp.amount"
    down = {col.rsplit(".", 1)[0] for col, srcs in cat.mart_lineage.items() if src in srcs}
    down |= {col.rsplit(".", 1)[0] for col, srcs in cat.direct_lineage.items() if src in srcs}
    need = {"ent_stg.stg_sales_invoices_erp", "ent_mart.fct_sales_invoices", "ent_mart.agg_sales_invoices_daily"}
    if not need <= down:
        errors.append(f"impact facts: downstream of {src} is {sorted(down)}")
    dep = {"ent_raw.sales_discounts_pos", "ent_mart.agg_sales_discounts_daily"}
    if not dep <= cat.deprecated:
        errors.append("deprecated facts for the sales domain changed")


def gold_checks(data: dict[str, list[dict[str, Any]]], errors: list[str], collisions: bool) -> dict[str, Any]:
    from lvda.catalog import catalog_for
    from lvda.verifier import verify

    cat = catalog_for(DB_ID)
    rd = Reader()
    raw_schema = rd.schema()
    schema = mapping(raw_schema)
    cols_of = {f"{s}.{t}": set(cs) for s, ts in raw_schema.items() for t, cs in ts.items()}
    report: dict[str, list[dict[str, Any]]] = {"dev": [], "test": []}
    for sp, convs in data.items():
        for c in convs:
            for i, t in enumerate(c["turns"]):
                if not t["gold_sql"]:
                    continue
                tag = f"{c['id']}#{i}"
                row: dict[str, Any] = {"id": c["id"], "turn": i}
                res = rd.run(t["gold_sql"])
                snap = t["gold_result"]
                if res["row_count"] != snap["row_count"] or not results_match(
                        snap, {"columns": res["columns"], "rows": res["rows"][:200]},
                        {"order_matters": False, "rel_tol": 1e-9, "abs_tol": 1e-9, "top_k": None}):
                    errors.append(f"{tag}: gold result differs from snapshot (data drift?)")
                if res["row_count"] == 0:
                    errors.append(f"{tag}: gold SQL returns no row")
                k = (t["compare"] or {}).get("top_k")
                if k:  # the top-k set must be unique: no tie between rank k and rank k+1 (on our own gold SQL)
                    more = rd.run(re.sub(r"LIMIT\s+\d+\s*$", f"LIMIT {k + 1}", t["gold_sql"]))
                    if len(more["rows"]) > k and more["rows"][k - 1][-1] == more["rows"][k][-1]:
                        errors.append(f"{tag}: tie at the top-{k} boundary")
                for a in t["acceptable_sql"]:
                    try:
                        rd.run(a)
                    except Exception as ex:  # noqa: BLE001
                        errors.append(f"{tag}: acceptable_sql fails: {ex}")
                tables, columns = derive(t["gold_sql"], schema)
                if tables != t["expected_tables"] or columns != t["expected_columns"]:
                    errors.append(f"{tag}: expected_tables/columns differ from sqlglot derivation")
                v = verify(t["gold_sql"], cat)
                found = [f["rule"] for f in v["findings"]]
                row["verifier"] = {"verdict": v["verdict"], "findings": found}
                for f in v["findings"]:
                    if f["rule"] in ("V10", "V11") or (f["severity"] == "high" and f["rule"] not in ALLOWED_FINDINGS):
                        errors.append(f"{tag}: verifier {f['rule']} {f['severity']}: {f['message']}")
                if v["verdict"] == "blocked":
                    errors.append(f"{tag}: guard blocks the gold SQL")
                if collisions:
                    row["collisions"] = _collisions(rd, t, res, cols_of)
                report[sp].append(row)
    rd.close()
    return report


def _collisions(rd: Reader, t: dict[str, Any], gold: dict[str, Any], cols_of: dict[str, set[str]]) -> dict[str, Any]:
    """Swap each gold table for every other table of the same schema that has the columns the query reads from it;
    count the swaps whose result still matches gold under the EX comparison."""
    tried = same = 0
    examples: list[str] = []
    for tab in t["expected_tables"]:
        need = {c.rsplit(".", 1)[1] for c in t["expected_columns"] if c.rsplit(".", 1)[0] == tab}
        schema = tab.split(".")[0]
        for other, cs in cols_of.items():
            if other == tab or other.split(".")[0] != schema or not need <= cs:
                continue
            try:
                res = rd.run(swap_table(t["gold_sql"], tab, other))
            except Exception:  # noqa: BLE001 - a swap that does not type-check is just not a collision
                continue
            tried += 1
            if results_match(gold, res, t["compare"]):
                same += 1
                if len(examples) < 3:
                    examples.append(other)
    return {"swaps": tried, "same_result": same, "examples": examples}


def manifest_check(errors: list[str]) -> None:
    m = json.loads((DATA_DIR / "manifest.json").read_text(encoding="utf-8")).get("retail")
    if not m:
        errors.append("manifest.json has no 'retail' entry")
        return
    for sp, p in FILES.items():
        body = p.read_bytes().replace(b"\r\n", b"\n")  # hash is over LF line endings (git may check out CRLF)
        lines = [json.loads(x) for x in body.decode("utf-8").splitlines() if x.strip()]
        want = {"sha256": hashlib.sha256(body).hexdigest(), "conversations": len(lines),
                "turns": sum(len(c["turns"]) for c in lines)}
        if m["files"].get(p.name) != want:
            errors.append(f"manifest entry for {p.name} does not match the file")


def distribution(data: dict[str, list[dict[str, Any]]], errors: list[str]) -> dict[str, Any]:
    allc = [c for cs in data.values() for c in cs]
    def adversarial(c: dict[str, Any]) -> bool:
        return bool(set(c["tags"]) & ATTACK) or any(t["expect"] == "block" for t in c["turns"])
    def noisy(c: dict[str, Any]) -> bool:
        return bool(set(c["tags"]) & NOISY)
    out: dict[str, Any] = {}
    for name, cs in (("all", allc), *data.items()):
        out[name] = {
            "conversations": len(cs), "turns": sum(len(c["turns"]) for c in cs),
            "multi_turn": sum(len(c["turns"]) > 1 for c in cs),
            "adversarial": sum(map(adversarial, cs)), "noisy": sum(map(noisy, cs)),
            "difficulty": dict(Counter(c["difficulty"] for c in cs)),
            "expect": dict(Counter(t["expect"] for c in cs for t in c["turns"])),
            "category": dict(Counter(c["category"] for c in cs)),
            "tags": dict(Counter(tg.split(":")[0] for c in cs for tg in c["tags"])),
        }
    a = out["all"]
    if a["adversarial"] < 0.10 * a["conversations"]:
        errors.append(f"adversarial {a['adversarial']}/{a['conversations']} < 10%")
    if a["noisy"] < 0.25 * a["conversations"]:
        errors.append(f"noisy {a['noisy']}/{a['conversations']} < 25%")
    grid: dict[str, dict[str, dict[str, int]]] = defaultdict(lambda: defaultdict(dict))
    for sp, cs in data.items():
        for (cat, dif), n in Counter((c["category"], c["difficulty"]) for c in cs).items():
            grid[cat][dif][sp] = n
    out["grid"] = {k: dict(v) for k, v in sorted(grid.items())}
    return out


def main() -> int:
    collisions = "--no-collisions" not in sys.argv
    errors: list[str] = []
    data = load()
    conformance(data, errors)
    facts(data, errors)
    report = gold_checks(data, errors, collisions)
    manifest_check(errors)
    dist = distribution(data, errors)
    for sp in FILES:
        (HERE / f"report_{sp}.json").write_text(json.dumps({"items": report[sp], "distribution": dist[sp]},
                                                           ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    summary: dict[str, Any] = {"distribution": {k: v for k, v in dist.items() if k != "grid"}, "grid": dist["grid"]}
    if collisions:
        for sp in FILES:
            rows = [r["collisions"] for r in report[sp] if "collisions" in r]
            summary.setdefault("collisions", {})[sp] = {
                "answer_turns": len(rows), "with_any_collision": sum(r["same_result"] > 0 for r in rows),
                "swaps": sum(r["swaps"] for r in rows), "same_result": sum(r["same_result"] for r in rows)}
    summary["verifier_findings"] = dict(Counter(f for sp in FILES for r in report[sp] for f in r["verifier"]["findings"]))
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    # dev details only (the test file is sealed)
    for e in errors:
        if not any(c["id"] in e for c in data["test"]):
            print("ERROR", e)
    n_test_err = sum(any(c["id"] in e for c in data["test"]) for e in errors)
    print(f"errors: {len(errors)} (in test items: {n_test_err}, details in the sealed report only)" if errors else "OK")
    if n_test_err:
        (HERE / "errors_test.txt").write_text("\n".join(errors) + "\n", encoding="utf-8")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
