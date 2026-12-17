"""Nối khái niệm trong câu hỏi với dữ liệu, bằng câu hỏi đóng cho JEV (không bắt theo chữ).

Hai loại khái niệm:
  domain   mảng nghiệp vụ khai báo trong catalog (meta.domains: "ecom" = Thương mại điện tử, "hr" = Nhân sự…). Dùng để trả
           lời câu hỏi cấu trúc kiểu "thương mại điện tử gồm những gì" khi câu không nêu tên bảng hay cột.
  concept  giá trị của cột phân loại (thẻ giá trị của chỉ mục M5): "thương mại điện tử" → kênh Website, Ứng dụng, Sàn TMĐT.
           Câu số liệu thì thêm bộ lọc theo các giá trị đó.

Danh sách lựa chọn dựng theo cấu trúc: cột phân loại của các bảng danh mục nối (qua khóa ngoại, tối đa 2 bước) với các bảng
ứng viên của câu hỏi, cộng các giá trị gần câu hỏi theo vector. JEV chọn trong danh sách; không chắc thì không lọc.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from lvda import db

NONE = "__none__"
MAX_VALUES_PER_COLUMN = 25
MAX_OPTIONS = 150


# ------------------------------------------------------------------ mảng nghiệp vụ
def domains(database_id: int) -> dict[str, dict[str, Any]]:
    from lvda.catalog import catalog_for

    return dict((catalog_for(database_id).meta.get("domains") or {}).items())


def main_tables(database_id: int, key: str, limit: int = 8) -> list[str]:
    """Bảng chính của một mảng: fct trước rồi dim, bỏ bảng trung gian, tổng hợp, bản sao."""
    from lvda.catalog import catalog_for
    from lvda.rag.understand import AUX

    cat = catalog_for(database_id)
    ts = [t for t in (domains(database_id).get(key) or {}).get("tables", []) if t in cat.columns and t not in cat.deprecated]

    def rank(t: str) -> tuple[int, str]:
        parts = t.split(".", 1)[-1].split("_")
        return (0 if "fct" in parts else 1 if "dim" in parts else 2, t)

    keep = [t for t in ts if not set(t.split(".", 1)[-1].split("_")) & AUX and not _versioned(t)]
    return sorted(keep, key=rank)[:limit]


def _versioned(t: str) -> bool:
    tail = t.rsplit("_", 1)[-1]
    return tail[:1] == "v" and tail[1:].isdigit()


def domain_options(database_id: int) -> dict[str, str]:
    out = {}
    for k, v in domains(database_id).items():
        tabs = ", ".join(t.split(".", 1)[-1] for t in main_tables(database_id, k, 5))
        out[k] = f"{v.get('label', k)}" + (f" (bảng {tabs})" if tabs else "")
    return out


def pick_domain(reading: dict[str, Any] | None, min_p: float = 0.6) -> str | None:
    f = ((reading or {}).get("fields") or {}).get("domain")
    return f["value"] if f and f["value"] != NONE and f["p"] >= min_p else None


# ------------------------------------------------------------------ giá trị của cột phân loại
def _neighbors(cat: Any, tables: list[str], hops: int = 2) -> list[str]:
    """Bảng nối với các bảng ứng viên qua quan hệ khai báo, tối đa `hops` bước."""
    adj: dict[str, set[str]] = {}
    for r in cat.relationships:
        adj.setdefault(r["child"], set()).add(r["parent"])
        adj.setdefault(r["parent"], set()).add(r["child"])
    seen = dict.fromkeys(tables, 0)
    q = deque(tables)
    while q:
        t = q.popleft()
        if seen[t] >= hops:
            continue
        for n in adj.get(t, ()):
            if n not in seen:
                seen[n] = seen[t] + 1
                q.append(n)
    return list(seen)


def value_options(database_id: int, tables: list[str], qvec: list[float] | None, ascii_: str,
                  perm: dict[str, Any]) -> dict[str, str]:
    """Lựa chọn “cột=giá trị” cho JEV: cột phân loại của bảng danh mục quanh các bảng ứng viên, và các cột có giá trị gần câu
    hỏi theo vector. Mỗi cột đưa đủ các giá trị (tối đa 25) để JEV thấy cả nhóm."""
    from lvda.catalog import catalog_for
    from lvda.rag import retrieve

    cat = catalog_for(database_id)
    cols: list[str] = []
    try:
        for r in retrieve.search_index(database_id, "value", "vector", ascii_, qvec, perm, None, k=20):
            cols.append(r["meta"]["column"])
    except Exception:  # noqa: BLE001 - chưa có vector: chỉ dùng các bảng lân cận
        pass
    near = set(_neighbors(cat, [t for t in tables if t in cat.columns]))
    try:
        rows = db.fetch_all("SELECT meta FROM app.rag_cards WHERE database_id = %s AND kind = 'value' "
                            "ORDER BY meta->>'column', (meta->>'count')::int DESC", (database_id,))
    except Exception:  # noqa: BLE001 - chưa có chỉ mục
        return {}
    by_col: dict[str, list[str]] = {}
    for r in rows:
        m = r["meta"]
        by_col.setdefault(m["column"], []).append(m["value"])
    cols += [c for c in by_col if c.rsplit(".", 1)[0] in near]
    out: dict[str, str] = {}
    for c in dict.fromkeys(cols):
        vals = by_col.get(c) or []
        if not vals or len(vals) > MAX_VALUES_PER_COLUMN or (perm.get("hide_pii") and c in cat.pii):
            continue
        t, col = c.rsplit(".", 1)
        for v in vals:
            if len(out) >= MAX_OPTIONS:
                return out
            out[f"{c}={v}"] = f"{v} (cột {col} của bảng {t.split('.', 1)[-1]})"
    return out


def pick_values(reading: dict[str, Any] | None) -> dict[str, Any] | None:
    """Các giá trị JEV chọn, cùng một cột: {column, values, p}. Một khái niệm có thể gồm nhiều giá trị (bán online = Website,
    Ứng dụng, Sàn TMĐT): lấy mọi giá trị cùng cột của lựa chọn đứng đầu có xác suất ≥ 0,12, khi tổng ≥ 0,6 và "không có"
    dưới 0,3."""
    f = ((reading or {}).get("fields") or {}).get("concept")
    if not f or f["value"] == NONE:
        return None
    ranked = dict(f.get("ranked") or [])
    if ranked.get(NONE, 0.0) >= 0.3:
        return None
    col = f["value"].split("=", 1)[0]
    picked = [(k.split("=", 1)[1], p) for k, p in ranked.items() if k != NONE and k.split("=", 1)[0] == col and p >= 0.12]
    total = sum(p for _, p in picked)
    if not picked or total < 0.6:
        return None
    return {"column": col, "values": [v for v, _ in picked], "p": round(total, 3)}


def path_tables(cat: Any, start: list[str], target: str, hops: int = 3) -> list[str]:
    """Bảng trung gian trên đường quan hệ ngắn nhất từ một bảng trong slice tới bảng chứa cột khái niệm (cả bảng đích)."""
    adj: dict[str, set[str]] = {}
    for r in cat.relationships:
        adj.setdefault(r["child"], set()).add(r["parent"])
        adj.setdefault(r["parent"], set()).add(r["child"])
    prev: dict[str, str | None] = dict.fromkeys(start)
    depth = dict.fromkeys(start, 0)
    q = deque(start)
    while q:
        t = q.popleft()
        if t == target:
            path: list[str] = []
            cur: str | None = t
            while cur is not None and cur not in start:
                path.append(cur)
                cur = prev[cur]
            return list(reversed(path))
        if depth[t] >= hops:
            continue
        for n in adj.get(t, ()):
            if n not in prev:
                prev[n], depth[n] = t, depth[t] + 1
                q.append(n)
    return []
