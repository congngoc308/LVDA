"""Câu hỏi và câu SQL gợi ý cho màn hỏi, dựng từ chính database: chỉ số đã chứng nhận, bảng sự kiện lớn, quan hệ khóa ngoại.

Câu SQL gợi ý là các lỗi hay gặp dựng trên bảng thật (join nhân dòng, join chưa khai báo, thiếu bộ lọc bắt buộc, lộ cột
nhạy cảm). Mỗi câu được chạy qua bộ kiểm định thật; chỉ giữ câu bộ kiểm bắt được, và nhãn là luật đã bắt.
Bộ Olist mẫu dùng danh sách soạn tay ở giao diện.
"""

from __future__ import annotations

import re
import threading
from typing import Any

from lvda import db
from lvda.catalog import Catalog, catalog_for
from lvda.metrics import list_metrics
from lvda.verifier import verify
from lvda.verifier.rules import TITLES

MEASURE_HINT = re.compile(r"(total|amount|revenue|price|value|cost|qty|quantity|sales|tien|gia|doanh)", re.I)
NUMERIC = ("int", "numeric", "double", "real", "decimal", "float")
_cache: dict[tuple, dict[str, Any]] = {}
_lock = threading.Lock()


def _short(table: str) -> str:
    return table.split(".", 1)[-1]


def _is_key(col: str, table: str, cat: Catalog) -> bool:
    return col == "id" or col.endswith("_id") or col in (cat.meta.get("grains", {}).get(table) or [])


def _measures(cat: Catalog, table: str) -> list[str]:
    cols = [c for c, t in cat.columns.get(table, {}).items()
            if any(n in t.lower() for n in NUMERIC) and not _is_key(c, table, cat) and not cat.is_time(f"{table}.{c}")]
    return sorted(cols, key=lambda c: (not MEASURE_HINT.search(c), c))


def _time_col(cat: Catalog, table: str) -> str | None:
    cols = [c for c in cat.columns.get(table, {}) if cat.is_time(f"{table}.{c}")]
    return next((c for c in cols if not c.startswith(("updated", "modified", "deleted"))), cols[0] if cols else None)


def _row_counts(schemas: list[str]) -> dict[str, float]:
    rows = db.fetch_all("""SELECT n.nspname || '.' || c.relname AS t, c.reltuples AS n FROM pg_class c
                           JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = ANY(%s) AND c.relkind IN ('r', 'p')""",
                        (schemas,))
    return {r["t"]: float(r["n"] or 0) for r in rows}


def _caught(sql: str, cat: Catalog, metric: dict | None, settings: dict | None) -> str | None:
    """Luật đầu tiên bộ kiểm bắt được (bỏ ghi chú), None nếu câu SQL qua."""
    v = verify(sql, cat, metric, settings)
    rule = next((f["rule"] for f in v["findings"] if f["severity"] in ("high", "medium")), None)
    return rule if v["verdict"] in ("red", "yellow") and rule else None


def starters(database_id: int) -> dict[str, Any]:
    from lvda.rag.index import catalog_ver, metric_ver

    cat = catalog_for(database_id)
    key = (database_id, catalog_ver(cat), metric_ver(database_id))
    with _lock:
        if key in _cache:
            return _cache[key]
    out = _build(database_id, cat)
    with _lock:
        _cache[key] = out
    return out


def _build(database_id: int, cat: Catalog) -> dict[str, Any]:
    from lvda.profile import data_range
    from lvda.settings import get_settings

    metrics = [m for m in list_metrics(database_id) if m["status"] == "certified"]
    tables = [t for t in cat.columns if t.split(".", 1)[0] in cat.allowed_schemas and t not in cat.deprecated]
    counts = _row_counts(sorted({t.split(".", 1)[0] for t in tables}))
    # bảng sự kiện: có cột đo và cột thời gian, ưu tiên tên fct/fact rồi tới số dòng
    facts = sorted([t for t in tables if _measures(cat, t) and _time_col(cat, t)],
                   key=lambda t: (not re.search(r"(^|_)(fct|fact)(_|$)", _short(t)), -counts.get(t, 0)))
    rng = data_range(database_id)
    year = f" năm {rng['end'].year}" if rng else ""

    questions: list[dict[str, str]] = []
    for m in metrics[:3]:
        questions.append({"q": f"{m['name_vi']} theo tháng{year}", "kind": "Chỉ số"})
    for t in facts[:2]:
        questions.append({"q": f"Tổng {_measures(cat, t)[0]} trong {_short(t)} theo tháng{year}", "kind": "Tổng hợp"})
    if facts:
        t = facts[0]
        fk = next((r["keys"][0].rsplit(".", 1)[-1] for r in cat.relationships if r["child"] == t), None)
        if fk:
            questions.append({"q": f"Top 5 {fk} theo tổng {_measures(cat, t)[0]} trong {_short(t)}", "kind": "Xếp hạng"})
        questions.append({"q": f"Có bao nhiêu dòng trong {_short(t)} theo tháng{year}", "kind": "Đếm"})
    if metrics:
        questions.append({"q": f"{metrics[0]['name_vi']} lấy từ đâu?", "kind": "Lineage"})

    settings = get_settings(database_id)
    sqls: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(label: str, sql: str, metric: dict | None = None) -> None:
        rule = _caught(sql, cat, metric, settings)
        if rule and rule not in seen:
            seen.add(rule)
            sqls.append({"label": label, "tag": rule, "title": TITLES.get(rule, rule), "sql": sql})

    # join nhân dòng: cộng cột đo của bảng cha sau khi nối sang bảng con
    fact_set = set(facts)

    def fanout_rank(r: dict) -> tuple:
        ms = _measures(cat, r["parent"])
        return (not (ms and MEASURE_HINT.search(ms[0])), r["parent"] not in fact_set, -counts.get(r["child"], 0))

    for r in sorted(cat.relationships, key=fanout_rank):
        parent, child = r["parent"], r["child"]
        ms = _measures(cat, parent)
        if ms and parent != child:
            (ck, pk) = (r["keys"][0].rsplit(".", 1)[-1], r["keys"][1].rsplit(".", 1)[-1])
            add(f"Tổng {ms[0]} khi nối thêm {_short(child)}",
                f"SELECT SUM(p.{ms[0]}) AS total\nFROM {parent} AS p\nJOIN {child} AS c ON c.{ck} = p.{pk}")
            break
    # join hai bảng con với nhau qua cùng khóa cha: đường join chưa khai báo
    by_parent: dict[str, list[dict]] = {}
    for r in cat.relationships:
        by_parent.setdefault(r["parent"], []).append(r)
    for parent, rs in by_parent.items():
        kids = [r for r in rs if r["child"] != parent]
        if len(kids) >= 2:
            a, b = kids[0], kids[1]
            ka, kb = a["keys"][0].rsplit(".", 1)[-1], b["keys"][0].rsplit(".", 1)[-1]
            add(f"Nối thẳng {_short(a['child'])} với {_short(b['child'])}",
                f"SELECT COUNT(*) AS n\nFROM {a['child']} AS a\nJOIN {b['child']} AS b ON b.{kb} = a.{ka}")
            break
    # nối đúng hai bảng nhưng sai cột khóa: đường join không có trong quan hệ đã khai báo
    for r in sorted(cat.relationships, key=lambda r: (r["child"] not in fact_set, -counts.get(r["child"], 0))):
        child, parent = r["child"], r["parent"]
        fk, pk = r["keys"][0].rsplit(".", 1)[-1], r["keys"][1].rsplit(".", 1)[-1]
        other = next((c for c in cat.columns.get(child, {}) if c.endswith("_id") and c != fk), None)
        ms = _measures(cat, child)
        if other and ms and parent != child:
            add(f"Nối {_short(child)} với {_short(parent)} qua {other}",
                f"SELECT SUM(c.{ms[0]}) AS total\nFROM {child} AS c\nJOIN {parent} AS p ON p.{pk} = c.{other}")
            break
    # thiếu bộ lọc bắt buộc của chỉ số
    for m in metrics:
        if m.get("required_filters"):
            base = re.split(r"\bWHERE\b", m["canonical_sql"], flags=re.I)[0].strip()
            add(f"{m['name_vi']} thiếu bộ lọc", base, m)
            break
    # lộ cột nhạy cảm ở mức dòng
    pii = sorted(cat.pii)
    if pii:
        t, _, c = pii[0].rpartition(".")
        add(f"Xem {c} trong {_short(t)}", f"SELECT {c}\nFROM {t}\nLIMIT 20")
    return {"questions": questions[:6], "sqls": sqls[:3]}
