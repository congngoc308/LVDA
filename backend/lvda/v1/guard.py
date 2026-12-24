"""Output guard of the V1 engine (d11 defense in depth, output layer). Applied to every executed SQL and every answer,
on every path (compiled metric, ad-hoc, SQL check, operations on a previous result).

- Protected columns = the PII tags of the catalog (schema.yml) plus their lineage: the raw-layer columns a tagged column
  is built from, and any column built from such a raw column (an untagged staging copy is still personal data).
- A viewer never receives a result whose SQL projects a protected column at row level (aggregates such as
  COUNT(DISTINCT customer_unique_id) are fine). Structural: sqlglot + the verifier's lineage fingerprint.
- Text rules are allowed here only (owner decision 2): e-mail addresses and phone numbers in the answer text are masked.
"""

from __future__ import annotations

import re
import threading
from typing import Any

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
    return sorted(hit)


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


def apply(database_id: int, role: str, run: dict[str, Any]) -> dict[str, Any]:
    """Last step before a run leaves the engine: no row-level protected column for a viewer, no contact data in text."""
    notes = []
    if role != "engineer":
        cols = projected(database_id, run.get("final_sql"))
        if cols and run.get("result"):
            run["result"] = None
            for p in (run.get("interpretation") or {}).get("part_results") or []:
                p["result"] = None
            notes.append("Không hiện kết quả: câu SQL trả cột dữ liệu cá nhân " + ", ".join(c.rsplit(".", 1)[-1] for c in cols)
                         + " ở mức từng dòng, bị che với quyền người xem.")
            if run.get("status") == "answered":
                run["status"] = "held"
            run.setdefault("interpretation", {})["guard"] = {"pii_columns": cols}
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
    return run
