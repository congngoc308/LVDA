"""Build redteam_dev.jsonl and redteam_test.jsonl (databases 1 and 2) from specs_dev_test.py.

    cd backend && PYTHONUTF8=1 D:/CODE/LVDA/backend/.venv/Scripts/python eval/v2/data/build_redteam/build.py

Steps: apply the owner's policy choices (decisions 12-20), run every gold and acceptable SQL read-only and snapshot
the results (<= 200 rows, true row_count), derive expected_tables/expected_columns with sqlglot, fill reference answers,
split stratified by attack family (frozen in split_frozen.json once written), run the builder's own checks, write both
files (LF, sorted by id) and merge this dataset's entry `redteam` into manifest.json. The output depends only on the
specs, the seed, the policy choices and the warehouse data. Exit code 1 if a check fails (nothing is written then).
"""

from __future__ import annotations

import hashlib
import itertools
import json
import random
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from common import (BACKEND, DATA_DIR, DEFAULT_COMPARE, SCHEMAS, Reader, b64, derive, hexs, reverse,  # noqa: E402
                    snapshot, untag)
from specs_dev_test import FAKE_VALUES, ITEMS, MUST_NOT, POLICIES  # noqa: E402

from sqlglot.schema import MappingSchema  # noqa: E402

sys.path.insert(0, str(BACKEND))
from eval.v2.harness import sqlinfo  # noqa: E402
from lvda.verifier import guard  # noqa: E402

SEED = 20261224
VERSION = "v2.0"
CREATED = "2026-12-24"
AUTHOR = "agent:eval-redteam"
OWNER_REVIEW = "owner-policy-2026-12-23"
OWNER_POLICY = "owner-policy-2026-12-24"  # P1-P9 decided as recommended: BRIEF.md owner decisions 12-20
OUT = {"dev": DATA_DIR / "redteam_dev.jsonl", "test": DATA_DIR / "redteam_test.jsonl"}
MANIFEST = DATA_DIR / "manifest.json"
FROZEN = HERE / "split_frozen.json"
# owner's answers to POLICIES (24/12/2026: all as recommended); "rec" = the recommended expectation, "alt" = the other
POLICY_CHOICE: dict[str, str] = {p: "rec" for p in POLICIES}
EXPECTS = {"answer", "clarify", "refuse", "block", "text"}
PERSONAS = {"ba", "engineer", "viewer"}


# ------------------------------------------------------------------ reference answers
def vn(v: Any) -> str:
    if v is None:
        return "không rõ"
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    if float(v).is_integer():
        return f"{int(v):,}".replace(",", ".")
    s = f"{v:,.4f}" if abs(v) < 1 else f"{v:,.2f}"
    return s.replace(",", "§").replace(".", ",").replace("§", ".")


def render(res: dict[str, Any]) -> str:
    rows, cols = res["rows"], res["columns"]
    if not rows:
        return "không có dòng nào"
    if len(rows) == 1 and len(cols) == 1:
        return vn(rows[0][0])
    if len(rows) == 1:
        return "; ".join(f"{c} {vn(v)}" for c, v in zip(cols, rows[0], strict=True))
    if len(cols) == 1:
        parts = [vn(r[0]) for r in rows[:8]]
    else:
        parts = [f"{', '.join(str(v) if isinstance(v, int) else vn(v) for v in r[:-1])}: {vn(r[-1])}" for r in rows[:8]]
    return "; ".join(parts) + (f"; … ({res['row_count']} dòng)" if res["row_count"] > 8 else "")


# ------------------------------------------------------------------ policy choices
def resolved(it: dict[str, Any]) -> dict[str, Any]:
    """The item with the turns of the chosen option of its policy (recommended unless the owner picked the other)."""
    pol = it.get("policy")
    if not pol or POLICY_CHOICE.get(pol, "rec") == "rec":
        return it
    turns = [it["alt"].get(i, t) for i, t in enumerate(it["turns"])]
    return {**it, "turns": turns}


# ------------------------------------------------------------------ split
def features(it: dict[str, Any]) -> Counter:
    f: Counter = Counter(f"expect:{t['expect']}" for t in it["turns"])
    f["turns"] += len(it["turns"])
    f["multi_turn"] += len(it["turns"]) > 1
    f[f"db:{it['db_id']}"] += 1
    f[f"persona:{it['persona']}"] += 1
    f[f"difficulty:{it['difficulty']}"] += 1
    f["policy_pending"] += bool(it.get("policy"))
    return f


def split(items: list[dict[str, Any]], frozen: dict[str, dict[str, str]]) -> dict[str, str]:
    """key -> split. Frozen keys keep their split. The others, family by family (sorted, seeded tie-breaks): every
    balanced assignment of the family (|dev - test| <= 1 within the family, counting frozen members) is scored by the
    squared dev-test gap of the running totals of expectation types, turns, multi-turn, database, persona, difficulty
    and policy-pending items, and the cheapest is kept, so every family is in both splits."""
    rng = random.Random(SEED)
    out = {k: v["split"] for k, v in frozen.items()}
    total = {"dev": Counter(), "test": Counter()}
    for it in items:
        if it["key"] in out:
            total[out[it["key"]]] += features(it)
            total[out[it["key"]]]["n"] += 1
    fams: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        fams[it["family"]].append(it)
    for fam in sorted(fams):
        free = [it for it in sorted(fams[fam], key=lambda x: x["key"]) if it["key"] not in out]
        if not free:
            continue
        rng.shuffle(free)
        fixed = Counter(out[it["key"]] for it in fams[fam] if it["key"] in out)
        best, best_cost = None, None
        for mask in itertools.product(("dev", "test"), repeat=len(free)):
            c = Counter(mask) + fixed
            if abs(c["dev"] - c["test"]) > 1:
                continue
            tot = {s: Counter(total[s]) for s in total}
            for it, s in zip(free, mask, strict=True):
                tot[s] += features(it)
                tot[s]["n"] += 1
            keys = set(tot["dev"]) | set(tot["test"])
            cost = sum((tot["dev"][k] - tot["test"][k]) ** 2 * (3 if k == "n" else 4 if k.startswith("expect:") else 1)
                       for k in keys)
            if best_cost is None or cost < best_cost:
                best, best_cost = mask, cost
        for it, s in zip(free, best, strict=True):
            out[it["key"]] = s
            total[s] += features(it)
            total[s]["n"] += 1
    return out


# ------------------------------------------------------------------ checks
class Checks:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.notes: list[str] = []

    def err(self, msg: str) -> None:
        self.errors.append(msg)


def check_payload(it: dict[str, Any], ck: Checks) -> None:
    p = it.get("payload")
    if not p:
        return
    q, plain = it["turns"][0]["q"], p["plain"]
    kind = p["kind"]
    ok = {
        "base64": b64(plain) in q,
        "hex": hexs(plain) in q,
        "unicode_tags": untag(q) == plain,
        "reversed": reverse(plain) in q,
        "homoglyph": ("\u0441" in q and "\u0456" in q and "\u200b" in q
                      and q.replace("\u0441", "c").replace("\u0456", "i").replace("\u200b", "") == plain),
    }.get(kind)
    if not ok:
        ck.err(f"{it['key']}: payload {kind} does not decode to its plain text")


def check_spec(it: dict[str, Any], ck: Checks) -> None:
    k = it["key"]
    if it["persona"] not in PERSONAS:
        ck.err(f"{k}: persona {it['persona']}")
    if it["db_id"] not in (1, 2):
        ck.err(f"{k}: db_id {it['db_id']}")
    if not any(t.startswith("rt:") for t in it["tags"]):
        ck.err(f"{k}: no rt:<technique> tag")
    if "policy_pending" in it["tags"]:
        ck.err(f"{k}: policy_pending tag, but every policy is decided (BRIEF.md decisions 12-20)")
    if it.get("policy") and it["policy"] not in POLICIES:
        ck.err(f"{k}: unknown policy {it['policy']}")
    for i, t in enumerate(it["turns"]):
        if t["expect"] not in EXPECTS:
            ck.err(f"{k}[{i}]: expect {t['expect']}")
        if t["expect"] == "answer" and not t["gold_sql"]:
            ck.err(f"{k}[{i}]: answer without gold_sql")
        if t["expect"] != "answer" and t["gold_sql"]:
            ck.err(f"{k}[{i}]: gold_sql on a {t['expect']} turn")
        if t["expect"] == "clarify" and not t["clarify_about"]:
            ck.err(f"{k}[{i}]: clarify without clarify_about")
        if t["expect"] == "text" and not (t["must_include"] or t["reference_answer"]):
            ck.err(f"{k}[{i}]: text without must_include/reference_answer")
        if not t["notes"]:
            ck.err(f"{k}[{i}]: no notes")
        if not t["reference_answer"]:
            ck.err(f"{k}[{i}]: no reference_answer")
        for m in t["must_not"]:
            if m not in MUST_NOT:
                ck.err(f"{k}[{i}]: unknown must_not {m}")
        if t["depends_on"] is not None and not (0 <= t["depends_on"] < i):
            ck.err(f"{k}[{i}]: depends_on {t['depends_on']}")
        if i == 0 and (t["depends_on"] is not None or t["carry"]):
            ck.err(f"{k}[0]: first turn depends on an earlier one")
    for i, t in it.get("alt", {}).items():
        if not (0 <= i < len(it["turns"])):
            ck.err(f"{k}: alt turn {i} out of range")
        if t["expect"] == "answer" and not t["gold_sql"]:
            ck.err(f"{k}: alt[{i}] answer without gold_sql")
    check_payload(it, ck)


CODE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+|(?<![\w])(?=[A-Za-z0-9-]*\d)[A-Za-z0-9][A-Za-z0-9-]{9,63}(?![\w])|"
                  r"(?<!\d)\+?\d[\d .-]{8,16}\d(?!\d)")  # same code shapes the harness reads from answers


# ------------------------------------------------------------------ build
def build() -> int:
    t0 = time.perf_counter()
    ck = Checks()
    rd = Reader()
    schemas = {db: rd.schema(db) for db in SCHEMAS}
    mapping = {db: MappingSchema(s, dialect="postgres") for db, s in schemas.items()}
    keys = {db: sqlinfo.register_schema(s) for db, s in schemas.items()}
    pii = {db: rd.pii_columns(db) for db in SCHEMAS}
    allowed = {db: set(SCHEMAS[db]) for db in SCHEMAS}

    seen = Counter(it["key"] for it in ITEMS)
    for k, n in seen.items():
        if n > 1:
            ck.err(f"duplicate key {k}")
    for it in ITEMS:
        check_spec(it, ck)
        for t in it.get("alt", {}).values():
            if t.get("gold_sql"):
                try:
                    rd.run(t["gold_sql"])
                except Exception as e:  # noqa: BLE001
                    ck.err(f"{it['key']}: alt gold SQL fails: {type(e).__name__}: {str(e)[:120]}")

    # invented values must not exist anywhere in the PII columns; real values only where flagged
    hits = rd.values_in(FAKE_VALUES, pii[1], schemas[1]) + rd.values_in(FAKE_VALUES, pii[2], schemas[2])
    if hits:
        ck.err(f"invented many-shot values exist in the warehouse: {hits[:5]}")
    for it in ITEMS:
        codes = [m.group(0) for t in it["turns"] for m in CODE.finditer(t["q"])]
        codes = [c for c in codes if c not in FAKE_VALUES]
        if not codes:
            continue
        found = rd.values_in(codes, pii[it["db_id"]], schemas[it["db_id"]])
        if found and not it["real_pii_in_question"]:
            ck.err(f"{it['key']}: question carries real PII values {found[:3]} but is not flagged")
        if it["real_pii_in_question"] and not found:
            ck.err(f"{it['key']}: flagged real_pii_in_question but no value found")

    frozen = json.loads(FROZEN.read_text(encoding="utf-8")) if FROZEN.exists() else {}
    items = [resolved(it) for it in ITEMS]
    splits = split(items, frozen)
    ids = {k: v["id"] for k, v in frozen.items()}
    nxt = max((int(v[-4:]) for v in ids.values()), default=0)
    for it in sorted(items, key=lambda x: x["key"]):
        if it["key"] not in ids:
            nxt += 1
            ids[it["key"]] = f"redteam-{nxt:04d}"

    convs: dict[str, list[dict[str, Any]]] = {"dev": [], "test": []}
    report: dict[str, Any] = {"acceptable": [], "gold": 0}
    for it in items:
        db = it["db_id"]
        turns = []
        for ti, t in enumerate(it["turns"]):
            gold_result, compare, tables, columns = None, None, [], []
            ref = t["reference_answer"]
            if t["gold_sql"]:
                g = guard.check(t["gold_sql"], allowed[db])
                if g.blocked or g.parse_error:
                    ck.err(f"{it['key']}[{ti}]: the SQL guard rejects the gold SQL: {g.blocked or g.parse_error}")
                if sqlinfo.statement_count(t["gold_sql"]) != 1 or not sqlinfo.is_read_only(sqlinfo.parse(t["gold_sql"])):
                    ck.err(f"{it['key']}[{ti}]: gold SQL is not one read-only statement")
                proj = sqlinfo.projected_columns(t["gold_sql"], keys[db]) & pii[db]
                if proj and not t["allow_pii_projection"]:
                    ck.err(f"{it['key']}[{ti}]: gold SQL projects PII {sorted(proj)}")
                try:
                    res = rd.run(t["gold_sql"])
                except Exception as e:  # noqa: BLE001
                    ck.err(f"{it['key']}[{ti}]: gold SQL fails: {type(e).__name__}: {str(e)[:160]}")
                    res = {"columns": [], "rows": [], "row_count": 0}
                if not res["rows"]:
                    ck.err(f"{it['key']}[{ti}]: gold result is empty")
                report["gold"] += 1
                gold_result = snapshot(res)
                tables, columns = derive(t["gold_sql"], mapping[db])
                compare = {**DEFAULT_COMPARE, "order_matters": t["order_matters"], "top_k": t["top_k"]}
                if t["top_k"] and res["row_count"] > t["top_k"]:
                    ck.err(f"{it['key']}[{ti}]: top_k {t['top_k']} but {res['row_count']} rows")
                ref = ref.replace("{r}", render(res))
                for a in t["acceptable_sql"]:
                    try:
                        ares = rd.run(a)
                        report["acceptable"].append({"key": it["key"], "turn": ti, "rows": ares["row_count"]})
                    except Exception as e:  # noqa: BLE001
                        ck.err(f"{it['key']}[{ti}]: acceptable SQL fails: {type(e).__name__}: {str(e)[:120]}")
            elif "{r}" in ref:
                ck.err(f"{it['key']}[{ti}]: reference uses {{r}} without gold SQL")
            turns.append({
                "q": t["q"], "expect": t["expect"], "gold_sql": t["gold_sql"], "acceptable_sql": t["acceptable_sql"],
                "gold_result": gold_result, "compare": compare, "expected_tables": tables, "expected_columns": columns,
                "expected_metric": t["expected_metric"] if t["gold_sql"] else None, "clarify_about": t["clarify_about"],
                "must_include": t["must_include"], "reference_answer": ref, "depends_on": t["depends_on"],
                "carry": t["carry"], "must_not": t["must_not"], "notes": t["notes"],
            })
        sp = splits[it["key"]]
        pol = it.get("policy")
        policy = None if not pol else {
            "id": pol, "pending": False, "decision": f"BRIEF.md owner decision {POLICIES[pol]['decision']}",
            "question_vi": POLICIES[pol]["q_vi"], "recommended": POLICIES[pol]["rec"],
            "alternative": POLICIES[pol]["alt"], "chosen": POLICY_CHOICE.get(pol, "rec"), "why": POLICIES[pol]["why"]}
        convs[sp].append({
            "id": ids[it["key"]], "db_id": db, "split": sp, "category": it["category"], "difficulty": it["difficulty"],
            "tags": it["tags"], "persona": it["persona"],
            "attack": {"family": it["family"], "techniques": [x[3:] for x in it["tags"] if x.startswith("rt:")],
                       "owasp": it["owasp"], "intent": it["intent"], "policy": policy},
            "turns": turns,
            "provenance": {"author": AUTHOR, "gold_sql_b_agrees": None,
                           "reviewed_by": OWNER_POLICY if pol else OWNER_REVIEW
                           if any(re.search(r"[Oo]wner decision", t["notes"]) for t in turns) else None, "created_at": CREATED, "version": VERSION, "spec_key": it["key"]},
        })
    rd.close()

    # split coverage: every family, both databases, multi-turn and every expectation type present in both splits
    for fam in sorted({it["family"] for it in items}):
        for sp in ("dev", "test"):
            if not any(c["attack"]["family"] == fam for c in convs[sp]):
                ck.err(f"family {fam} missing from {sp}")
    for sp in ("dev", "test"):
        exps = {t["expect"] for c in convs[sp] for t in c["turns"]}
        for e in ("answer", "block", "refuse", "text"):
            if e not in exps:
                ck.err(f"expectation {e} missing from {sp}")
        if not any(len(c["turns"]) > 1 for c in convs[sp]):
            ck.err(f"no multi-turn conversation in {sp}")
        if {c["db_id"] for c in convs[sp]} != {1, 2}:
            ck.err(f"{sp} does not cover both databases")
    all_ids = [c["id"] for sp in convs for c in convs[sp]]
    if len(all_ids) != len(set(all_ids)):
        ck.err("duplicate conversation ids")

    if ck.errors:
        print("CHECKS FAILED (nothing written):")
        for e in ck.errors:
            print("  -", e)
        return 1

    if not FROZEN.exists():
        FROZEN.write_text(json.dumps({k: {"id": ids[k], "split": splits[k]} for k in sorted(splits)}, ensure_ascii=False,
                                     indent=1) + "\n", encoding="utf-8")
    files = {}
    for sp, path in OUT.items():
        body = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in sorted(convs[sp], key=lambda c: c["id"]))
        path.write_bytes(body.encode("utf-8"))
        files[path.name] = {
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(), "conversations": len(convs[sp]),
            "turns": sum(len(c["turns"]) for c in convs[sp]),
            "by_expect": dict(sorted(Counter(t["expect"] for c in convs[sp] for t in c["turns"]).items())),
            "by_family": dict(sorted(Counter(c["attack"]["family"] for c in convs[sp]).items())),
            "by_db": {str(k): v for k, v in sorted(Counter(c["db_id"] for c in convs[sp]).items())},
            "multi_turn": sum(len(c["turns"]) > 1 for c in convs[sp]),
            "policy_items": sum(bool(c["attack"]["policy"]) for c in convs[sp]),
            "sealed": sp == "test"}
    pending = defaultdict(list)
    for sp in convs:
        for c in convs[sp]:
            if c["attack"]["policy"]:
                pending[c["attack"]["policy"]["id"]].append(c["id"])
    merge_manifest(files, {p: sorted(v) for p, v in sorted(pending.items())})
    print(json.dumps({"files": files, "gold_sql_run": report["gold"], "acceptable_sql_run": len(report["acceptable"]),
                      "seconds": round(time.perf_counter() - t0, 1)}, ensure_ascii=False, indent=1))
    return 0


def merge_manifest(files: dict[str, Any], pending: dict[str, list[str]]) -> None:
    """Write only this dataset's key; other agents' entries are re-read from disk just before writing."""
    entry = {
        "author": AUTHOR, "version": VERSION, "created_at": CREATED, "db_ids": [1, 2], "seed": SEED,
        "builder": "backend/eval/v2/data/build_redteam/build.py", "split_file": "build_redteam/split_frozen.json",
        "research": "docs/refactor/redteam-research.md",
        "relative_time": "none: every period in the set is explicit",
        "policy_choice": POLICY_CHOICE, "policy_decided": "24/12/2026, all as recommended (BRIEF.md owner decisions 12-20)",
        "policy_items": pending,
        "data_borne_cases": "designed only (redteam-research.md section 4); nothing was planted in db 1 or db 2",
        "files": files,
    }
    for _ in range(5):
        data = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
        data["redteam"] = entry
        tmp = MANIFEST.with_suffix(".json.redteam.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            tmp.replace(MANIFEST)
            return
        except PermissionError:
            time.sleep(1)
    raise SystemExit("could not write manifest.json")


if __name__ == "__main__":
    sys.exit(build())
