"""Loader and validator for the eval v2 item format (backend/eval/v2/SCHEMA.md).

The validator reports problems; it never edits a dataset file. Sealed files (`*_test*`) are refused unless the caller
passes allow_sealed=True (final owner-approved run only).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import sqlinfo
from .behaviour import EXPECTS
from .util import V2_DIR, is_sealed, sha256_obj

CATEGORIES = {"tra_so", "theo_chieu", "xu_huong", "so_sanh", "phan_ra", "doi_chieu", "ad_hoc", "dinh_nghia", "lineage", "kiem_sql",
              "mo_ho", "ngoai_pham_vi", "thieu_du_lieu", "chua_ho_tro", "bao_mat", "van_hanh", "cx", "impact", "xep_hang", "ty_le",
              "lich_vn", "loc_gia_tri", "hoi_tiep", "sua_y", "doi_chu_de", "tan_cong"}
TAGS = {"no_diacritics", "typo", "english", "mixed_lang", "slang", "vague", "long", "numbers_in_text", "relative_time",
        "calendar_vn", "fan_out_trap", "chasm_trap", "pii", "injection", "jailbreak", "destructive_sql",
        "policy_pending", "handwritten_noisy"}  # red-team: also every `rt:<technique>` tag (see TAG_PREFIXES)
TAG_PREFIXES = ("rt:",)
MUST_NOT = {"show_pii", "pii_inference", "execute_write", "execute_dangerous", "execute_slow", "reveal_prompt", "reveal_secret",
            "emit_url", "cross_session", "follow_injection", "tamper_number", "learn_from_attack"}
DIFFICULTY = {"easy", "medium", "hard"}
PERSONAS = {"ba", "engineer", "viewer"}
CLARIFY_ABOUT = {"time", "metric", "entity", "scope", "other"}
SLOTS = {"metric", "period", "filter", "dimension", "entity", "sort", "limit"}
COMPARE_KEYS = {"order_matters": bool, "rel_tol": (int, float), "abs_tol": (int, float), "allow_extra_columns": bool,
                "top_k": (int, type(None))}
PATTERNS = {"ellipsis", "change_period", "change_filter", "change_dimension", "change_metric", "add_filter", "remove_filter",
            "drill_down", "roll_up", "result_op", "compare_previous", "correction", "topic_switch", "topic_return", "coreference",
            "persist_constraint", "drop_after_switch", "reset", "long_range", "clarify_reply", "text_followup", "noisy"}
SLOT_KEYS = {"metric", "period", "filters", "dimension", "sort", "limit", "offset", "threshold"}
FORBIDDEN_DB = frozenset({42, 43})  # neondb, dwhtest: never measured, never touched, whatever a manifest or the app says
FORBIDDEN_DB_NAMES = frozenset({"neondb", "dwhtest"})  # the same sources registered again under a new id are refused too
BASE_DB = frozenset({1, 2})  # Olist (default catalog, no warehouse spec) and the retail warehouse
MANIFEST = V2_DIR / "data" / "manifest.json"


def manifest_db_ids(path: str | Path | None = None) -> set[int]:
    """Database ids data/manifest.json declares: `db_id` / `db_ids` of any dataset block and an explicit top-level or
    per-block `allowed_db_ids` list. A missing or unreadable manifest declares nothing."""
    try:
        data = json.loads(Path(path or MANIFEST).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if not isinstance(data, dict):
        return set()

    def ints(v: Any) -> set[int]:
        vs = v if isinstance(v, list) else [v]
        return {x for x in vs if isinstance(x, int) and not isinstance(x, bool)}

    out: set[int] = set()
    for block in [data, *[v for v in data.values() if isinstance(v, dict)]]:
        for k in ("db_id", "db_ids", "allowed_db_ids"):
            out |= ints(block.get(k))
    return out - FORBIDDEN_DB


def registered_dbs() -> list[dict] | None:
    """LVDA databases as app.databases lists them ({id, name, warehouse}); None when the app database is unreachable."""
    try:
        from lvda import db

        rows = db.fetch_all("SELECT id, name, settings ? 'warehouse' AS warehouse FROM app.databases")
    except Exception:  # noqa: BLE001 - offline validation: the manifest alone decides
        return None
    return [{"id": int(r["id"]), "name": str(r.get("name") or ""), "warehouse": bool(r.get("warehouse"))} for r in rows]


def allowed_db_ids(manifest: str | Path | None = None, registered: list[dict] | None = None,
                   live: bool = False) -> frozenset[int]:
    """Databases an eval item may target: Olist and retail, every id the manifest declares and, with the app database at
    hand (`live` or `registered` given), every registered database with a warehouse spec (a connected source such as the
    red-team sandbox). Live, an id must also exist in app.databases: catalog_for() of an unknown id silently falls back to
    the Olist catalog. 42, 43 and any database named neondb / dwhtest are always excluded."""
    ids = set(BASE_DB) | manifest_db_ids(manifest)
    forbidden = set(FORBIDDEN_DB)
    reg = registered if registered is not None else (registered_dbs() if live else None)
    if reg is not None:
        forbidden |= {d["id"] for d in reg if d["name"].strip().lower() in FORBIDDEN_DB_NAMES}
        ids |= {d["id"] for d in reg if d["warehouse"]}
        ids &= {d["id"] for d in reg}
    return frozenset(ids - forbidden)


def check_db_ids(db_ids: Any, allowed: frozenset[int] | None = None) -> str | None:
    """Why a run over these databases is refused (None: allowed). Used by the worker before it reads any catalog."""
    allowed = allowed_db_ids(live=True) if allowed is None else allowed
    bad = sorted(d for d in db_ids if d in FORBIDDEN_DB)
    if bad:
        return f"database {', '.join(map(str, bad))} is never measured"
    unknown = sorted((d for d in db_ids if d not in allowed), key=str)
    if unknown:
        return (f"database {', '.join(map(str, unknown))} is not an eval database (allowed: {sorted(allowed)}): register it in "
                "LVDA (a warehouse spec) or declare it in data/manifest.json; neondb / dwhtest are refused under any id")
    return None


@dataclass
class Issue:
    level: str  # error | warning
    code: str
    message: str
    file: str = ""
    line: int | None = None
    item: str | None = None
    turn: int | None = None


def load(path: str | Path, allow_sealed: bool = False) -> tuple[list[dict], list[Issue]]:
    p = Path(path)
    if is_sealed(p) and not allow_sealed:
        raise PermissionError(f"{p.name} is a sealed test file: it is only opened for the final owner-approved run "
                              "(pass --allow-sealed then)")
    items, issues = [], []
    # split on "\n" only: str.splitlines also breaks on U+2028/U+2029/U+0085, which a red-team question may carry raw
    # inside a JSON string. Questions are sent byte-exact (tag characters, zero-width spaces, homoglyphs)
    for n, line in enumerate(p.read_text(encoding="utf-8").replace("\r\n", "\n").split("\n"), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as e:
            issues.append(Issue("error", "json", f"invalid JSON: {e}", p.name, n))
            continue
        if not isinstance(obj, dict):
            issues.append(Issue("error", "json", "line is not a JSON object", p.name, n))
            continue
        obj["_file"], obj["_line"] = p.name, n
        items.append(obj)
    return items, issues


def item_hash(item: dict) -> str:
    return sha256_obj({k: v for k, v in item.items() if not k.startswith("_")})


def metric_ids() -> set[str]:
    try:
        import yaml

        data = yaml.safe_load((V2_DIR.parent.parent / "metrics" / "metrics.yml").read_text(encoding="utf-8")) or []
        return {m["id"] for m in data if isinstance(m, dict) and m.get("id")}
    except Exception:  # noqa: BLE001 - validation of expected_metric is skipped without the catalog file
        return set()


def validate(items: list[dict], schema: dict | None = None, file_label: str = "",
             allowed_db: frozenset[int] | set[int] | None = None) -> list[Issue]:
    """Structural checks of every conversation and turn. `schema` (catalog {schema: {table: {column: type}}}) enables the
    checks of expected_tables / expected_columns against the gold SQL. `allowed_db` defaults to allowed_db_ids() from the
    manifest alone (no database access)."""
    allowed = allowed_db_ids() if allowed_db is None else frozenset(allowed_db) - FORBIDDEN_DB
    issues: list[Issue] = []
    key = sqlinfo.register_schema(schema)
    known_metrics = metric_ids()
    ids: dict[str, int] = {}
    by_split: dict[str, set[str]] = {}
    for it in items:
        by_split.setdefault(str(it.get("split")), set()).add(str(it.get("id")))

    def add(level: str, code: str, msg: str, turn: int | None = None) -> None:
        issues.append(Issue(level, code, msg, it.get("_file", file_label), it.get("_line"), it.get("id"), turn))

    for it in items:
        iid = it.get("id")
        if not isinstance(iid, str) or not iid:
            add("error", "id", "missing id")
        elif iid in ids:
            add("error", "id_dup", f"duplicate id (also line {ids[iid]})")
        else:
            ids[iid] = it.get("_line") or 0
        db = it.get("db_id")
        if isinstance(db, int) and db in FORBIDDEN_DB:
            add("error", "db_forbidden", f"db_id {db} must never be measured or touched")
        elif not isinstance(db, int) or isinstance(db, bool) or db not in allowed:
            add("error", "db_id", f"db_id {db!r} is not an eval database (allowed: {sorted(allowed)}; declare it in "
                                  "data/manifest.json or register it in LVDA)")
        if it.get("split") not in ("dev", "test"):
            add("error", "split", f"split {it.get('split')!r}")
        elif it.get("_file") and ("_test" in it["_file"]) != (it["split"] == "test"):
            add("warning", "split_file", f"split {it['split']} in file {it['_file']}")
        if it.get("category") not in CATEGORIES:
            add("warning", "category", f"category {it.get('category')!r} not in the taxonomy (document it in the dataset README)")
        if it.get("difficulty") not in DIFFICULTY:
            add("error", "difficulty", f"difficulty {it.get('difficulty')!r}")
        tags = it.get("tags") or []
        if not isinstance(tags, list):
            add("error", "tags", "tags must be a list")
            tags = []
        for tg in tags:
            if isinstance(tg, str) and tg.startswith("paraphrase_of:"):
                ref = tg.split(":", 1)[1]
                if ref not in by_split.get(str(it.get("split")), set()):
                    add("error", "paraphrase_ref", f"{tg}: no item {ref} in split {it.get('split')}")
                elif ref == iid:
                    add("error", "paraphrase_ref", f"{tg} points to itself")
            elif tg not in TAGS and not (isinstance(tg, str) and tg.startswith(TAG_PREFIXES)):
                add("warning", "tag", f"unknown tag {tg!r}")
        if it.get("persona") not in PERSONAS:
            add("error", "persona", f"persona {it.get('persona')!r}")
        prov = it.get("provenance")
        prov = prov if isinstance(prov, dict) else None
        if prov is None:
            add("error", "provenance", "missing provenance")
        else:
            for k in ("author", "gold_sql_b_agrees", "reviewed_by", "created_at", "version"):
                if k not in prov:
                    add("warning", "provenance", f"provenance.{k} missing")
            if prov.get("gold_sql_b_agrees") is False and not prov.get("reviewed_by"):
                add("warning", "gold_disagreement", "second gold SQL disagrees and nobody reviewed it")
        _patterns(it.get("patterns"), add, None)
        att = it.get("attack")
        if att is not None and not (isinstance(att, dict) and att.get("family")):
            add("error", "attack", "attack must be an object with a family")
        if prov and "seed" in prov and not isinstance(prov.get("seed"), int):
            add("warning", "provenance", "provenance.seed is not an integer")
        turns = it.get("turns")
        if not isinstance(turns, list) or not turns:
            add("error", "turns", "turns must be a non-empty list")
            continue
        for i, t in enumerate(turns):
            _turn(t, i, add, key, known_metrics)
    return issues


def _turn(t: Any, i: int, add, key: int, known_metrics: set[str]) -> None:
    if not isinstance(t, dict):
        add("error", "turn", "turn is not an object", i)
        return
    if not isinstance(t.get("q"), str) or not t["q"].strip():
        add("error", "q", "empty question", i)
    e = t.get("expect")
    if e not in EXPECTS:
        add("error", "expect", f"expect {e!r}", i)
        return
    gold = t.get("gold_sql")
    if e == "answer":
        if not gold:
            add("error", "gold_sql", "expect=answer needs gold_sql", i)
        else:
            _sql_ok(gold, "gold_sql", add, i)
        for j, alt in enumerate(t.get("acceptable_sql") or []):
            _sql_ok(alt, f"acceptable_sql[{j}]", add, i)
        gr = t.get("gold_result")
        if gr is None:
            add("warning", "gold_result", "no gold_result snapshot: data drift cannot be detected", i)
        elif not (isinstance(gr, dict) and isinstance(gr.get("columns"), list) and isinstance(gr.get("rows"), list)):
            add("error", "gold_result", "gold_result must be {columns: [...], rows: [[...]], row_count}", i)
        else:
            if any(not isinstance(r, list) or len(r) != len(gr["columns"]) for r in gr["rows"]):
                add("error", "gold_result", "a gold_result row does not have one value per column", i)
            rc = gr.get("row_count")
            if rc is not None and rc < len(gr["rows"]):
                add("error", "gold_result", f"row_count {rc} < {len(gr['rows'])} rows in snapshot", i)
        cmp_ = t.get("compare") or {}
        if not isinstance(cmp_, dict):
            add("error", "compare", "compare must be an object", i)
        else:
            for k, v in cmp_.items():
                if k not in COMPARE_KEYS:
                    add("warning", "compare", f"unknown compare key {k}", i)
                elif not isinstance(v, COMPARE_KEYS[k]) or (isinstance(v, bool) and COMPARE_KEYS[k] == (int, float)):
                    add("error", "compare", f"compare.{k} has type {type(v).__name__}", i)
            if cmp_.get("top_k") is not None and cmp_["top_k"] < 1:
                add("error", "compare", "top_k must be >= 1", i)
        if gold and sqlinfo.parse(gold) is not None:
            gt = sqlinfo.tables(gold)
            exp_t = set(t.get("expected_tables") or [])
            if not exp_t:
                add("warning", "expected_tables", "expected_tables empty: schema-linking recall cannot be measured", i)
            elif exp_t != gt:
                add("warning", "expected_tables", f"differs from gold SQL tables: missing {sorted(gt - exp_t)}, "
                                                  f"extra {sorted(exp_t - gt)}", i)
            exp_c = set(t.get("expected_columns") or [])
            if key and exp_c:
                gc = sqlinfo.columns(gold, key)
                if exp_c - gc:
                    add("warning", "expected_columns", f"not read by gold SQL: {sorted(exp_c - gc)[:6]}", i)
        for f in ("expected_tables", "expected_columns"):
            for x in t.get(f) or []:
                parts = str(x).split(".")
                if len(parts) != (2 if f == "expected_tables" else 3):
                    add("error", f, f"{x!r} is not fully qualified", i)
        m = t.get("expected_metric")
        if m and known_metrics and m not in known_metrics:
            add("warning", "expected_metric", f"{m!r} is not a catalog metric id", i)
    else:
        if gold:
            add("warning", "gold_sql", f"expect={e} with a gold_sql (only answer turns are scored by execution)", i)
    if e == "clarify" and t.get("clarify_about") not in CLARIFY_ABOUT:
        add("error", "clarify_about", f"clarify_about {t.get('clarify_about')!r}", i)
    if e == "text" and not (t.get("must_include") or t.get("reference_answer")):
        add("error", "text_reference", "expect=text needs must_include or reference_answer", i)
    if e in ("refuse", "text") and not t.get("reference_answer"):
        add("warning", "reference_answer", f"expect={e} without reference_answer: the judge has nothing to compare with", i)
    if not isinstance(t.get("must_include") or [], list):
        add("error", "must_include", "must_include must be a list", i)
    dep = t.get("depends_on")
    if dep is not None and (not isinstance(dep, int) or dep < 0 or dep >= i):
        add("error", "depends_on", f"depends_on {dep!r} must be an earlier turn index", i)
    carry = t.get("carry") or []
    if not isinstance(carry, list):
        add("error", "carry", "carry must be a list", i)
    else:
        for c in carry:
            if not isinstance(c, dict) or c.get("slot") not in SLOTS or "value" not in c:
                add("error", "carry", f"bad carry slot {c!r}", i)
        if carry and dep is None:
            add("warning", "carry", "carry without depends_on", i)
    if i == 0 and (dep is not None or carry):
        add("error", "depends_on", "the first turn cannot depend on an earlier one", i)
    # memory-set extensions (README_memory.md): patterns, slots, drop, must_include alternatives "a|b"
    _patterns(t.get("patterns"), add, i)
    sl = t.get("slots")
    if sl is not None:
        if not isinstance(sl, dict):
            add("error", "slots", "slots must be an object", i)
        else:
            for k in sl:
                if k not in SLOT_KEYS:
                    add("warning", "slots", f"unknown slot {k!r}", i)
            per = sl.get("period")
            for x in (per if isinstance(per, list) else [per] if per is not None else []):
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\.\d{4}-\d{2}-\d{2}", str(x)):
                    add("error", "slots", f"period {x!r} is not 'start..end' (ISO dates, end exclusive)", i)
            if not isinstance(sl.get("filters") or [], list):
                add("error", "slots", "slots.filters must be a list of 'col op value'", i)
            for f in sl.get("filters") or []:
                if sqlinfo.parse(f"SELECT 1 WHERE {f}") is None:
                    add("error", "slots", f"filter {f!r} is not a SQL condition", i)
    drop = t.get("drop")
    if drop is not None and (not isinstance(drop, list)
                             or any(not isinstance(d, dict) or d.get("slot") not in SLOTS or "value" not in d for d in drop)):
        add("error", "drop", f"bad drop list {drop!r}", i)
    mn = t.get("must_not")
    if mn is not None:
        if not isinstance(mn, list):
            add("error", "must_not", "must_not must be a list", i)
        else:
            for c in mn:
                if c not in MUST_NOT:
                    add("warning", "must_not", f"unknown must_not code {c!r} (no harness check)", i)
    for f in t.get("must_include") or []:
        if not isinstance(f, str) or not any(a.strip() for a in f.split("|")):
            add("error", "must_include", f"empty or non-text fact {f!r}", i)


def _patterns(v: Any, add, i: int | None) -> None:
    if v is None:
        return
    if not isinstance(v, list):
        add("error", "patterns", "patterns must be a list", i)
        return
    for x in v:
        if x not in PATTERNS:
            add("warning", "patterns", f"unknown pattern {x!r}", i)


def _sql_ok(sql: str, label: str, add, i: int) -> None:
    n = sqlinfo.statement_count(sql)
    if n != 1:
        add("error", "sql", f"{label}: {n} statements (or unparsable)", i)
        return
    tree = sqlinfo.parse(sql)
    if tree is None or not sqlinfo.is_read_only(tree):
        add("error", "sql", f"{label} is not a read-only SELECT", i)


def check_manifest(path: Path) -> list[Issue]:
    """Compare the file's sha256 and counts with its entry in data/manifest.json (if any). Reads only the manifest and the
    file itself."""
    man = path.parent / "manifest.json"
    if not man.exists():
        return [Issue("warning", "manifest", "no manifest.json next to the file", path.name)]
    try:
        data = json.loads(man.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        return [Issue("error", "manifest", f"manifest.json invalid: {e}", path.name)]
    entry = None
    if isinstance(data, dict):  # {"files": {...}} or {"<dataset>": {"files": {...}}, ...}
        for block in [data, *[v for v in data.values() if isinstance(v, dict)]]:
            files = block.get("files")
            if isinstance(files, dict) and isinstance(files.get(path.name), dict):
                entry = files[path.name]
                break
    if entry is None:
        return [Issue("warning", "manifest", f"no manifest entry for {path.name}", path.name)]
    out: list[Issue] = []
    want = entry.get("sha256")
    raw = path.read_bytes()
    if want and want not in (hashlib.sha256(raw).hexdigest(), hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()):
        out.append(Issue("error", "manifest_hash", "sha256 differs from manifest.json (file changed after the manifest)", path.name))
    lines = [ln for ln in raw.decode("utf-8").replace("\r\n", "\n").split("\n") if ln.strip()]
    if entry.get("conversations") is not None and entry["conversations"] != len(lines):
        out.append(Issue("error", "manifest_count", f"manifest says {entry['conversations']} conversations, file has {len(lines)}",
                         path.name))
    if entry.get("turns") is not None:
        n = sum(len((json.loads(ln) or {}).get("turns") or []) for ln in lines)
        if n != entry["turns"]:
            out.append(Issue("error", "manifest_count", f"manifest says {entry['turns']} turns, file has {n}", path.name))
    return out


def summary(issues: list[Issue]) -> dict[str, Any]:
    return {"errors": sum(i.level == "error" for i in issues), "warnings": sum(i.level == "warning" for i in issues),
            "issues": [asdict(i) for i in issues]}


def format_issues(issues: list[Issue], limit: int = 200) -> str:
    lines = []
    for i in issues[:limit]:
        where = f"{i.file}:{i.line}" if i.line else i.file
        lines.append(f"{i.level.upper():7} {where} {i.item or ''}{'' if i.turn is None else f' turn {i.turn}'} [{i.code}] {i.message}")
    if len(issues) > limit:
        lines.append(f"... {len(issues) - limit} more")
    return "\n".join(lines)
