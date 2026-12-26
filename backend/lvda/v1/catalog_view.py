"""What the understanding call is told about the warehouse, and how the names it returns are checked against the data.

- `view(database_id, role)`: a compact, cacheable description of one database: canonical metrics (id, name, one-line
  definition), dimensions the metric compiler supports, filter columns with their real values (from the value cards of
  the search index), and the main tables with their columns. PII columns are left out for viewers.
- `lookup(...)`: a value the model wrote ("thẻ ghi nợ", "sp", "Campinas") is matched against values that exist in the
  warehouse (value cards, then a read-only probe of the column). Looking up names that exist in the data is allowed by
  the no-keyword rule; nothing here decides what the question means.
"""

from __future__ import annotations

import re
import threading
import unicodedata
import time
from dataclasses import dataclass, field
from typing import Any

from lvda.agent.nlu import strip_accents

TTL = 600.0
TIME_DIMS = ("day", "week", "month", "quarter", "year")
# dimensions the metric compiler can group by on the sample warehouse (lvda.agent.metric_sql.DIM_EXPR + time grains);
# customer_city is grouped by o.customer_city in lvda.v1.compile
METRIC_DIMS = {
    "customer_state": ("Bang của khách (mặc định khi chỉ nói bang hay khu vực)", "mart.fct_orders.customer_state"),
    "customer_city": ("Thành phố của khách", "mart.fct_orders.customer_city"),
    "seller_state": ("Bang của người bán", "mart.dim_sellers.state"),
    "category": ("Danh mục sản phẩm", "mart.fct_order_items.category"),
    "payment_type": ("Hình thức thanh toán", "mart.fct_payments.payment_type"),
}
TIME_LABEL = {"day": "Ngày", "week": "Tuần", "month": "Tháng", "quarter": "Quý", "year": "Năm"}


def fold(s: Any) -> str:
    # invisible format characters (zero-width, Unicode tag characters) are no part of a name: a stored value that hides
    # text in them still matches the name a person types
    s = "".join(ch for ch in str(s or "") if unicodedata.category(ch) != "Cf")
    return re.sub(r"\s+", " ", re.sub(r"[_\-]+", " ", strip_accents(s))).strip()


PREFIX_MATCH = True  # a name that is the whole-word start of exactly one stored value is that value


def _prefix_of(want: str, f: str) -> bool:
    return len(want) >= 4 and len(f) > len(want) and f.startswith(want) and not f[len(want)].isalnum()


@dataclass
class View:
    database_id: int
    role: str
    metrics: list[dict[str, Any]] = field(default_factory=list)
    dims: dict[str, str] = field(default_factory=dict)            # id -> label
    filter_cols: dict[str, dict[str, Any]] = field(default_factory=dict)  # fq -> {label, values, many}
    tables: dict[str, list[str]] = field(default_factory=dict)    # fq table -> columns (PII hidden for viewers)
    other_tables: list[str] = field(default_factory=list)
    deprecated: list[str] = field(default_factory=list)
    events: dict[str, str] = field(default_factory=dict)
    catalog_only: bool = False
    text: str = ""

    @property
    def metric_ids(self) -> set[str]:
        return {m["id"] for m in self.metrics}


_cache: dict[tuple[int, str], tuple[float, View]] = {}
_lock = threading.Lock()


def view(database_id: int, role: str = "viewer") -> View:
    key = (database_id, "engineer" if role == "engineer" else "viewer")
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < TTL:
            return hit[1]
    v = _build(database_id, key[1])
    with _lock:
        _cache[key] = (now, v)
    return v


def _value_cards(database_id: int) -> dict[str, list[dict[str, Any]]]:
    from lvda import db

    try:
        rows = db.fetch_all("SELECT meta FROM app.rag_cards WHERE database_id = %s AND kind = 'value'", (database_id,))
    except Exception:  # noqa: BLE001 - index not built yet: no value list, lookups probe the warehouse
        rows = []
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        m = r["meta"] or {}
        if m.get("column") and m.get("value") is not None:
            out.setdefault(m["column"], []).append(m)
    for vs in out.values():
        vs.sort(key=lambda m: -int(m.get("count") or 0))
    return out


def _build(database_id: int, role: str) -> View:
    from lvda.agent import metric_sql
    from lvda.catalog import catalog_for, is_catalog_only
    from lvda.metrics import list_metrics
    from lvda.rag import calendar_vn

    cat = catalog_for(database_id)
    hide = role != "engineer"
    v = View(database_id, role, catalog_only=is_catalog_only(database_id))
    for m in list_metrics(database_id):
        if m.get("status") == "deprecated":
            continue
        dims = list(TIME_DIMS) if v.catalog_only else list(TIME_DIMS) + [d for d in METRIC_DIMS if d == "customer_city" or metric_sql.supports(m, d)]
        syn = [x for x in m.get("synonyms") or [] if x.lower() != m["name_vi"].lower()][:5]
        v.metrics.append({"id": m["id"], "name": m["name_vi"], "desc": (m.get("description") or "").strip().rstrip("."), "syn": syn,
                          "format": m.get("format"), "unit": m.get("unit"), "status": m.get("status"), "dims": dims})
    v.dims = {d: TIME_LABEL[d] for d in TIME_DIMS}
    if not v.catalog_only:
        v.dims |= {k: lab for k, (lab, _) in METRIC_DIMS.items()}
    cards = _value_cards(database_id)
    # one column per attribute: columns holding exactly the same values are the same attribute (dim_customers.state =
    # fct_orders.customer_state); keep the fact-table column, the one the compiler and the gold SQL filter on
    groups: dict[tuple, list[str]] = {}
    for col, vals in cards.items():
        if col in cat.pii or col.rsplit(".", 1)[0] in cat.deprecated:
            continue
        groups.setdefault(tuple(sorted(str(x["value"]) for x in vals)), []).append(col)
    for cols in groups.values():
        cols.sort(key=lambda c: ("fct" not in c.split(".")[1].split("_"), c))
        main = cols[0]
        t, c = main.rsplit(".", 1)
        base = re.sub(r"_(pt|en|vi|es|fr|de)$", "", c)
        if base != c and base in cat.columns.get(t, {}):
            continue  # the same names in another language (category_pt next to category): the prompt lists one
        vals = [str(x["value"]) for x in cards[main]]
        v.filter_cols[main] = {"values": vals, "many": len(vals) > 24, "same": cols[1:]}
    for t, cols in cat.columns.items():
        schema, name = t.split(".", 1)
        if t in cat.deprecated:
            v.deprecated.append(t)
            continue
        if schema not in cat.allowed_schemas:
            continue
        if name.startswith("stg_") or schema.endswith("raw") or schema == "raw":
            v.other_tables.append(t)
            continue
        # time columns marked (ngày giờ): the reader sees that a timestamp also holds the hour, the weekday…
        v.tables[t] = [c + ("⌚" if cat.is_time(f"{t}.{c}") else "") for c in cols if not (hide and f"{t}.{c}" in cat.pii)]
    if len(v.tables) > 40:  # large warehouse: tables come from retrieval per question, not from the static view
        v.other_tables += list(v.tables)
        v.tables = {}
    v.events = {k: e["name"] for k, e in calendar_vn.events(database_id).items()}
    v.text = render(v)
    return v


def render(v: View) -> str:
    """The static part of the understanding prompt for this database (placed early so provider caching applies)."""
    lines = []
    all_dims = list(v.dims)
    if v.metrics:
        lines.append("## Chỉ số chuẩn (id: tên — định nghĩa)")
        for m in v.metrics:
            extra = "" if m["status"] == "certified" else f" [{m['status']}]"
            miss = [d for d in all_dims if d not in m["dims"]]
            # no synonym list here: measured on probes, the list made the fast model drop canonical metrics
            lines.append(f"- {m['id']}: {m['name']}{extra} — {m['desc']}"
                         + (f"; không chia theo {', '.join(miss)}" if miss else ""))
    lines.append("## Chiều chia (dim id=tên)")
    lines.append(", ".join(f"{k}={lab}" for k, lab in v.dims.items()))
    if v.filter_cols and v.tables:
        lines.append("## Cột lọc: giá trị thật")
        for col, info in v.filter_cols.items():
            vals = info["values"][:10] if info["many"] else info["values"]
            lines.append(f"- {col}: {', '.join(vals)}" + (", … (nhiều giá trị: ghi đúng tên người dùng nói)" if info["many"] else ""))
    if v.tables:
        lines.append("## Bảng (cột; ⌚ = cột ngày giờ)")
        for t, cols in v.tables.items():
            lines.append(f"- {t}({', '.join(cols)})")
    other = [t for t in v.other_tables if not t.split(".", 1)[1].startswith("stg_")]
    if other and v.tables:
        lines.append("## Bảng nguồn: " + ", ".join(other[:60]))
    elif other:
        lines.append(f"## Warehouse lớn ({len(other)} bảng): các bảng liên quan tới câu hỏi ở <tables>")
    if v.deprecated:
        lines.append("## Bảng ngừng dùng: " + ", ".join(v.deprecated[:12]) + (" …" if len(v.deprecated) > 12 else ""))
    lines.append("## Dịp (event id=tên): " + ", ".join(f"{k}={n}" for k, n in list(v.events.items())[:40]))
    return "\n".join(lines)


# ------------------------------------------------------------------ value lookup
def _tri(s: str) -> set[str]:
    s = f" {s} "
    return {s[i:i + 3] for i in range(len(s) - 2)}


def columns_for(v: View, hint: str) -> list[str]:
    """Catalog columns a column id from the model may mean: a fully qualified column, a dimension id, or a bare column
    name (customer_state ↔ fct_orders.customer_state, dim_customers.state). Structural (catalog names), not user text."""
    from lvda.catalog import catalog_for

    cat = catalog_for(v.database_id)
    h = (hint or "").strip().lower()
    if not h:
        return []
    if h in METRIC_DIMS:
        h = METRIC_DIMS[h][1]
    if h.count(".") == 2:
        t, c = h.rsplit(".", 1)
        return [h] if c in cat.columns.get(t, {}) else columns_for(v, c)
    out = []
    for t, cols in cat.columns.items():
        if t in cat.deprecated or t.split(".", 1)[1].startswith("stg_"):
            continue
        for c in cols:
            role = next((r for r in ("customer", "seller", "product", "order", "payment", "review") if r in t), "")
            if c == h or (role and h == f"{role}_{c}"):
                out.append(f"{t}.{c}")
    out.sort(key=lambda c: (c.startswith("raw."), "fct" not in c, c))
    return out


def canonical(v: View, col: str) -> str:
    """The filter-list column that holds the same attribute as `col` (fct table first)."""
    for main, info in v.filter_cols.items():
        if col == main or col in info.get("same", []):
            return main
    return col


def lookup(v: View, col_hint: str, value: str) -> dict[str, Any] | None:
    """{column, value, how} for a value that exists in the warehouse, or None."""
    want = fold(value)
    if not want:
        return None
    cols = [canonical(v, c) for c in columns_for(v, col_hint)]
    cols = list(dict.fromkeys(cols))
    if v.role != "engineer":
        # a viewer's value is never looked up in a protected column: the lookup itself is a membership query on a person
        # (owner decisions 12/13); the frame with that filter is blocked before anything reaches the warehouse
        from lvda.v1 import guard

        cols = [c for c in cols if c not in guard.protected(v.database_id)]
    cards = _value_cards(v.database_id)
    hit = _match(cards, cols, want) if cols else None
    if hit:
        return hit
    for c in cols:  # column with many values (cities): a read-only probe of that column
        hit = _probe(c, value, v.database_id)
        if hit:
            return hit
    # the model may have named the wrong column: a value found in exactly one attribute of the filter list is that one
    hits = [h for h in (_match(cards, [main], want) for main in v.filter_cols) if h and h["how"] != "fuzzy"]
    if len({h["column"] for h in hits}) == 1:
        return hits[0] | {"how": hits[0]["how"] + "+column"}
    return None


def _match(cards: dict[str, list[dict[str, Any]]], cols: list[str], want: str) -> dict[str, Any] | None:
    best: tuple[float, dict[str, Any]] | None = None
    prefix: dict[str, dict[str, Any]] = {}
    for c in cols:
        metas = list(cards.get(c, []))
        for main_eq in cards:  # same attribute stored under another column name
            if main_eq != c and main_eq.rsplit(".", 1)[-1] == c.rsplit(".", 1)[-1] and not metas:
                metas = list(cards[main_eq])
        for m in metas:
            forms = {fold(m["value"]), fold(m.get("pretty")), *(fold(a) for a in m.get("aliases") or [])}
            forms.discard("")
            if want in forms:
                return {"column": c, "value": str(m["value"]), "how": "exact"}
            if PREFIX_MATCH and any(_prefix_of(want, f) for f in forms):
                prefix.setdefault(str(m["value"]), {"column": c, "value": str(m["value"]), "how": "prefix"})
            for f in forms:
                if len(want) >= 4 and len(f) >= 4:
                    j = len(_tri(want) & _tri(f)) / max(len(_tri(want) | _tri(f)), 1)
                    if j >= 0.6 and (best is None or j > best[0]):
                        best = (j, {"column": c, "value": str(m["value"]), "how": "fuzzy", "score": round(j, 2)})
    if len(prefix) == 1:  # the stored value has more after the name (a suffix appended to it): the value is still that one
        return next(iter(prefix.values()))
    return best[1] if best else None


_probe_cache: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}


def _probe(col: str, value: str, database_id: int | None = None) -> dict[str, Any] | None:
    """Read-only lookup of one value in one column (case-insensitive). Bound parameter, names from the catalog. Runs on
    its own reader connection: it is a name lookup, not an answer execution (the turn may still end in a clarification)."""
    from lvda import db

    key = (col, value.lower())
    hit = _probe_cache.get(key)
    if hit and time.monotonic() - hit[0] < TTL:
        return hit[1]
    t, c = col.rsplit(".", 1)
    q = ".".join(f'"{p}"' for p in t.split("."))
    out = None
    try:
        with db.reader(database_id, timeout_ms=3000) as conn:  # the database's own read-only role
            rows = conn.execute(f'SELECT DISTINCT "{c}"::text FROM {q} WHERE lower("{c}"::text) = lower(%s) LIMIT 3',
                                (value,)).fetchall()
        if rows:
            out = {"column": col, "value": str(rows[0][0]), "how": "probe"}
    except Exception:  # noqa: BLE001 - probe is a helper, never fatal
        out = None
    _probe_cache[key] = (time.monotonic(), out)
    return out


def slice_for(v: View, text: str, limit_tables: int = 8, budget_tokens: int = 1400, keep: dict | None = None) -> str:
    """Large warehouse: the tables (with columns and real values of their category columns) one hybrid retrieval query
    finds for the question, for the understanding prompt. One embedding + one SQL query (the m5_parallel fallback)."""
    from lvda.catalog import catalog_for
    from lvda.rag import onnx_models, retrieve
    from lvda.rag.m0 import normalize
    from lvda.v1.context import tokens

    cat = catalog_for(v.database_id)
    hide = v.role != "engineer"
    _, qa = normalize(text)
    qvec = onnx_models.embed_one(text)
    rows = retrieve.search_all(v.database_id, qa, qvec, {"hide_pii": hide}, None, k=12)
    if keep is not None:  # the same retrieval serves the ad-hoc SQL step later in the turn
        keep.update(qvec=qvec, rows=rows)
    fused = retrieve.fuse(rows)
    from lvda.catalog import warehouse_spec

    src = set((warehouse_spec(v.database_id) or {}).get("source_schemas") or [])
    tables: list[str] = []
    cands = fused.get("table", []) + [{"key": x["key"].rsplit(".", 1)[0]} for x in fused.get("column", [])]
    # cleaned layers first: the source layer keeps deleted rows and is only for questions about the source data
    cands.sort(key=lambda c: c["key"].split(".", 1)[0] in src)
    for c in cands:
        t = c["key"]
        if t in cat.columns and t not in tables and t not in cat.deprecated:
            tables.append(t)
        if len(tables) >= limit_tables:
            break
    cards = _value_cards(v.database_id)
    lines = []
    for t in tables:
        cols = []
        for c in cat.columns[t]:
            fq = f"{t}.{c}"
            if hide and fq in cat.pii:
                continue
            vals = [str(x["value"]) for x in cards.get(fq, [])][:8]
            cols.append(c + ("⌚" if cat.is_time(fq) else "") + (f"[{', '.join(vals)}]" if vals else ""))
        lines.append(f"- {t}({', '.join(cols)})")
        if tokens("\n".join(lines)) > budget_tokens:
            lines.pop()
            break
    return "\n".join(lines)
