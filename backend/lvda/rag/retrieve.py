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
from typing import Any

import sqlglot
from sqlglot import exp

from lvda import db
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
    top = sorted(tables.values(), key=lambda x: -x["score"])[:3]
    for t in top:
        for r in cat.relationships:
            for a, b in ((r["child"], r["parent"]), (r["parent"], r["child"])):
                if a == t["table"] and b not in tables and b not in cat.deprecated:
                    tables[b] = {"table": b, "score": t["score"] * 0.25, "body": f"Bảng {b}", "via": "1-hop"}
    ranked = sorted(tables.values(), key=lambda x: -x["score"])[:15]
    reranked = False
    if len(ranked) > 1 and onnx_models.reranker() is not None:
        scores = onnx_models.reranker().score(question, [t["body"] for t in ranked])
        for t, s in zip(ranked, scores, strict=True):
            t["rerank"] = round(s, 4)
            t["final"] = round(0.65 * s + 0.35 * t["score"] / max(ranked[0]["score"], 1e-9), 4)
        ranked.sort(key=lambda x: -x["final"])
        reranked = True
    else:
        for t in ranked:
            t["final"] = round(t["score"] / max(ranked[0]["score"], 1e-9), 4) if ranked else 0
    return {"tables": ranked, "reranked": reranked}


# ------------------------------------------------------------------ M6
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
                + (0.015 if cat.is_time(full) else 0)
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


def add_backup(slice_: dict[str, Any], cat, perm: dict[str, Any], missing: list[str]) -> dict[str, Any]:
    """M11.4 truy xuất sửa: nạp bảng dự phòng (và bảng chứa cột còn thiếu) vào schema_slice."""
    present = {t["table"] for t in slice_["tables"]}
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
