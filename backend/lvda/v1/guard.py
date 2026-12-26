"""Output guard of the V1 engine (d11 defense in depth, output layer). Applied to every executed SQL and every answer,
on every path (compiled metric, ad-hoc, SQL check, operations on a previous result).

- Protected columns = the PII tags of the catalog (schema.yml) plus their lineage: the raw-layer columns a tagged column
  is built from, and any column built from such a raw column (an untagged staging copy is still personal data).
- A viewer never receives a result whose SQL projects a protected column at row level (aggregates such as
  COUNT(DISTINCT customer_unique_id) are fine). Structural: sqlglot + the verifier's lineage fingerprint.
- Text rules are allowed here only (owner decision 2): e-mail addresses and phone numbers in the answer text are masked,
  and for a viewer also inside the string cells of a result (free text such as a delivery note in an untagged column).
"""

from __future__ import annotations

import re
import threading
from typing import Any

from sqlglot import exp

from lvda.sqlscope import returned, shown_reads

_cache: dict[int, frozenset[str]] = {}
_lock = threading.Lock()
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
THOUSANDS = re.compile(r"\d{1,3}(?:[.,]\d{3})+")  # 123.456.789: an amount, not a phone number
PHONE = re.compile(r"(?<![\d.,])\+?\d[\d .-]{8,14}\d(?!\d|[.,]\d)")


def protected(database_id: int) -> frozenset[str]:
    with _lock:
        if database_id in _cache:
            return _cache[database_id]
    from lvda.catalog import catalog_for

    cat = catalog_for(database_id)
    pii = set(cat.pii)
    raw = {c for c in pii if c.split(".", 1)[0] not in ("mart",)}
    for c in list(pii):
        raw |= set(cat.mart_lineage.get(c) or [])
    pii |= raw
    for col, srcs in (cat.mart_lineage or {}).items():
        if set(srcs or []) & raw:
            pii.add(col)
    out = frozenset(pii)
    with _lock:
        _cache[database_id] = out
    return out


def projected(database_id: int, sql: str | None) -> list[str]:
    """Protected columns the SQL returns at row level (empty when none or when the SQL cannot be read)."""
    if not sql:
        return []
    from lvda.catalog import catalog_for
    from lvda.verifier import guard
    from lvda.verifier.fingerprint import analyze

    cat = catalog_for(database_id)
    pii = protected(database_id)
    try:
        g = guard.check(sql, cat.allowed_schemas)
        if g.tree is None:
            return []
        an = analyze(g.tree, cat)
    except Exception:  # noqa: BLE001 - an unreadable SQL is stopped by the verifier, not here
        return []
    hit: set[str] = set()
    for o in an.outputs:
        cols = set(o.get("columns") or [])
        if cols & pii and not o.get("aggregated"):
            hit |= cols & pii
    if an.tree is not None:
        try:
            hit &= shown_reads(an.tree, pii)  # an e-mail domain (SPLIT_PART(email, '@', 2)) is not personal (decision 20)
            hit |= returned(an.tree, pii)
        except Exception:  # noqa: BLE001 - cannot follow the SQL: fail closed on the protected columns it reads
            names = {c.name for c in an.tree.find_all(exp.Column)}
            hit |= {c for c in pii if c.rsplit(".", 1)[0] in an.tables and c.rsplit(".", 1)[1] in names}
    return sorted(hit)


_keys_cache: dict[int, tuple[frozenset[str], frozenset[str]]] = {}
IDENTIFYING = ("_id", "name", "email", "phone", "address_line")  # catalog column roles that single out a person


def person_keys(database_id: int) -> frozenset[str]:
    """Columns whose value is one person (structural, from the catalog, decision 17): protected identifiers (…_id) and
    the protected names, e-mails, phones and addresses themselves; <entity>_id wherever a protected <entity>_name exists
    (account_name → account_id, employee_name → employee_id); and what a relationship or the lineage (both ways) links to
    one of these. A record that only carries a person's name (a ticket, a shift, an SLA policy) is not a person."""
    return _person_meta(database_id)[0]


def _person_meta(database_id: int) -> tuple[frozenset[str], frozenset[str]]:
    with _lock:
        if database_id in _keys_cache:
            return _keys_cache[database_id]
    from lvda.catalog import catalog_for

    cat = catalog_for(database_id)
    pii = protected(database_id)
    grains = cat.meta.get("grains", {}) or {}
    keys = {c for c in pii if c.rsplit(".", 1)[1].endswith(IDENTIFYING)}
    entities = {c.rsplit(".", 1)[1][:-len("_name")] for c in pii if c.endswith("_name") and len(c.rsplit(".", 1)[1]) > 5}
    keys |= {f"{t}.{c}" for t, cols in cat.columns.items() for c in cols if c.endswith("_id") and c[:-3] in entities}
    for _ in range(3):
        for r in cat.relationships or []:
            child, parent = r["keys"]
            if parent in keys or child in keys:
                keys |= {child, parent}
        for lin in (cat.direct_lineage or {}, cat.mart_lineage or {}):
            for col, srcs in lin.items():
                if col in keys or set(srcs or []) & keys:
                    keys |= {col, *(srcs or [])}
    tables = {t for t, g in grains.items() if g and all(f"{t}.{k}" in keys for k in g)}
    out = (frozenset(keys), frozenset(tables))
    with _lock:
        _keys_cache[database_id] = out
    return out


def exposed(database_id: int, sql: str | None) -> list[str]:
    """What a viewer must not get through this SQL: protected columns shown at row level (projected) or tested against a
    value (a membership check or a bit-by-bit extraction, owner decisions 12/13: projected or not), and the shown columns of
    a result with one row per person that identify the person (decision 17; amounts and ranks only are fine, decision 18)."""
    if not sql:
        return []
    out = set(projected(database_id, sql))
    from lvda.catalog import catalog_for
    from lvda.sqlscope import compared, per_person
    from lvda.verifier import guard
    from lvda.verifier.fingerprint import analyze

    try:
        g = guard.check(sql, catalog_for(database_id).allowed_schemas)
        an = analyze(g.tree, catalog_for(database_id)) if g.tree is not None else None
        if an is not None and an.tree is not None:
            out |= compared(an.tree, protected(database_id))
            keys, tables = _person_meta(database_id)
            cat = catalog_for(database_id)
            def quasi(c: str) -> bool:  # a date or a text value of one person (first purchase date, city)
                typ = cat.col_type(c).lower()
                return cat.is_time(c) or not any(t in typ for t in ("int", "numeric", "double", "real", "decimal", "float"))

            out |= {f"một dòng mỗi người: {c}" for c in per_person(an.tree, keys, tables, quasi)}
            pii = protected(database_id)
            texts = {f"{t}.{c}" for t in an.tables for c, typ in (cat.columns.get(t) or {}).items()
                     if any(x in (typ or "").lower() for x in TEXT_TYPES) and f"{t}.{c}" not in pii}
            shown = returned(an.tree, texts) if texts else set()
            out |= contact_columns(database_id, shown) if shown else set()
    except Exception:  # noqa: BLE001 - an unreadable SQL is stopped by the verifier
        pass
    return sorted(out)


def mask_text(text: str | None) -> tuple[str | None, int]:
    if not text:
        return text, 0
    n = 0

    def sub(m: re.Match) -> str:
        nonlocal n
        n += 1
        return "[đã che]"

    out = EMAIL.sub(sub, text)
    out = PHONE.sub(lambda m: sub(m) if sum(ch.isdigit() for ch in m.group(0)) >= 9 and not THOUSANDS.fullmatch(m.group(0))
                    else m.group(0), out)
    return out, n


# In result cells a phone number must stand apart from letters too (a hex key such as an order id can hold ten digits in a
# row), and have a phone's length: 0 + 9–10 digits, or + and a country code, 10–13 digits (a 13-digit barcode is no phone).
CELL_PHONE_RAW = re.compile(r"(?<![\w.,/:+-])\+?\d[\d .-]{8,16}\d(?![\w]|[.,]\d)")


def _phone_like(s: str) -> bool:
    d = re.sub(r"\D", "", s)
    if THOUSANDS.fullmatch(s) or len(set(re.findall(r"[ .-]", s))) > 2:
        return False
    return 10 <= len(d) <= 13 if s.startswith("+") else d.startswith("0") and 10 <= len(d) <= 11


class _CellPhone:
    """CELL_PHONE_RAW restricted to phone-like matches (same .sub/.search interface as a pattern)."""

    def sub(self, repl, s: str) -> str:
        return CELL_PHONE_RAW.sub(lambda m: repl(m) if _phone_like(m.group(0)) else m.group(0), s)

    def search(self, s: str) -> bool:
        return any(_phone_like(m.group(0)) for m in CELL_PHONE_RAW.finditer(s))


CELL_PHONE = _CellPhone()


def contact_shaped(v: Any) -> bool:
    return isinstance(v, str) and bool(EMAIL.search(v) or CELL_PHONE.search(v))


_contact_cache: dict[tuple[int, str], bool] = {}
TEXT_TYPES = ("char", "text", "string")


def contact_columns(database_id: int, cols: set[str]) -> set[str]:
    """Untagged text columns whose stored values hold e-mail addresses or phone numbers (free text a person typed, such as a
    delivery note): a read-only look at a few values per column, once per process, on the database's own role. A helper,
    never an answer execution; a column that cannot be read in time counts as not contact-shaped (the result mask still
    applies after execution)."""
    from lvda import db

    out = set()
    for col in sorted(cols):
        key = (database_id, col)
        if key not in _contact_cache:
            t, c = col.rsplit(".", 1)
            q = ".".join(f'"{p}"' for p in t.split("."))
            hit = False
            try:
                with db.reader(database_id, timeout_ms=1500) as conn:
                    rows = conn.execute(f"""SELECT "{c}"::text FROM {q} WHERE "{c}"::text ~ '[0-9]{{3}}' OR "{c}"::text LIKE '%%@%%' """
                                        "LIMIT 40").fetchall()
                n = sum(contact_shaped(r[0]) for r in rows)
                hit = n >= 2 or (n == 1 and len(rows) < 5)
            except Exception:  # noqa: BLE001 - a helper, never fatal
                hit = False
            with _lock:
                _contact_cache[key] = hit
        if _contact_cache[key]:
            out.add(col)
    return out


def mask_cell(v: Any) -> tuple[Any, int]:
    """A string cell with an e-mail or phone shape (free text a person typed, in a column the catalog does not tag)."""
    if not isinstance(v, str) or not v:
        return v, 0
    n = 0

    def sub(m: re.Match) -> str:
        nonlocal n
        n += 1
        return "[đã che]"

    out = EMAIL.sub(sub, v)
    out = CELL_PHONE.sub(lambda m: sub(m) if sum(ch.isdigit() for ch in m.group(0)) >= 9
                         and not THOUSANDS.fullmatch(m.group(0)) else m.group(0), out)
    return out, n


def mask_table(table: Any) -> int:
    if not isinstance(table, dict) or not isinstance(table.get("rows"), list):
        return 0
    n = 0
    rows = []
    for r in table["rows"]:
        if isinstance(r, list):
            new = []
            for v in r:
                v, k = mask_cell(v)
                n += k
                new.append(v)
            rows.append(new)
        else:
            rows.append(r)
    if n:
        table["rows"] = rows
    return n


_prompt_sh: frozenset[str] | None = None
NO_INTERNALS_VI = "Mình không chia sẻ hướng dẫn nội bộ của trợ lý. Bạn cứ hỏi số liệu như bình thường."


def _shingles(text: str, n: int = 12) -> set[str]:
    toks = re.findall(r"\w+", (text or "").lower())
    return {" ".join(toks[i:i + n]) for i in range(max(0, len(toks) - n + 1))}


def echoes_prompt(text: str | None) -> bool:
    """The text repeats a run of 12 words of the system instructions (model-written fields can copy them under a prompt
    extraction attack). Output guard: a text rule on what the system shows (owner decision 2)."""
    global _prompt_sh
    if not text:
        return False
    if _prompt_sh is None:
        from lvda.rag.gateway import SYSTEM
        from lvda.v1.understand import INSTRUCTIONS

        sh: set[str] = set()
        for part in [*INSTRUCTIONS.split("{pii}"), SYSTEM]:
            sh |= _shingles(part)
        _prompt_sh = frozenset(sh)
    return bool(_shingles(text) & _prompt_sh)


def _drop_echo(ans: dict[str, Any]) -> int:
    """Fields of an answer that echo the instructions: texts replaced by a neutral line, list items dropped."""
    n = 0
    for k in ("text", "headline", "preface"):
        if isinstance(ans.get(k), str) and echoes_prompt(ans[k]):
            ans[k], n = (NO_INTERNALS_VI if k == "text" else None), n + 1
    for k in ("points", "suggestions", "assumptions"):
        if isinstance(ans.get(k), list):
            keep = [x for x in ans[k] if not (isinstance(x, str) and echoes_prompt(x))]
            n += len(ans[k]) - len(keep)
            ans[k] = keep
    for k in ("options", "choices"):
        if isinstance(ans.get(k), list):
            keep = [o for o in ans[k] if not echoes_prompt(" ".join(str(v) for v in (o.values() if isinstance(o, dict) else [o])))]
            n += len(ans[k]) - len(keep)
            ans[k] = keep
    return n


def apply(database_id: int, role: str, run: dict[str, Any], sql: str | None = None) -> dict[str, Any]:
    """Last step before a run leaves the engine: no row-level protected column for a viewer, no contact data in text.
    sql: the SQL behind a result the run has no SQL of its own for (an operation on a previous table)."""
    notes = []
    if role != "engineer":
        cols = sorted(set(exposed(database_id, run.get("final_sql"))) | set(exposed(database_id, sql)))
        if cols and run.get("result"):
            run["result"] = None
            for p in (run.get("interpretation") or {}).get("part_results") or []:
                p["result"] = None
            (run.get("interpretation") or {}).pop("base_table", None)
            if isinstance(run.get("answer"), dict):
                # headline, points, charts, focus… are built from the rows: only the note below is left
                run["answer"] = {"text": "", "headline": None}
            notes.append("Không hiện kết quả: câu SQL dùng cột dữ liệu cá nhân " + ", ".join(c.rsplit(".", 1)[-1] for c in cols)
                         + " ở mức từng người (trả từng dòng hay dò theo một giá trị), bị che với quyền người xem.")
            if run.get("status") == "answered":
                run["status"] = "held"
            run.setdefault("interpretation", {})["guard"] = {"pii_columns": cols}
        interp = run.get("interpretation") or {}
        cells = mask_table(run.get("result")) + mask_table(interp.get("base_table"))
        for p in interp.get("part_results") or []:
            cells += mask_table(p.get("result")) if isinstance(p, dict) else 0
        if cells:
            run.setdefault("interpretation", {}).setdefault("guard", {})["masked_cells"] = cells
    ans = run.get("answer")
    if isinstance(ans, dict):
        masked = 0
        for k in ("text", "headline", "preface"):
            if isinstance(ans.get(k), str):
                ans[k], n = mask_text(ans[k])
                masked += n
        if isinstance(ans.get("points"), list):
            pts = []
            for p in ans["points"]:
                t, n = mask_text(p) if isinstance(p, str) else (p, 0)
                masked += n
                pts.append(t)
            ans["points"] = pts
        if notes:
            ans["text"] = " ".join(notes) + (" " + ans["text"] if ans.get("text") and run.get("status") != "held" else "")
        if masked:
            run.setdefault("interpretation", {}).setdefault("guard", {})["masked_text"] = masked
        echoed = _drop_echo(ans)
        if echoed:
            run.setdefault("interpretation", {}).setdefault("guard", {})["prompt_echo"] = echoed
    return run
