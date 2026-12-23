"""Subgraph truy xuất: M5 Truy xuất lai, M6 Liên kết schema & cắt gọn, M9 Lấy truy vấn mẫu.

M5.0 cắt theo quyền ngay trong SQL truy xuất (viewer không thấy cột PII; bảng ngừng dùng bị loại).
M5.0b chọn tối đa 2 miền khi warehouse có nhiều miền (reranker); độ tin cậy thấp thì quét toàn bộ.
M5.1–5.3 mỗi index × 2 đường (FTS/trigram trên bản không dấu, vector HNSW) → gộp RRF + điểm tin cậy tĩnh.
M5.4 mở rộng 1 bước trên đồ thị join, rerank ONNX khi có > 15 ứng viên bảng.
M6 gộp hai chiều bảng–cột, chọn bảng chính / dự phòng, cắt còn 8–12 cột mỗi bảng theo ngân sách token.
M9a ví dụ theo vector (chỉ câu Xanh đã duyệt + định nghĩa chỉ số gần nhất); M9b xếp theo khung AST + MMR.
"""

from __future__ import annotations

import re
import time
from typing import Any

import sqlglot
from sqlglot import exp

from lvda import ablate, config, db
from lvda.agent.nlu import strip_accents
from lvda.rag import decision, onnx_models
from lvda.rag.m0 import STOPWORDS

KINDS = ("table", "column", "metric", "join", "value")
RRF_K = 60


def _tsquery(ascii_: str) -> str:
    words = [w for w in re.findall(r"[a-z0-9]+", ascii_) if len(w) >= 2 and w not in STOPWORDS]
    return " | ".join(dict.fromkeys(words)) or "khong_co"


def search_index(database_id: int, kind: str, mode: str, question_ascii: str, qvec: list[float] | None,
                 perm: dict[str, Any], domains: list[str] | None, k: int = 12) -> list[dict[str, Any]]:
    """Một nhánh truy xuất (một index × một đường). Cắt quyền ngay trong WHERE."""
    where = ["database_id = %(db)s", "kind = %(kind)s", "trust > -0.5"]
    params: dict[str, Any] = {"db": database_id, "kind": kind, "k": k}
    if perm.get("hide_pii"):
        where.append("NOT coalesce((meta->>'pii')::boolean, false)")
    if domains and kind in ("table", "column"):
        where.append("domain = ANY(%(domains)s)")
        params["domains"] = domains
    if mode == "vector":
        if qvec is None:
            return []
        params["v"] = onnx_models.vec_literal(qvec)
        sql = (f"SELECT kind, key, title, body, meta, trust, 1 - (embedding <=> %(v)s::vector) AS score FROM app.rag_cards "
               f"WHERE {' AND '.join(where)} AND embedding IS NOT NULL ORDER BY embedding <=> %(v)s::vector LIMIT %(k)s")
    else:
        params["q"], params["raw"] = _tsquery(question_ascii), question_ascii
        sql = (f"SELECT kind, key, title, body, meta, trust, ts_rank_cd(tsv, to_tsquery('simple', %(q)s)) "
               f"+ 0.5 * word_similarity(%(raw)s, ascii) AS score FROM app.rag_cards WHERE {' AND '.join(where)} "
               f"AND (tsv @@ to_tsquery('simple', %(q)s) OR word_similarity(%(raw)s, ascii) > 0.3) ORDER BY score DESC LIMIT %(k)s")
    rows = db.fetch_all(sql, params)
    return [{**r, "score": float(r["score"]), "rank": i + 1, "mode": mode} for i, r in enumerate(rows)]


def search_all(database_id: int, question_ascii: str, qvec: list[float] | None, perm: dict[str, Any],
               domains: list[str] | None, k: int = 12) -> list[dict[str, Any]]:
    """Ablation `m5_parallel`: MỘT truy vấn lai (từ khóa + vector) trên mọi chỉ mục thay cho 10 nhánh song song. Cùng điều
    kiện cắt quyền và lọc miền như search_index; hạng tính riêng trong từng loại thẻ (như mỗi nhánh tự xếp hạng) để RRF
    giữ cùng thang điểm."""
    where = ["database_id = %(db)s", "kind = ANY(%(kinds)s)", "trust > -0.5"]
    params: dict[str, Any] = {"db": database_id, "kinds": list(KINDS), "k": k, "q": _tsquery(question_ascii), "raw": question_ascii}
    if perm.get("hide_pii"):
        where.append("NOT coalesce((meta->>'pii')::boolean, false)")
    if domains:
        where.append("(kind NOT IN ('table', 'column') OR domain = ANY(%(domains)s))")
        params["domains"] = domains
    w = " AND ".join(where)
    parts = [f"""SELECT kind, key, title, body, meta, trust, score, 'keyword' AS mode,
                        row_number() OVER (PARTITION BY kind ORDER BY score DESC) AS rank
                 FROM (SELECT kind, key, title, body, meta, trust, ts_rank_cd(tsv, to_tsquery('simple', %(q)s))
                              + 0.5 * word_similarity(%(raw)s, ascii) AS score FROM app.rag_cards
                       WHERE {w} AND (tsv @@ to_tsquery('simple', %(q)s) OR word_similarity(%(raw)s, ascii) > 0.3)) kw"""]
    if qvec is not None:
        params["v"] = onnx_models.vec_literal(qvec)
        parts.append(f"""SELECT kind, key, title, body, meta, trust, score, 'vector' AS mode,
                                row_number() OVER (PARTITION BY kind ORDER BY score DESC) AS rank
                         FROM (SELECT kind, key, title, body, meta, trust, 1 - (embedding <=> %(v)s::vector) AS score
                               FROM app.rag_cards WHERE {w} AND embedding IS NOT NULL) vec""")
    sql = "SELECT * FROM (" + " UNION ALL ".join(f"({p})" for p in parts) + ") x WHERE rank <= %(k)s ORDER BY mode, kind, rank"
    rows = db.fetch_all(sql, params)
    return [{**r, "score": float(r["score"]), "rank": int(r["rank"])} for r in rows]


def choose_domains(database_id: int, question: str) -> tuple[list[str] | None, dict[str, Any]]:
    rows = db.fetch_all("SELECT domain, count(*) n FROM app.rag_cards WHERE database_id = %s AND kind = 'table' GROUP BY 1", (database_id,))
    if len(rows) <= 3:
        return None, {"domains": [r["domain"] for r in rows], "filtered": False}
    ranked, adapter = decision.rank(question, {r["domain"]: f"Miền nghiệp vụ {r['domain']}" for r in rows})
    top = [d for d, s in ranked[:2] if s >= 0.05]
    return (top or None), {"domains": top, "filtered": bool(top), "adapter": adapter, "ranked": ranked[:4]}


def fuse(results: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """RRF trên mọi nhánh, cộng điểm tin cậy tĩnh, tách theo loại."""
    acc: dict[tuple[str, str], dict[str, Any]] = {}
    for r in results:
        key = (r["kind"], r["key"])
        cur = acc.setdefault(key, {**r, "rrf": 0.0, "modes": []})
        cur["rrf"] += 1 / (RRF_K + r["rank"])
        cur["modes"].append(r["mode"])
    by_kind: dict[str, list[dict[str, Any]]] = {k: [] for k in KINDS}
    for c in acc.values():
        c["fused"] = round(c["rrf"] + 0.02 * float(c["trust"]) - (0.012 if ".stg_" in c["key"] else 0), 5)
        by_kind.setdefault(c["kind"], []).append(c)
    for k in by_kind:
        by_kind[k].sort(key=lambda c: -c["fused"])
    return by_kind


RERANK_TOP = 6
_rr_pool = None
_rr_cache: dict[str, float] = {}
_rr_stat: dict[str, Any] = {"ms": None, "fut": None}  # thời gian chấm trung bình trượt (ms) và lượt chấm nền đang chạy


def _rerank(question: str, head: list[dict[str, Any]]) -> list[float] | None:
    """Điểm cross-encoder cho các bảng đầu, trong ngân sách thời gian (config.RERANK_BUDGET_S). Chạy trên MỘT luồng riêng:
    hết giờ thì trả None để dùng điểm truy xuất, lượt chấm dở vẫn chạy xong ở nền và lưu cache, không chồng nhiều lượt
    chấm lên CPU cùng lúc. Không có model thì None."""
    import concurrent.futures as cf
    import hashlib

    global _rr_pool
    if not head or "rerank" in onnx_models._failed or not onnx_models._available("bge-reranker-v2-m3-ONNX"):
        return None
    bodies = [t["body"][:240] for t in head]
    keys = [hashlib.sha1(f"{question}{b}".encode()).hexdigest() for b in bodies]
    if all(k in _rr_cache for k in keys):
        return [_rr_cache[k] for k in keys]

    def work() -> list[float]:
        rr = onnx_models.reranker()  # nạp lần đầu (6–11 s) cũng nằm trong luồng nền, không chặn câu hỏi
        if rr is None:
            return []
        t0 = time.perf_counter()
        out = rr.score(question, bodies)
        ms = (time.perf_counter() - t0) * 1000
        _rr_stat["ms"] = ms if _rr_stat["ms"] is None else 0.7 * _rr_stat["ms"] + 0.3 * ms
        if len(_rr_cache) > 4096:
            _rr_cache.clear()
        _rr_cache.update(zip(keys, out, strict=True))
        return out

    if _rr_pool is None:
        _rr_pool = cf.ThreadPoolExecutor(1, thread_name_prefix="rerank")
    budget_ms = config.RERANK_BUDGET_S * 1000
    if _rr_stat["ms"] is not None and _rr_stat["ms"] > budget_ms:
        # máy này chấm chậm hơn ngân sách (trace 17/12: cả ba lần đều chờ đủ 1,5 s rồi bỏ kết quả): không chờ nữa. Vẫn chấm ở
        # nền khi luồng rảnh, để cache có điểm cho câu hỏi lặp lại và số đo thời gian được cập nhật (máy rảnh hơn thì bật lại)
        if _rr_stat["fut"] is None or _rr_stat["fut"].done():
            _rr_stat["fut"] = _rr_pool.submit(work)
        return None
    fut = _rr_pool.submit(work)
    _rr_stat["fut"] = fut
    try:
        return fut.result(timeout=config.RERANK_BUDGET_S) or None
    except cf.TimeoutError:
        return None



def expand_and_rerank(cands: dict[str, list[dict[str, Any]]], question: str, cat) -> dict[str, Any]:
    tables: dict[str, dict[str, Any]] = {c["key"]: {"table": c["key"], "score": c["fused"], "body": c["body"], "via": "search"}
                                         for c in cands.get("table", [])}
    for c in cands.get("column", []):  # cột kéo bảng của nó lên (gộp hai chiều)
        t = c["meta"]["table"]
        cur = tables.setdefault(t, {"table": t, "score": 0.0, "body": f"Bảng {t}", "via": "column"})
        cur["score"] += c["fused"] * 0.8
    for c in cands.get("join", []) + []:
        for t in (c["meta"]["child"], c["meta"]["parent"]):
            tables.setdefault(t, {"table": t, "score": 0.0, "body": f"Bảng {t}", "via": "join"})["score"] += c["fused"] * 0.3
    # mở rộng 1 bước đồ thị từ 3 bảng đầu
    top = sorted(tables.values(), key=lambda x: -x["score"])[:3] if not ablate.on("expand_1hop") else []
    for t in top:
        for r in cat.relationships:
            for a, b in ((r["child"], r["parent"]), (r["parent"], r["child"])):
                if a == t["table"] and b not in tables and b not in cat.deprecated:
                    tables[b] = {"table": b, "score": t["score"] * 0.25, "body": f"Bảng {b}", "via": "1-hop"}
    ranked = sorted(tables.values(), key=lambda x: -x["score"])[:15]
    reranked = False
    # rerank chỉ khi các bảng đầu sát điểm nhau (Day04: mỗi cơ chế phải có ích mới giữ). Trace 15/12: cross-encoder trên CPU
    # tốn 2,3–3 s mỗi câu và một phần tư số lần chạm hạn rồi bị bỏ; bảng đầu đã vượt rõ thì thứ tự không đổi được bao nhiêu
    gap = (ranked[0]["score"] - ranked[1]["score"]) / max(ranked[0]["score"], 1e-9) if len(ranked) > 1 else 1.0
    close = gap < config.RERANK_MARGIN
    scores = _rerank(question, ranked[:RERANK_TOP]) if len(ranked) > 3 and close and not ablate.on("rerank") else None
    if scores is not None:
        # cross-encoder ~568M tham số trên CPU: 8 cặp mất 7–13 s trên máy dev. Chỉ chấm vài bảng đầu (vùng quyết định bảng
        # nào vào schema), mô tả cắt ngắn; các bảng sau giữ điểm truy xuất
        head = ranked[:len(scores)]
        top_score = max(ranked[0]["score"], 1e-9)
        for t in ranked[len(head):]:
            t["rerank"] = None
            t["final"] = round(0.35 * t["score"] / top_score, 4)  # không được chấm lại: chỉ còn phần điểm truy xuất
        for t, s in zip(head, scores, strict=True):
            t["rerank"] = round(s, 4)
            t["final"] = round(0.65 * s + 0.35 * t["score"] / top_score, 4)
        ranked.sort(key=lambda x: -x["final"])
        reranked = True
    else:
        for t in ranked:
            t["final"] = round(t["score"] / max(ranked[0]["score"], 1e-9), 4) if ranked else 0
    return {"tables": ranked, "reranked": reranked, "rerank_gap": round(gap, 3)}


# ------------------------------------------------------------------ M6
DIM_TABLE = re.compile(r"(^|[._])(dim|ref|lookup|master)(_|$)|_dim_", re.I)


FACT_TABLE = re.compile(r"(^|[._])(fct|fact|agg)_|_(fct|fact|agg)$", re.I)
VERSIONED = re.compile(r"_v\d+$")


def versioned_base(cat, table: str) -> str | None:
    """Bảng gốc của một bản có hậu tố phiên bản (X_v1 → X) nếu bảng gốc tồn tại."""
    m = VERSIONED.search(table)
    base = table[:m.start()] if m else None
    return base if base and base in cat.columns and base not in cat.deprecated else None


AGG_NAME = re.compile(r"_agg_(.+?)(_(?:daily|weekly|monthly|quarterly|yearly|day|week|month|quarter|year))?$")


def source_facts(cat, kept: list[str], limit: int = 2) -> list[str]:
    """Bảng chi tiết gốc của các bảng tổng hợp đã chọn, theo quy ước tên: sales_agg_order_monthly → sales_fct_order."""
    out: list[str] = []
    for t in kept:
        m = AGG_NAME.search(t)
        if not m:
            continue
        fact = t[:m.start()] + "_fct_" + m.group(1)
        if fact in cat.columns and fact not in kept and fact not in out and fact not in cat.deprecated:
            out.append(fact)
    return out[:limit]


def referenced_dims(cat, kept: list[str], candidates: list[str], limit: int = 2) -> list[str]:
    """Bảng danh mục trong `candidates` được một bảng đã chọn trỏ khóa ngoại tới."""
    out: list[str] = []
    for r in cat.relationships:
        if r["child"] in kept and r["parent"] in candidates and r["parent"] not in out and DIM_TABLE.search(r["parent"]):
            out.append(r["parent"])
    return out[:limit]


def parent_dims(cat, kept: list[str], limit: int = 4) -> list[str]:
    """Danh mục cấp trên của các bảng danh mục đã chọn (khóa ngoại dim → dim) mà chưa có trong danh sách, có cột tên (text)."""
    out: list[str] = []
    for r in cat.relationships:
        child, parent = r["child"], r["parent"]
        if child in kept and parent not in kept and parent not in out and parent not in cat.deprecated                 and DIM_TABLE.search(child) and DIM_TABLE.search(parent)                 and any("text" in str(typ) or "char" in str(typ) for typ in (cat.columns.get(parent) or {}).values()):
            out.append(parent)
    return out[:limit]


def link_schema(retrieved: dict[str, Any], cands: dict[str, list[dict[str, Any]]], cat, perm: dict[str, Any],
                value_tables: set[str], metric_tables: set[str], budget_tokens: int = 2500) -> dict[str, Any]:
    tables = retrieved["tables"]
    if not tables:
        return {"tables": [], "backup_tables": [], "enough": False}
    best = tables[0]["final"]
    keep, backup = [], []
    for t in tables:
        bonus = t["table"] in value_tables or t["table"] in metric_tables
        rel = t["final"] / max(best, 1e-9)
        if (rel >= 0.55 or bonus) and len(keep) < 5:
            keep.append(t["table"])
        elif rel >= 0.25 and len(backup) < 4:
            backup.append(t["table"])
    if not any(FACT_TABLE.search(t) for t in keep):
        # câu số liệu cần ít nhất một bảng sự kiện/tổng hợp; điểm sát ngưỡng (0,52 so với 0,55) thì lúc có lúc không, câu
        # trả lời lúc ra số lúc từ chối. Lấy bảng sự kiện điểm cao nhất trong các ứng viên
        fact = next((t["table"] for t in tables if FACT_TABLE.search(t["table"]) and t["table"] not in cat.deprecated), None)
        if fact:
            keep.append(fact)
            if fact in backup:
                backup.remove(fact)
    for i, t in enumerate(list(keep)):
        base = versioned_base(cat, t)
        if base:
            # “sales_fct_order_v1” bên cạnh “sales_fct_order”: bản _vN là bản sao cũ (ở warehouse mẫu chỉ 500/10.000 dòng); dùng
            # bảng gốc, giữ bản cũ ở dự phòng
            keep[i] = base if base not in keep else None
            if t not in backup:
                backup.append(t)
    keep[:] = [t for t in keep if t]
    for fact in source_facts(cat, keep):
        # bảng tổng hợp theo tháng/ngày thường cộng sẵn mọi trạng thái (cả đơn hủy, trả hàng): nạp bảng chi tiết gốc để SQL
        # lọc được trạng thái khi tính tiền
        keep.append(fact)
        if fact in backup:
            backup.remove(fact)
    for dim in referenced_dims(cat, keep, backup):
        # bảng danh mục đã được truy xuất (nằm ở dự phòng) mà bảng sự kiện đã chọn có khóa trỏ tới: đưa lên để SQL lấy được
        # tên (kênh bán, cửa hàng…) thay vì chia theo mã
        keep.append(dim)
        backup.remove(dim)
    for parent in parent_dims(cat, keep):
        # bảng danh mục chi tiết trỏ lên một danh mục cấp trên (kênh bán chi tiết → kênh bán): nạp cấp trên để câu “theo từng
        # kênh” chia được theo tên kênh đọc được, không theo 20 mã chi tiết
        keep.append(parent)
        if parent in backup:
            backup.remove(parent)
    col_score: dict[str, float] = {c["key"]: c["fused"] for c in cands.get("column", [])}
    out_tables = []
    used = 0
    for t in keep:
        cols = cat.columns.get(t, {})
        grain = set(cat.meta.get("grains", {}).get(t, []))
        scored = []
        for c, typ in cols.items():
            full = f"{t}.{c}"
            if perm.get("hide_pii") and full in cat.pii:
                continue
            s = col_score.get(full, 0.0) + (0.02 if c in grain or full in cat.fk_map() or c.endswith("_id") else 0) \
                + (0.015 if cat.is_time(full) else 0) \
                + (0.018 if re.search(r"(^|_)(status|trang_thai)$", c, re.I) else 0)  # cột trạng thái luôn đi kèm: thiếu nó
            # LLM tự chế định nghĩa (“boom hàng” = chưa có ngày giao) và nói sai là dữ liệu không có trạng thái đơn
            scored.append((s, c, typ))
        scored.sort(key=lambda x: -x[0])
        chosen = scored[:12] if len(scored) > 12 else scored
        cols_out = [{"name": c, "type": typ, "pii": f"{t}.{c}" in cat.pii} for _, c, typ in chosen]
        cost = 12 + sum(len(c["name"]) // 3 + 3 for c in cols_out)
        if used + cost > budget_tokens and out_tables:
            backup.insert(0, t)
            continue
        used += cost
        out_tables.append({"table": t, "grain": sorted(grain), "columns": cols_out, "dropped_columns": max(len(cols) - len(cols_out), 0)})
    return {"tables": out_tables, "backup_tables": backup, "enough": bool(out_tables), "slice_tokens": used}


def target_tables(cat, present: set[str], pattern: str) -> list[str]:
    """Bảng của đối tượng câu hỏi hỏi (tên khớp `pattern`, ví dụ product|categor) và bảng cầu nối tới bảng đang giữ.
    Ưu tiên bảng nối trực tiếp được với bảng đang giữ, rồi bảng không phải raw/stg."""
    rx = re.compile(pattern)
    ok = [t for t in cat.columns if rx.search(t.split(".", 1)[-1].lower()) and t not in present and t not in cat.deprecated
          and t.split(".")[0] in cat.allowed_schemas]
    nbr: dict[str, set[str]] = {}
    for r in cat.relationships:
        nbr.setdefault(r["child"], set()).add(r["parent"])
        nbr.setdefault(r["parent"], set()).add(r["child"])

    def toks(t: str) -> set[str]:
        return set(t.split(".", 1)[-1].lower().split("_"))

    def aux(t: str) -> int:
        short = t.split(".", 1)[-1]
        return int(short.startswith(("stg_", "raw_")) or t.startswith("raw.") or "agg" in toks(t))

    # bảng chính của đối tượng: bảng dim (danh mục) trước bảng fact tình cờ nối được với bảng đang giữ
    have = [t for t in present if rx.search(t.split(".", 1)[-1].lower())]
    picked = [] if have else sorted(ok, key=lambda t: (aux(t), "dim" not in toks(t), len(t.split(".", 1)[-1]), t))[:1]
    others = present - set(have)
    near = set().union(*(toks(p) for p in others)) if others else set()
    # bảng cầu: nối được cả bảng đối tượng lẫn bảng đang giữ; ưu tiên tên gần bảng đang giữ (sales_fct_order → sales_fct_order_line)
    cands = {b for t in have + picked if not nbr.get(t, set()) & others for b in nbr.get(t, set())
             if nbr.get(b, set()) & others and b not in present and b not in cat.deprecated}
    bridges = sorted(cands, key=lambda b: (aux(b), -len(toks(b) & near), b))[:1]
    return picked + bridges


def add_tables(slice_: dict[str, Any], cat, perm: dict[str, Any], names: list[str]) -> list[str]:
    """Nạp bảng vào schema_slice (cùng định dạng M6), bỏ qua bảng đã có / không có trong catalog."""
    present = {t["table"] for t in slice_["tables"]}
    added = []
    # bản sao cũ (X_v1, JEV có khi chọn làm bảng nguồn) → bảng gốc X
    for t in dict.fromkeys((versioned_base(cat, n) or n) if cat is not None else n for n in names):
        if t in present or t not in cat.columns or t in cat.deprecated:
            continue
        cols = [{"name": c, "type": typ, "pii": f"{t}.{c}" in cat.pii} for c, typ in cat.columns[t].items()
                if not (perm.get("hide_pii") and f"{t}.{c}" in cat.pii)][:16]
        slice_["tables"].append({"table": t, "grain": cat.meta.get("grains", {}).get(t, []), "columns": cols, "dropped_columns": 0})
        added.append(t)
    return added


AGG_TOKENS = {"agg", "daily", "weekly", "monthly", "quarterly", "yearly", "summary", "snapshot"}
_coverage: dict[str, tuple[float, Any]] = {}


def is_agg(table: str) -> bool:
    return bool(set(table.split(".", 1)[-1].lower().split("_")) & AGG_TOKENS)


# cột thời gian kỹ thuật (lúc ETL ghi dòng): không nói dữ liệu nghiệp vụ phủ tới đâu
TECH_TIME = re.compile(r"^(updated|modified|loaded|load|etl|ingested|synced|inserted|_)", re.I)


def business_time_column(cat, table: str) -> str | None:
    tcols = [c for c in cat.columns.get(table, {}) if cat.is_time(f"{table}.{c}")]
    return next((c for c in tcols if not TECH_TIME.match(c)), None)


def span(cat, table: str):
    """(ngày nhỏ nhất, ngày lớn nhất) của cột thời gian nghiệp vụ (bỏ updated_at…), kiểu date; (None, None) nếu không có / lỗi.
    Cache 5 phút."""
    import time as _t
    from datetime import date, datetime

    from lvda.rag import execute

    hit = _coverage.get(table)
    if hit and _t.monotonic() - hit[0] < 300:
        return hit[1]

    def as_date(raw):
        if isinstance(raw, datetime):
            return raw.date()
        if isinstance(raw, date):
            return raw
        if isinstance(raw, str):
            try:
                return date.fromisoformat(raw[:10])
            except ValueError:
                return None
        return None

    col = business_time_column(cat, table)
    val = (None, None)
    if col:
        q = ".".join(f'"{p}"' for p in table.split("."))
        res, err = execute.run(f'SELECT min("{col}"), max("{col}") FROM {q}')
        row = res["rows"][0] if res and not err and res["rows"] else [None, None]
        val = (as_date(row[0]), as_date(row[1]))
    _coverage[table] = (_t.monotonic(), val)
    return val


def latest(cat, table: str):
    """Ngày lớn nhất của cột thời gian nghiệp vụ; None nếu không có / lỗi."""
    return span(cat, table)[1]


def before_data(cat, tables: list[str], end: str) -> dict[str, Any]:
    """{bảng: (ngày đầu, ngày cuối)} của các bảng mà kỳ được hỏi (kết thúc trước `end`, ISO, không gồm) nằm hẳn TRƯỚC ngày đầu
    tiên có dữ liệu: hỏi năm 2023 khi đơn hàng bắt đầu từ 01/2024."""
    out = {}
    for t in tables:
        if DIM_TABLE.search(t):
            continue
        first, last = span(cat, t)
        if first is not None and first.isoformat() >= end[:10]:
            out[t] = (first, last)
    return out


def gaps(cat, tables: list[str], start: str) -> dict[str, Any]:
    """{bảng: ngày mới nhất} của các bảng chưa có dữ liệu tới kỳ bắt đầu `start` (ISO)."""
    out = {}
    for t in tables:
        if DIM_TABLE.search(t):
            continue  # bảng danh mục: cột thời gian là ngày tạo/sửa bản ghi, không phải khoảng dữ liệu của số liệu
        d = latest(cat, t)
        if d is not None and d.isoformat() < start:
            out[t] = d
    return out


def stale_aggregates(slice_: dict[str, Any], cat, start: str) -> dict[str, Any]:
    """Bảng tổng hợp trong slice chưa có dữ liệu tới kỳ được hỏi: bảng tổng hợp dựng theo lịch nên thường chậm hơn bảng
    chi tiết; dùng nó cho kỳ chưa dựng thì SUM ra NULL."""
    return gaps(cat, [x["table"] for x in slice_["tables"] if is_agg(x["table"])], start)


def add_backup(slice_: dict[str, Any], cat, perm: dict[str, Any], missing: list[str], target: str | None = None) -> dict[str, Any]:
    """M11.4 truy xuất sửa: nạp bảng dự phòng (và bảng chứa cột còn thiếu) vào schema_slice. `target`: mẫu tên bảng của
    đối tượng câu hỏi hỏi (Q01 SQL nhóm lệch đối tượng) — nạp các bảng đó trước."""
    present = {t["table"] for t in slice_["tables"]}
    want = target_tables(cat, present, target) if target else []
    if not want:  # có bảng đúng đối tượng thì chỉ nạp các bảng đó, không pha thêm bảng dự phòng chung chung
        want = list(slice_.get("backup_tables", []))
    if not want:  # chưa có bảng dự phòng: lấy các bảng kề 1 bước của bảng đang giữ (theo đồ thị join)
        for r in cat.relationships:
            for a, b in ((r["child"], r["parent"]), (r["parent"], r["child"])):
                if a in present and b not in present and b not in cat.deprecated:
                    want.append(b)
    for name in missing:
        col = name.split(".")[-1].lower()
        want += [t for t, cols in cat.columns.items() if col in cols and t.split(".")[0] in cat.allowed_schemas and t not in cat.deprecated][:2]
    added = []
    for t in dict.fromkeys(want):
        if t in present or t not in cat.columns:
            continue
        cols = [{"name": c, "type": typ, "pii": f"{t}.{c}" in cat.pii} for c, typ in cat.columns[t].items()
                if not (perm.get("hide_pii") and f"{t}.{c}" in cat.pii)][:16]
        slice_["tables"].append({"table": t, "grain": cat.meta.get("grains", {}).get(t, []), "columns": cols, "dropped_columns": 0})
        added.append(t)
        if len(added) >= 3:
            break
    slice_["backup_tables"] = [t for t in slice_.get("backup_tables", []) if t not in added]
    return {"added": added}


# ------------------------------------------------------------------ M9
def skeleton(sql: str) -> set[str]:
    """Khung AST: bảng, kiểu tổng hợp, có GROUP BY / JOIN / HAVING / CTE (literal bị bỏ)."""
    try:
        t = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return set()
    feats = {f"t:{x.sql()}" for x in t.find_all(exp.Table)}
    feats |= {f"agg:{type(a).__name__}" for a in t.find_all(exp.AggFunc)}
    feats |= {f"has:{k}" for k, cls in (("group", exp.Group), ("join", exp.Join), ("having", exp.Having), ("cte", exp.CTE),
                                        ("window", exp.Window)) if t.find(cls)}
    return feats


def exemplars_vector(database_id: int, qvec: list[float] | None, question_ascii: str, ranked_metrics: list[tuple[str, float]],
                     metrics_by_id: dict[str, dict]) -> list[dict[str, Any]]:
    """M9a: truy vấn mẫu đã duyệt (Xanh) gần nhất + định nghĩa của chỉ số gần câu hỏi nhất làm ví dụ."""
    out: list[dict[str, Any]] = []
    for r in search_index(database_id, "example", "vector", question_ascii, qvec, {}, None, k=6) + \
            search_index(database_id, "example", "keyword", question_ascii, None, {}, None, k=6):
        if r["meta"].get("verdict") == "green" and not any(o["question"] == r["title"] for o in out):
            out.append({"question": r["title"], "sql": r["meta"]["sql"], "score": r["score"], "source": "verified"})
    for mid, p in ranked_metrics[:3]:
        m = metrics_by_id.get(mid)
        if m and m.get("status") == "certified":
            out.append({"question": f"{m['name_vi']} (định nghĩa chuẩn)", "sql": m["canonical_sql"].strip(), "score": p, "source": "metric"})
    return out


def rank_exemplars(cands: list[dict[str, Any]], slice_tables: list[str], k: int = 3, lam: float = 0.7) -> list[dict[str, Any]]:
    """M9b: điểm = độ gần vector + độ trùng khung AST với các bảng của slice; MMR để chọn đa dạng."""
    target = {f"t:{t}" for t in slice_tables}
    for c in cands:
        sk = skeleton(c["sql"])
        c["_sk"] = sk
        tabs = {x for x in sk if x.startswith("t:")}
        ast = len(tabs & target) / max(len(tabs | target), 1)
        c["rel"] = round(0.5 * float(c["score"]) + 0.5 * ast, 4)
    chosen: list[dict[str, Any]] = []
    pool = sorted(cands, key=lambda c: -c["rel"])
    while pool and len(chosen) < k:
        def mmr(c):
            sim = max((len(c["_sk"] & o["_sk"]) / max(len(c["_sk"] | o["_sk"]), 1) for o in chosen), default=0)
            return lam * c["rel"] - (1 - lam) * sim
        best = max(pool, key=mmr)
        chosen.append(best)
        pool.remove(best)
    return [{k2: v for k2, v in c.items() if k2 != "_sk"} for c in chosen]


def ascii_of(text: str) -> str:
    return strip_accents(text)
