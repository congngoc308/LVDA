"""M4 Chỉ mục tri thức warehouse (offline) + bộ từ vựng trong RAM cho M0.

6 loại thẻ trong app.rag_cards (mỗi thẻ có tsvector trên bản không dấu, trigram, vector BGE-M3 1024 chiều):
  table, column (M4.1 làm giàu: bảng, miền, vai trò, lineage, mô tả đã duyệt), metric (tầng 1 của Metric Skill),
  join (cạnh + cardinality), value (giá trị cột phân loại, đã loại cột PII, example (truy vấn mẫu đã duyệt).
Chỉ tính lại embedding cho thẻ có signature_hash đổi (nhóm cache IV).

Lexicon: Aho-Corasick trên cả bản có dấu và không dấu (M0.2) + MinHash LSH cho giá trị (M0.4), dựng lại khi
vector phiên bản (metric_ver, catalog_ver) đổi.

Chạy tay: python -m lvda.rag.index <database_id> [--full]
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import ahocorasick
from datasketch import MinHash, MinHashLSH

from lvda import db
from lvda.agent.nlu import DIMENSIONS, ENTITIES, OUT_OF_SCOPE_HINTS, strip_accents
from lvda.catalog import Catalog, catalog_for
from lvda.metrics import list_metrics
from lvda.rag import onnx_models

log = logging.getLogger("lvda.rag.index")

SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE TABLE IF NOT EXISTS app.rag_cards (
  id bigserial PRIMARY KEY, database_id int NOT NULL REFERENCES app.databases(id) ON DELETE CASCADE,
  kind text NOT NULL, key text NOT NULL, domain text, title text NOT NULL, body text NOT NULL, ascii text NOT NULL,
  meta jsonb NOT NULL DEFAULT '{}'::jsonb, trust real NOT NULL DEFAULT 0, signature_hash text NOT NULL,
  embedding vector(1024), embedding_model text, tsv tsvector, updated_at timestamptz DEFAULT now(),
  UNIQUE (database_id, kind, key));
CREATE INDEX IF NOT EXISTS rag_cards_tsv ON app.rag_cards USING gin (tsv);
CREATE INDEX IF NOT EXISTS rag_cards_trgm ON app.rag_cards USING gin (ascii gin_trgm_ops);
CREATE INDEX IF NOT EXISTS rag_cards_hnsw ON app.rag_cards USING hnsw (embedding vector_cosine_ops);
CREATE TABLE IF NOT EXISTS app.rag_index_state (
  database_id int PRIMARY KEY REFERENCES app.databases(id) ON DELETE CASCADE, catalog_ver text, metric_ver text,
  built_at timestamptz DEFAULT now(), stats jsonb);
CREATE TABLE IF NOT EXISTS app.rag_answer_cache (
  key text PRIMARY KEY, database_id int NOT NULL REFERENCES app.databases(id) ON DELETE CASCADE, metric_id text,
  question text NOT NULL, signature jsonb NOT NULL, perm_group text NOT NULL, versions jsonb NOT NULL,
  embedding vector(1024), run jsonb NOT NULL, hits int NOT NULL DEFAULT 0, created_at timestamptz DEFAULT now(),
  expires_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS rag_answer_cache_hnsw ON app.rag_answer_cache USING hnsw (embedding vector_cosine_ops);
CREATE TABLE IF NOT EXISTS app.rag_negative_cache (
  key text PRIMARY KEY, database_id int NOT NULL, answer jsonb NOT NULL, expires_at timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS app.rag_outbox (
  id bigserial PRIMARY KEY, database_id int NOT NULL, run_id text, kind text NOT NULL, payload jsonb NOT NULL,
  status text NOT NULL DEFAULT 'pending', error text, created_at timestamptz DEFAULT now(), done_at timestamptz);
CREATE TABLE IF NOT EXISTS app.rag_suggestions (
  id bigserial PRIMARY KEY, database_id int NOT NULL REFERENCES app.databases(id) ON DELETE CASCADE,
  kind text NOT NULL, title text NOT NULL, payload jsonb NOT NULL, source_run text,
  status text NOT NULL DEFAULT 'pending', created_at timestamptz DEFAULT now());
"""

# Bảng dịch giá trị (M8 bước 4): giá trị thật → cách người Việt hay gọi
VALUE_ALIASES: dict[str, list[str]] = {
    "delivered": ["đã giao", "giao thành công", "đã nhận"], "canceled": ["đã hủy", "bị hủy", "hủy"],
    "shipped": ["đang giao", "đã gửi"], "invoiced": ["đã xuất hóa đơn"], "processing": ["đang xử lý"],
    "unavailable": ["không khả dụng", "hết hàng"], "approved": ["đã duyệt"], "created": ["mới tạo"],
    "credit_card": ["thẻ tín dụng", "credit card"], "debit_card": ["thẻ ghi nợ"], "boleto": ["boleto", "phiếu boleto"],
    "voucher": ["phiếu giảm giá", "voucher"],
    "SP": ["são paulo", "sao paulo"], "RJ": ["rio de janeiro", "rio"], "MG": ["minas gerais"], "RS": ["rio grande do sul"],
    "PR": ["paraná", "parana"], "SC": ["santa catarina"], "BA": ["bahia"], "DF": ["distrito federal", "brasília", "brasilia"],
    "GO": ["goiás", "goias"], "ES": ["espírito santo", "espirito santo"], "PE": ["pernambuco"], "CE": ["ceará", "ceara"],
}
COMPARE_TERMS = {"cùng kỳ": "yoy", "so với cùng kỳ": "yoy", "năm ngoái": "yoy_hint", "kỳ trước": "pop", "liền trước": "pop",
                 "so với": "compare"}
AGG_TERMS = {"top": "top", "cao nhất": "top", "nhiều nhất": "top", "thấp nhất": "bottom", "ít nhất": "bottom",
             "tỉ trọng": "share", "tỷ trọng": "share", "trung bình": "avg", "tổng": "sum", "đếm": "count", "bao nhiêu": "count"}
MAX_DISTINCT = 300
# đổi cách dựng thẻ thì tăng số này: chỉ mục của mọi database được dựng lại ở câu hỏi kế tiếp
CARDS_VERSION = 2
# bảng không đáng lấy giá trị phân loại: trung gian, lịch sử, tổng hợp, nhật ký, bản sao
NO_VALUE_TABLE = {"stg", "staging", "hist", "raw", "tmp", "bak", "backup", "snapshot", "log", "audit", "agg"}


def ensure_schema() -> None:
    with db.app_conn() as conn:
        conn.execute(SCHEMA_SQL)
        conn.commit()


def _sig(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:24]


def catalog_ver(cat: Catalog) -> str:
    return _sig(CARDS_VERSION, sorted((t, sorted(c.items())) for t, c in cat.columns.items()), cat.relationships)[:16]


def metric_ver(database_id: int) -> str:
    rows = db.fetch_all("SELECT id, current_version, status FROM app.metrics WHERE database_id = %s ORDER BY id", (database_id,))
    return _sig([[r["id"], r["current_version"], r["status"]] for r in rows])[:16]


def sync_mark(database_id: int) -> str | None:
    r = db.fetch_one("SELECT max(finished_at) AS t FROM app.sync_runs WHERE database_id = %s AND status IN ('ok', 'partial')", (database_id,))
    return r["t"].isoformat() if r and r["t"] else None


# ------------------------------------------------------------------ dựng thẻ
def _role(cat: Catalog, table: str, col: str, typ: str) -> str:
    full = f"{table}.{col}"
    grain = set(cat.meta.get("grains", {}).get(table, []))
    if cat.is_time(full):
        return "time"
    if col in grain or col.endswith("_id") or full in cat.fk_map():
        return "key"
    if any(t in typ.lower() for t in ("int", "numeric", "double", "real", "decimal")) and not col.endswith(("_code", "_number")):
        return "measure"
    return "dimension"


def _cards(database_id: int, cat: Catalog) -> list[dict[str, Any]]:
    metrics = list_metrics(database_id)
    descs = {r["column_name"]: r["description"] for r in db.fetch_all(
        "SELECT column_name, description FROM app.column_descriptions WHERE database_id = %s AND status = 'approved'", (database_id,))}
    metric_cols: set[str] = set()
    from lvda.verifier import metric_analysis

    for m in metrics:
        try:
            an = metric_analysis(m, cat)
            metric_cols |= an.measure_columns() | set(an.tables and [])
            metric_cols |= {c for f in an.filters for c in (f.get("columns") or [f.get("column")]) if c}
        except Exception:  # noqa: BLE001 - chỉ số hỏng không chặn việc dựng index
            pass
    metric_tables = {c.rsplit(".", 1)[0] for c in metric_cols}
    cards: list[dict[str, Any]] = []
    rel_by_table: dict[str, list[str]] = {}
    for r in cat.relationships:
        rel_by_table.setdefault(r["child"], []).append(r["parent"])
        rel_by_table.setdefault(r["parent"], []).append(r["child"])
    for table, cols in cat.columns.items():
        schema, name = table.split(".", 1)
        if schema not in cat.allowed_schemas:
            continue
        deprecated = table in cat.deprecated
        layer = "mart" if schema.endswith("mart") or name.startswith(("fct_", "dim_")) else "staging" if name.startswith("stg_") else schema
        trust = (0.3 if layer == "mart" else -0.2 if layer == "raw" else 0.0) + (0.2 if table in metric_tables else 0) - (1.0 if deprecated else 0)
        grain = cat.meta.get("grains", {}).get(table, [])
        body = (f"Bảng {table} (lớp {layer}{', NGỪNG DÙNG' if deprecated else ''}); grain: {', '.join(grain) or 'chưa khai báo'}; "
                f"nối với: {', '.join(sorted(set(rel_by_table.get(table, [])))) or 'không'}; cột: {', '.join(list(cols)[:40])}")
        cards.append({"kind": "table", "key": table, "domain": schema, "title": table, "body": body, "trust": trust,
                      "meta": {"layer": layer, "grain": grain, "deprecated": deprecated, "n_cols": len(cols)}})
        for col, typ in cols.items():
            full = f"{table}.{col}"
            role = _role(cat, table, col, typ)
            src = cat.mart_lineage.get(full) or cat.direct_lineage.get(full) or []
            desc = descs.get(full, "")
            body = (f"Cột {col} ({typ}) của bảng {table}, miền {schema}, vai trò {role}"
                    f"{', dữ liệu cá nhân (PII)' if full in cat.pii else ''}. {desc} "
                    f"{'Nguồn: ' + ', '.join(src[:4]) if src else ''}").strip()
            cards.append({"kind": "column", "key": full, "domain": schema, "title": full, "body": body,
                          "trust": trust + (0.15 if full in metric_cols else 0),
                          "meta": {"table": table, "column": col, "type": typ, "role": role, "pii": full in cat.pii,
                                   "described": bool(desc)}})
    for m in metrics:
        if m.get("status") == "deprecated":
            continue
        body = f"Chỉ số {m['name_vi']} ({m['id']}): {m.get('description', '')}. Tên gọi khác: {', '.join(m.get('synonyms', []))}."
        cards.append({"kind": "metric", "key": m["id"], "domain": "metric", "title": m["name_vi"], "body": body,
                      "trust": 0.5 if m["status"] == "certified" else 0.0,
                      "meta": {"status": m["status"], "aliases": [m["name_vi"], *m.get("synonyms", [])], "format": m.get("format")}})
    for r in cat.relationships:
        k0, k1 = r["keys"]
        body = (f"Join {r['child']} → {r['parent']} qua {k0} = {k1}; quan hệ nhiều-một (n-1), "
                f"{'chỉ còn 1 dòng khi ' + json.dumps(r['unique_when'], ensure_ascii=False) if r.get('unique_when') else 'dễ nhân dòng khi tính từ phía ' + r['parent']}")
        cards.append({"kind": "join", "key": f"{k0}={k1}", "domain": r["child"].split(".")[0], "title": f"{r['child']} → {r['parent']}",
                      "body": body, "trust": 0.2, "meta": {"child": r["child"], "parent": r["parent"], "keys": r["keys"],
                                                         "unique_when": r.get("unique_when"), "cardinality": "n-1"}})
    cards += _value_cards(cat, database_id)
    for q in db.fetch_all("SELECT id, question, sql, metric_id FROM app.verified_queries WHERE database_id = %s AND active", (database_id,)):
        cards.append({"kind": "example", "key": f"vq:{q['id']}", "domain": "example", "title": q["question"],
                      "body": q["question"], "trust": 0.4, "meta": {"sql": q["sql"], "metric_id": q["metric_id"], "verdict": "green"}})
    return cards


def _value_cards(cat: Catalog, database_id: int | None = None) -> list[dict[str, Any]]:
    """Giá trị thực tế của cột phân loại ít giá trị (không quét cột PII, không quét bảng raw/staging)."""
    out: list[dict[str, Any]] = []
    for table, cols in cat.columns.items():
        schema, name = table.split(".", 1)
        # tên bảng có tiền tố miền (core_dim_channel, sales_fct_order): xét theo từng phần của tên, không chỉ đầu tên.
        # Trước đây chỉ nhận dim_/fct_ ở đầu tên hay schema *mart, nên database đồng bộ không có thẻ giá trị nào
        parts = set(name.lower().split("_"))
        legacy = schema.endswith("mart") or name.startswith(("fct_", "dim_"))
        layer_ok = legacy or bool(parts & {"fct", "dim", "ref"})
        if (schema not in cat.allowed_schemas or name.startswith("stg_") or "geolocation" in name or parts & NO_VALUE_TABLE
                or not layer_ok or table in cat.deprecated or name.rsplit("_", 1)[-1][:1] == "v" and name.rsplit("_", 1)[-1][1:].isdigit()):
            continue
        for col, typ in cols.items():
            full = f"{table}.{col}"
            if full in cat.pii or "char" not in typ.lower() and "text" not in typ.lower() or col.endswith("_id"):
                continue
            try:
                res = db.run_readonly(f'SELECT {col} AS v, count(*) AS n FROM {table} WHERE {col} IS NOT NULL '
                                      f'GROUP BY 1 ORDER BY 2 DESC LIMIT {MAX_DISTINCT + 1}', database_id=database_id)
            except Exception:  # noqa: BLE001 - bảng chỉ có trong catalog (không có dữ liệu) thì bỏ qua
                continue
            rows = res["rows"]
            if not rows or len(rows) > MAX_DISTINCT:
                continue
            for v, n in rows:
                v = str(v)
                aliases = VALUE_ALIASES.get(v, [])
                pretty = v.replace("_", " ")
                out.append({"kind": "value", "key": f"{full}={v}", "domain": schema, "title": v,
                            "body": f"Giá trị '{v}' ({', '.join([pretty, *aliases])}) của cột {full}, {n} dòng",
                            "trust": 0.0, "meta": {"column": full, "value": v, "count": n, "aliases": aliases, "pretty": pretty,
                                                    # spot=False: chỉ cho JEV chọn khái niệm và tìm vector; không đưa vào bộ dò
                                                    # chữ của M0 (giá trị tiếng Việt như “Mới”, “Cửa hàng” trùng chữ thường gặp)
                                                    "spot": legacy}})
    return out


def build(database_id: int, full: bool = False, background_embed: bool = False) -> dict[str, Any]:
    """Dựng/cập nhật 6 chỉ mục. Chỉ nhúng lại thẻ có signature_hash mới.

    Hai pha: ghi thẻ (tìm theo từ khóa dùng được ngay) rồi mới nhúng vector theo từng lô, lô nào xong ghi lô đó.
    background_embed=True: pha nhúng chạy nền để câu hỏi đầu tiên trên warehouse lớn không phải chờ hàng chục phút.
    """
    ensure_schema()
    t0 = time.perf_counter()
    cat = catalog_for(database_id)
    cards = _cards(database_id, cat)
    old = {(r["kind"], r["key"]): r["signature_hash"] for r in db.fetch_all(
        "SELECT kind, key, signature_hash FROM app.rag_cards WHERE database_id = %s AND embedding IS NOT NULL", (database_id,))}
    emb = onnx_models.embedder()
    for c in cards:
        c["ascii"] = strip_accents(f"{c['title']} {c['body']}")
        c["signature_hash"] = _sig(c["kind"], c["key"], c["body"], onnx_models.EMBED_MODEL_ID if emb else None)
    todo = [c for c in cards if full or old.get((c["kind"], c["key"])) != c["signature_hash"]]
    with db.app_conn() as conn:
        keep = {(c["kind"], c["key"]) for c in cards}
        stale = [(k, key) for k, key in {(r["kind"], r["key"]) for r in db.fetch_all(
            "SELECT kind, key FROM app.rag_cards WHERE database_id = %s", (database_id,))} - keep]
        for kind, key in stale:
            conn.execute("DELETE FROM app.rag_cards WHERE database_id = %s AND kind = %s AND key = %s", (database_id, kind, key))
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO app.rag_cards (database_id, kind, key, domain, title, body, ascii, meta, trust, signature_hash,
                     embedding, embedding_model, tsv)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,NULL, to_tsvector('simple', %s))
                   ON CONFLICT (database_id, kind, key) DO UPDATE SET domain = EXCLUDED.domain, title = EXCLUDED.title,
                     body = EXCLUDED.body, ascii = EXCLUDED.ascii, meta = EXCLUDED.meta, trust = EXCLUDED.trust,
                     signature_hash = EXCLUDED.signature_hash, embedding = NULL, embedding_model = NULL,
                     tsv = EXCLUDED.tsv, updated_at = now()""",
                [(database_id, c["kind"], c["key"], c["domain"], c["title"], c["body"], c["ascii"], db.jsonb(c["meta"]),
                  c["trust"], c["signature_hash"], c["ascii"].replace("_", " ").replace(".", " ")) for c in todo])
        stats = {k: sum(1 for c in cards if c["kind"] == k) for k in ("table", "column", "metric", "join", "value", "example")}
        stats.update(embedded=len(todo) if emb else 0, seconds=round(time.perf_counter() - t0, 1), adapter="onnx" if emb else "none")
        conn.execute("""INSERT INTO app.rag_index_state (database_id, catalog_ver, metric_ver, built_at, stats)
                        VALUES (%s,%s,%s,now(),%s) ON CONFLICT (database_id) DO UPDATE SET catalog_ver = EXCLUDED.catalog_ver,
                        metric_ver = EXCLUDED.metric_ver, built_at = now(), stats = EXCLUDED.stats""",
                     (database_id, catalog_ver(cat), metric_ver(database_id), db.jsonb(stats)))
        conn.commit()
    _lexicons.pop(database_id, None)
    log.info("rag index db=%s %s", database_id, stats)
    if emb is not None and todo:
        if background_embed:
            embed_pending(database_id, wait=False)
        else:
            _embed(database_id)
    return stats


EMBED_CHUNK = 64
_embedding: set[int] = set()
_embed_lock = threading.Lock()


def _embed(database_id: int) -> int:
    """Nhúng các thẻ chưa có vector, ghi theo từng lô (dừng giữa chừng thì lần sau làm tiếp)."""
    emb = onnx_models.embedder()
    if emb is None:
        return 0
    done = 0
    while True:
        rows = db.fetch_all("""SELECT id, body FROM app.rag_cards WHERE database_id = %s AND embedding IS NULL
                               ORDER BY CASE kind WHEN 'metric' THEN 0 WHEN 'table' THEN 1 WHEN 'example' THEN 2 ELSE 3 END, id
                               LIMIT %s""", (database_id, EMBED_CHUNK))
        if not rows:
            return done
        vecs = emb.embed([r["body"] for r in rows])
        with db.app_conn() as conn:
            with conn.cursor() as cur:
                cur.executemany("UPDATE app.rag_cards SET embedding = %s::vector, embedding_model = %s WHERE id = %s",
                                [(onnx_models.vec_literal(v), onnx_models.EMBED_MODEL_ID, r["id"]) for r, v in zip(rows, vecs, strict=True)])
            conn.commit()
        done += len(rows)


def embed_pending(database_id: int, wait: bool = False) -> None:
    """Chạy pha nhúng (mỗi database tối đa một luồng)."""
    with _embed_lock:
        if database_id in _embedding:
            return
        _embedding.add(database_id)

    def work() -> None:
        try:
            n = _embed(database_id)
            if n:
                log.info("rag embed db=%s cards=%s", database_id, n)
        except Exception:  # noqa: BLE001
            log.exception("rag embed db=%s", database_id)
        finally:
            with _embed_lock:
                _embedding.discard(database_id)

    if wait:
        work()
    else:
        threading.Thread(target=work, name=f"rag-embed-{database_id}", daemon=True).start()


_build_lock = threading.Lock()
_checked: set[int] = set()


def ensure_index(database_id: int) -> None:
    """Dựng chỉ mục nếu chưa có hoặc catalog/chỉ số đã đổi phiên bản. Vector được nhúng nền, không chặn câu hỏi."""
    ensure_schema()
    if _current(database_id):
        if database_id not in _checked:  # lần đầu trong tiến trình: nhúng nốt phần còn dở của lần trước
            _checked.add(database_id)
            if db.fetch_one("SELECT 1 AS x FROM app.rag_cards WHERE database_id = %s AND embedding IS NULL LIMIT 1", (database_id,)):
                embed_pending(database_id)
        return
    with _build_lock:
        if not _current(database_id):  # luồng khác vừa dựng xong
            build(database_id, background_embed=True)


def _current(database_id: int) -> bool:
    st = db.fetch_one("SELECT catalog_ver, metric_ver FROM app.rag_index_state WHERE database_id = %s", (database_id,))
    return bool(st and st["catalog_ver"] == catalog_ver(catalog_for(database_id)) and st["metric_ver"] == metric_ver(database_id))


# ------------------------------------------------------------------ lexicon cho M0 (Aho-Corasick + LSH)
@dataclass
class Lexicon:
    version: str
    automaton: Any
    lsh: MinHashLSH
    values: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # khóa LSH → các giá trị
    n_terms: int = 0


def _shingles(s: str) -> set[str]:
    s = f" {s} "
    return {s[i:i + 3] for i in range(len(s) - 2)}


def minhash(s: str) -> MinHash:
    m = MinHash(num_perm=64, seed=7)
    for g in _shingles(s):
        m.update(g.encode())
    return m


_lexicons: dict[int, Lexicon] = {}
_lex_lock = threading.Lock()


def lexicon(database_id: int) -> Lexicon:
    ver = metric_ver(database_id) + catalog_ver(catalog_for(database_id))
    lx = _lexicons.get(database_id)
    if lx and lx.version == ver:
        return lx
    with _lex_lock:
        lx = _lexicons.get(database_id)
        if lx and lx.version == ver:
            return lx
        lx = _build_lexicon(database_id, ver)
        _lexicons[database_id] = lx
        return lx


def _build_lexicon(database_id: int, ver: str) -> Lexicon:
    A = ahocorasick.Automaton()
    terms: dict[str, list[dict[str, Any]]] = {}

    def add(term: str, hit: dict[str, Any]) -> None:
        for form in {term.lower().strip(), strip_accents(term)}:
            if len(form) >= 2:
                terms.setdefault(form, []).append(hit)

    for m in list_metrics(database_id):
        if m.get("status") == "deprecated":
            continue
        for syn in [m["name_vi"], *m.get("synonyms", [])]:
            add(syn, {"type": "metric", "id": m["id"], "status": m["status"]})
    for k, d in DIMENSIONS.items():
        for p in d["patterns"]:
            add(p, {"type": "dimension", "id": k})
    for k, e in ENTITIES.items():
        for p in e["patterns"]:
            add(p, {"type": "entity", "id": k})
    for t, kind in COMPARE_TERMS.items():
        add(t, {"type": "compare", "id": kind})
    for t, kind in AGG_TERMS.items():
        add(t, {"type": "agg", "id": kind})
    for h in OUT_OF_SCOPE_HINTS:
        add(h, {"type": "oos", "id": h})
    for t in ("định nghĩa", "là gì", "tính như thế nào", "công thức", "lấy từ đâu", "bảng nào", "cột nào", "lineage"):
        add(t, {"type": "meta", "id": t})
    lsh = MinHashLSH(threshold=0.5, num_perm=64)
    values: dict[str, list[dict[str, Any]]] = {}
    try:
        rows = db.fetch_all("SELECT meta FROM app.rag_cards WHERE database_id = %s AND kind = 'value'", (database_id,))
    except Exception:  # noqa: BLE001 - chưa có bảng chỉ mục
        rows = []
    for r in rows:
        meta = r["meta"]
        if meta.get("spot") is False:
            continue
        hit = {"type": "value", "column": meta["column"], "value": meta["value"]}
        forms = {meta["pretty"], *meta.get("aliases", [])}
        if len(meta["value"]) == 2 and meta["value"].isupper():
            forms.add(meta["value"])  # mã bang: chỉ khớp chính xác (quá ngắn cho LSH)
        for f in forms:
            add(f, hit)
            a = strip_accents(f)
            if len(a) >= 4:
                if a not in values:
                    lsh.insert(a, minhash(a))
                values.setdefault(a, []).append(hit)
    for form, hits in terms.items():
        A.add_word(form, (form, hits))
    A.make_automaton()
    return Lexicon(ver, A, lsh, values, len(terms))


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO)
    print(json.dumps(build(int(sys.argv[1]) if len(sys.argv) > 1 else 1, full="--full" in sys.argv), ensure_ascii=False))
