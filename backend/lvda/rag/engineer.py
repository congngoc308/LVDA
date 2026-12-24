"""Trả lời các lượt kiểu data engineer (T1): metric_def, schema, lineage, quality, sql.

Mọi câu trả lời đọc thẳng từ nguồn chuẩn, không gọi LLM:
  metric_def  định nghĩa chỉ số (YAML đã chứng nhận): mô tả, công thức, bộ lọc bắt buộc, đơn vị; so sánh hai chỉ số
  schema      catalog: bảng, cột, kiểu, grain, quan hệ join, mô tả
  lineage     lineage cột/bảng đã tính từ SQL của view; ảnh hưởng hạ nguồn lấy từ explorer.impact
  quality     SQL đếm dựng từ tên trong catalog: tỷ lệ trống, trùng, grain có duy nhất không, độ mới
  sql         SQL của câu trước và kết quả kiểm; nhờ viết SQL thì chuyển sang pipeline số liệu

Câu không đủ rõ để trả lời bằng bản soạn sẵn (ví dụ kiểm tra chất lượng có điều kiện riêng) trả None: graph chuyển sang
pipeline số liệu M0–M14 để viết SQL và kiểm như mọi câu hỏi khác.
"""

from __future__ import annotations

import re
from typing import Any

from lvda.rag.turn import _ascii

Answer = dict[str, Any]
IDENT = re.compile(r"[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*){0,2}")
LAYER_ORDER = {"mart": 0, "raw": 1}
STATUS_VI = {"certified": "đã chứng nhận", "draft": "bản nháp", "deprecated": "ngừng dùng"}
FORMAT_VI = {"currency": "tiền tệ", "percent": "phần trăm", "integer": "số đếm", "days": "số ngày", "score": "điểm",
             "number": "số"}


def _order(name: str, cat=None) -> tuple[int, bool, bool, str]:
    """mart trước raw; trong một lớp: bảng đang dùng trước bảng ngừng dùng, bảng chính trước bảng trung gian stg_."""
    table = name if cat is None or name in cat.columns else name.rsplit(".", 1)[0]
    return (LAYER_ORDER.get(name.split(".", 1)[0], 2), bool(cat and table in cat.deprecated),
            table.split(".", 1)[-1].startswith("stg_"), name)


def _one_per_name(cols: list[str]) -> list[str]:
    """Cột trùng tên ở nhiều bảng (bản mart, stg, raw): giữ bản đầu tiên (đã xếp mart chính trước)."""
    seen: set[str] = set()
    out = []
    for c in cols:
        n = c.rsplit(".", 1)[-1]
        if n not in seen:
            seen.add(n)
            out.append(c)
    return out


def _when(v: Any) -> str:
    from datetime import datetime

    try:
        return f"{datetime.fromisoformat(str(v)):%d/%m/%Y %H:%M}"
    except ValueError:
        return str(v)


def _qi(name: str) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in name.split("."))


def _int(v: float | int) -> str:
    return f"{int(v):,}".replace(",", ".")


def _pct(a: float, b: float) -> str:
    p = a / b * 100 if b else 0.0
    return (f"{p:.0f}%" if p >= 10 else f"{p:.2f}%").replace(".", ",")


# ================================================================== tìm bảng, cột trong câu
def entities(database_id: int, text: str, perm: dict[str, Any] | None = None,
             reading: dict[str, Any] | None = None) -> dict[str, list[str]]:
    """Bảng và cột được nhắc tên trong câu (khớp đúng tên trong catalog). Không thấy tên nào thì lấy bảng/cột JEV đã chọn
    trong phiếu hiểu (“bảng đơn hàng” → fct_orders); không có phiếu thì tra chỉ mục metadata (M5) và lấy bảng/cột gần
    nhất, khi đó `guessed` = True."""
    from lvda.catalog import catalog_for

    cat = catalog_for(database_id)
    hide = (perm or {}).get("hide_pii")
    tables: list[str] = []
    cols: list[str] = []

    def add_col(fc: str) -> None:
        if fc not in cols and not (hide and fc in cat.pii):
            cols.append(fc)

    for tok in IDENT.findall(text.lower()):
        parts = tok.split(".")
        if len(parts) == 3 and parts[2] in cat.columns.get(f"{parts[0]}.{parts[1]}", {}):
            add_col(tok)
        elif len(parts) == 2:
            if tok in cat.columns:
                tables.append(tok)
            else:
                for t in cat.tables_named(parts[0]):
                    if parts[1] in cat.columns[t]:
                        add_col(f"{t}.{parts[1]}")
        elif len(tok) >= 3:
            named = cat.tables_named(tok)
            if named:
                tables += sorted(named, key=lambda n: _order(n, cat))
            elif "_" in tok or len(tok) >= 5:
                for t in sorted(cat.columns, key=lambda n: _order(n, cat)):
                    if tok in cat.columns[t]:
                        add_col(f"{t}.{tok}")
    tables = list(dict.fromkeys(tables))
    # “order_id của fct_orders”: cột tên chung chỉ lấy ở bảng được nêu
    inside = [c for c in cols if c.rsplit(".", 1)[0] in tables]
    cols = inside or cols
    if tables or cols:
        return {"tables": tables, "columns": cols, "guessed": False}  # type: ignore[dict-item]
    from lvda.rag.understand import pick, ranked_names

    jt, jc = pick(reading, "table"), pick(reading, "column")
    jt = jt if jt in cat.columns else None
    jc = jc if jc and jc.rsplit(".", 1)[0] in cat.columns and not (hide and jc in cat.pii) else None
    if jt or jc:
        if jt and jc and jc.rsplit(".", 1)[0] != jt:
            jc = None  # hai lựa chọn độc lập lệch bảng nhau: tin bảng
        return {"tables": [jt] if jt else [], "columns": [jc] if jc else [], "guessed": False, "jev": True}  # type: ignore[dict-item]
    if reading:
        # JEV không chắc: ứng viên để hỏi lại lấy từ xếp hạng của JEV (hiểu nghĩa) thay vì của chỉ mục chữ
        rt = [t for t in ranked_names(reading, "table") if t in cat.columns]
        rc = [c for c in ranked_names(reading, "column") if c.rsplit(".", 1)[0] in cat.columns and not (hide and c in cat.pii)]
        if rt or rc:
            return {"tables": rt, "columns": rc, "guessed": True}  # type: ignore[dict-item]
    return {**_search(database_id, text, perm or {}), "guessed": True}  # type: ignore[dict-item]


def _search(database_id: int, text: str, perm: dict[str, Any]) -> dict[str, list[str]]:
    from lvda.rag import m0, onnx_models, retrieve

    norm, a = m0.normalize(text)
    qvec = onnx_models.embed_one(norm)
    res: list[dict[str, Any]] = []
    for kind in ("table", "column"):
        for mode in ("keyword", "vector"):
            res += retrieve.search_index(database_id, kind, mode, a, qvec, perm, None, k=6)
    fused = retrieve.fuse(res)
    return {"tables": [t["key"] for t in fused.get("table", [])][:2], "columns": [c["key"] for c in fused.get("column", [])][:3]}


ASK_TEMPLATES = {"schema": "bảng {} có những cột gì", "column": "cột {} nằm ở bảng nào", "lineage": "{} đến từ đâu",
                 "join": "{} nối với bảng nào bằng khóa gì"}


def _ask_back(e: dict[str, list[str]], kind: str) -> Answer:
    """Không nhận ra câu hỏi nói về bảng/cột nào: hỏi lại kèm vài ứng viên gần nhất, không trả lời bằng ứng viên đoán."""
    names = [t.split(".", 1)[-1] for t in e.get("tables", [])][:2] + [c.rsplit(".", 1)[-1] for c in e.get("columns", [])][:2]
    names = list(dict.fromkeys(names))[:3]
    tpl = ASK_TEMPLATES[kind]
    sugg = [(ASK_TEMPLATES["column"] if kind == "schema" and n in {c.rsplit('.', 1)[-1] for c in e.get("columns", [])} else tpl).format(n)
            for n in names]
    text = "Mình chưa nhận ra bạn hỏi về bảng hay cột nào. " + (
        "Có phải một trong các mục dưới đây không? Hoặc gõ đúng tên bảng/cột." if sugg else "Bạn nêu tên bảng hoặc cột cụ thể giúp mình.")
    return {"text": text, "headline": None, "suggestions": sugg}


def _desc(database_id: int) -> dict[str, dict[str, Any]]:
    from lvda import explorer

    return explorer.corpus(database_id, explorer.index(database_id)).desc


def _d(desc: dict[str, dict[str, Any]], key: str) -> str:
    d = desc.get(key) or {}
    if d.get("source") == "source" and not d.get("updated_by_name"):
        return ""  # copied from a source's COMMENT ON (external input): a fact only once an engineer approved or edited it
    s = (d.get("description") or "").strip()
    return re.split(r"(?<=[.!?])\s", s, maxsplit=1)[0].rstrip(".") if s else ""


# ================================================================== metric_def
def _metric_ids(database_id: int, text: str, metrics: dict[str, dict[str, Any]]) -> list[str]:
    from lvda.rag import m0

    a = m0.analyze(database_id, text, None)
    ids = [h["id"] for h in a["lexicon_hits"] if h["type"] == "metric" and h["id"] in metrics]
    low = _ascii(text)
    ids += [mid for mid in metrics if re.search(rf"\b{re.escape(mid.lower())}\b", low)]
    return list(dict.fromkeys(ids))


def _metric_card(m: dict[str, Any]) -> dict[str, Any]:
    from lvda.rag.replies import sql_facts

    f = sql_facts(m.get("canonical_sql") or "")
    return {"formula": "; ".join(f["measures"]) or "—", "tables": f["tables"],
            "filters": [f"{x['column']} {x.get('op', '=')} {x['value']}" for x in m.get("required_filters") or []],
            "unit": (f"{m['unit']} ({FORMAT_VI.get(m.get('format') or '', 'số')})" if m.get("unit")
                     else FORMAT_VI.get(m.get("format") or "", "số")),
            "time": m.get("time_column") or "—"}


# câu hỏi định nghĩa có ý cụ thể (có/không, so sánh, chọn số nào): cần câu trả lời thẳng, không chỉ đọc lại thẻ chỉ số
SPECIFIC = re.compile(r"\b(co (?:gom|tinh|bao gom|tru|cong|loai|chua|dung|bang)|gom (?:ca )?\w+ (?:khong|ko)|khong\??$|ko\??$|"
                      r"khac (?:gi|nhau|cho nao|o cho nao|o diem nao)|dung (?:cai|so|chi so) nao|nen dung|chon (?:cai|so) nao|"
                      r"neu (?:chi )?tinh|co khac|vi sao (?:lai )?(?:dung|tinh|loai)|tai sao (?:lai )?(?:dung|tinh|loai|khong dung)|"
                      r"bang (?:\w+ )?chia|bo (?:dieu kien|bo loc|loc|filter)|(?:khac|lech|chenh) (?:la )?do)\b")
COMPARE = re.compile(r"\b(khac|so voi|hay|hoac|voi)\b")
# câu chắc chắn hỏi về định nghĩa (không phải hỏi số), kể cả khi T1 đoán là câu số liệu hay câu hỏi về kết quả trước
DEF_ROUTE = re.compile(r"\b(co (?:gom|tinh|bao gom|tru|loai|chua) \w+|bao gom (?:nhung )?gi|khac (?:gi|nhau|cho nao|o cho nao)|"
                       r"dung (?:cai|so|chi so) nao|nen dung (?:cai|so|chi so)|neu (?:chi )?tinh .{1,40} (?:thi )?co khac|"
                       r"(?:co )?bang \w+(?: \w+)? chia|dinh nghia|cong thuc|tinh (?:the|nhu the) nao|la gi|"
                       r"bo (?:dieu kien|bo loc|loc|filter)(?: \w+)? (?:thi|di)?|(?:khac|lech|chenh) (?:la )?do)\b")


DEF_TASKS = ("def_card", "def_specific", "def_ratio", "def_drop")


def _task(text: str) -> str | None:
    """Việc kỹ thuật câu hỏi muốn (JEV, đủ chắc); None thì các nhánh dùng luật từ khóa làm dự phòng."""
    from lvda.rag import cues

    return cues.get(text, "task")


def is_def_question(database_id: int, text: str, prev: dict[str, Any] | None) -> bool:
    """Câu hỏi định nghĩa có nêu chỉ số (hoặc nói về chỉ số của lượt trước) và không hỏi một kỳ cụ thể."""
    from lvda.metrics import list_metrics
    from lvda.rag import cues, m0

    a = _ascii(text)
    task = _task(text)
    if task is not None:
        # JEV đọc cả lượt trước: “số này tính thế nào” là hỏi về kết quả vừa có (about_result), không phải định nghĩa chỉ số
        if task not in DEF_TASKS or cues.get(text, "relation") == "about_result":
            return False
    elif not DEF_ROUTE.search(a) or re.search(r"\b(bao nhieu|may|thang \d|nam \d|quy \d)\b", a):
        return False
    elif re.search(r"\b((?:con )?so (?:nay|do|vua roi)|ket qua (?:nay|do|vua roi)|cau (?:tren|truoc))\b", a):
        return False  # “số này tính thế nào”: hỏi cách tính của kết quả vừa có, để T1 đưa sang nhánh giải thích
    if (m0.analyze(database_id, text, None).get("time_ctx") or {}).get("main"):
        return False
    metrics = {m["id"]: m for m in list_metrics(database_id) if m["status"] != "deprecated"}
    return bool(_metric_ids(database_id, text, metrics) or (prev and prev.get("metric_id") in metrics))


def _spec_facts(m: dict[str, Any]) -> dict[str, Any]:
    c = _metric_card(m)
    return {"id": m["id"], "tên": m["name_vi"], "mô tả": m.get("description"), "công thức": c["formula"],
            "bộ lọc bắt buộc": c["filters"], "giả định": m.get("assumptions") or [], "đơn vị": c["unit"],
            "cột thời gian": c["time"], "bảng": c["tables"], "SQL chuẩn": m.get("canonical_sql")}


DEF_PROMPT = """Bạn trả lời câu hỏi về ĐỊNH NGHĨA chỉ số, CHỈ dựa trên dữ kiện (định nghĩa đã chứng nhận).
Cách viết: tiếng Việt, cho người dùng nghiệp vụ, tối đa 3 câu ngắn. Câu đầu trả lời thẳng điều được hỏi. Nói bằng lời thường,
tên cột chỉ để trong ngoặc khi thật cần.
Theo loại câu hỏi:
- Hỏi có/không (có gồm, có tính, có bằng…): mở đầu bằng “Có,” hoặc “Không,” rồi nêu căn cứ.
- Hỏi có gồm/có tính/có trừ một GIÁ TRỊ dữ liệu (xem “giá trị được hỏi”, ví dụ một loại thanh toán) mà công thức và bộ lọc
  bắt buộc không lọc theo cột của giá trị đó: chỉ số không tách riêng giá trị này, nên phần liên quan tới nó KHÔNG bị trừ và vẫn
  nằm trong số. Viết theo mẫu: “Có, <chỉ số> tính trên <công thức bằng lời> và không trừ phần <giá trị>, nên <phần đó> vẫn nằm
  trong số.” Đừng trả lời “không gồm” khiến người đọc hiểu là đã bị loại. Câu sau nêu chỉ số nào có tách theo cột đó nếu dữ
  kiện có.
- Hỏi khác nhau: mở đầu bằng điểm khác quan trọng nhất.
- Giả định một điều kiện mà định nghĩa ĐÃ có sẵn (ví dụ “nếu chỉ tính đơn đã giao” khi bộ lọc bắt buộc đã là đơn đã giao):
  nói kết quả không đổi và vì sao.
- Xin quyết định nghiệp vụ (nên dùng số nào cho báo cáo tài chính…): không quyết thay, không mở đầu bằng Có/Không. Nêu mỗi
  chỉ số đo điều gì để người dùng chọn, và gợi ý xác nhận với người phụ trách báo cáo.
quotes: đoạn trích NGUYÊN VĂN từ dữ kiện làm căn cứ. Dữ kiện không đủ thì enough=false."""


def _value_facts(database_id: int, text: str, ms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Giá trị dữ liệu được nêu trong câu (“voucher” là một loại thanh toán): cột nào, chỉ số đang bàn có lọc theo cột đó
    không, và chỉ số chuẩn nào khác đọc bảng của cột đó. Thiếu dữ kiện này LLM dễ trả lời “không gồm” như thể đã bị loại."""
    from lvda.metrics import list_metrics
    from lvda.rag import m0

    out = []
    desc = _desc(database_id)
    others = [m for m in list_metrics(database_id) if m["status"] == "certified" and m["id"] not in {x["id"] for x in ms}]
    for h in m0.analyze(database_id, text, None)["lexicon_hits"]:
        if h["type"] != "value":
            continue
        col = h["column"]
        table = col.rsplit(".", 1)[0]
        bare = col.rsplit(".", 1)[-1]
        out.append({"giá trị": h["value"], "cột": col, "mô tả cột": _d(desc, col) or None,
                    "chỉ số đang bàn có lọc theo cột này": {m["name_vi"]: any(bare in f for f in _metric_card(m)["filters"])
                                                            or bare in (m.get("canonical_sql") or "") for m in ms},
                    "chỉ số khác đọc bảng này": [f"{m['name_vi']}: {(m.get('description') or '').strip()}" for m in others
                                                 if table.split(".")[-1] in (m.get("canonical_sql") or "")][:3]})
    return out[:3]


def _specific(text: str, ms: list[dict[str, Any]], database_id: int | None = None) -> tuple[str | None, list[str], dict[str, Any]]:
    import json

    from lvda.rag import replies
    from lvda.rag.gateway import GatewayUnavailable, wrap_data
    from lvda.rag.replies import _Grounded, _squash, _unsupported, _usage

    facts: list[dict[str, Any]] = [_spec_facts(m) for m in ms]
    vals = _value_facts(database_id, text, ms) if database_id is not None else []
    if vals:
        facts.append({"giá trị được hỏi": vals})
    try:
        prompt = "\n".join([DEF_PROMPT, f"Dữ kiện: {wrap_data(facts)}", f"Câu hỏi: {wrap_data(text)}"])
        # gọi qua replies.get_gateway như các câu trả lời bằng chữ khác (một chỗ để thay model khi kiểm thử)
        r = replies.get_gateway().chat_json("fast", "metric_def_answer", prompt, _Grounded, max_tokens=350)
    except GatewayUnavailable:
        return None, [], {}
    dump = _squash(json.dumps(facts, ensure_ascii=False))
    quotes = [q for q in r.data.quotes if q.strip()]
    bad = [q for q in quotes if _squash(q) not in dump] or _unsupported(r.data.answer, json.dumps(facts, ensure_ascii=False), text)
    use = _usage(r) | {"bad": bad}
    if bad or not r.data.answer.strip() or not r.data.enough:
        return None, [], use
    # LLM hay viết “(cột (price))” hay “cột (price)”: gọn lại thành “(price)”
    ans = re.sub(r"\(cột \(([^()]+)\)\)", r"(\1)", r.data.answer.strip())
    ans = re.sub(r"\bcột \(([^()]+)\)", r"(\1)", ans)
    return ans, quotes[:3], use


def _prev_metric_ids(prev: dict[str, Any] | None, metrics: dict[str, Any]) -> list[str]:
    """Chỉ số của lượt trước: một chỉ số (câu số liệu) hoặc hai chỉ số (lượt so sánh định nghĩa)."""
    if not prev:
        return []
    ids = list((prev.get("interpretation") or {}).get("metric_ids") or []) or ([prev["metric_id"]] if prev.get("metric_id") else [])
    return [i for i in ids if i in metrics]


def _column_role(m: dict[str, Any], col: str, queries: list[dict[str, str]] | None = None) -> str:
    """Chỉ số dùng một cột vào việc gì: bộ lọc bắt buộc, công thức, cột thời gian, hay chỉ để nối bảng. Đo được mức ảnh hưởng
    thì ghi các câu SQL đã chạy vào `queries` để người đọc đối chiếu."""
    from lvda.agent.answer import format_value

    bare = col.rsplit(".", 1)[-1]
    for f in m.get("required_filters") or []:
        if f["column"].rsplit(".", 1)[-1] == bare:
            out = (f"cột nằm trong bộ lọc bắt buộc ({bare} {f.get('op', '=')} {f['value']}), nên đổi giá trị hay ý nghĩa của cột "
                   "làm đổi tập dòng được tính")
            eff = _without_filter(m, bare) if m.get("canonical_sql") else None
            if eff and isinstance(eff[1], (int, float)) and isinstance(eff[2], (int, float)):
                # mức ảnh hưởng đo được: chạy SQL chuẩn khi giữ và khi bỏ điều kiện trên cột này (toàn bộ dữ liệu)
                fv = lambda v: format_value(v, m.get("format", "number"), m.get("unit") or "")  # noqa: E731
                out += f". Nếu điều kiện này mất tác dụng, số trên toàn bộ dữ liệu đổi từ {fv(eff[1])} thành {fv(eff[2])}"
                if queries is not None:
                    queries += [{"label": f"{m['name_vi']}: SQL chuẩn ({fv(eff[1])})", "sql": m["canonical_sql"]},
                                {"label": f"{m['name_vi']}: bỏ điều kiện trên {bare} ({fv(eff[2])})", "sql": eff[0]}]
            return out
    card = _metric_card(m)
    if re.search(rf"\b{re.escape(bare)}\b", card["formula"]):
        return "cột nằm trong công thức, nên đổi cột làm đổi trực tiếp con số"
    if (m.get("time_column") or "").rsplit(".", 1)[-1] == bare:
        return "cột thời gian của chỉ số, nên đổi cột làm số dịch sang kỳ khác"
    return "cột dùng để nối bảng hoặc lọc phụ trong SQL chuẩn"


RATIO = re.compile(r"\bbang (.+?) chia (?:cho )?(.+)")
DROP = re.compile(r"\b(?:bo|khong dung|khong co|thieu|go) (?:di )?(?:dieu kien|bo loc|loc|filter|cot)\b")


def _period(prev: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str]:
    t = ((prev or {}).get("interpretation") or {}).get("time") or {}
    return (t, f" {t['label']}") if t.get("start") and t.get("end") else (None, " trên toàn bộ dữ liệu")


def _ratio_parts(m: dict[str, Any], t: dict[str, Any] | None) -> tuple[float, float] | None:
    """Chỉ số dạng A / B (SUM(...) / COUNT(...)): chạy riêng tử và mẫu với đúng bộ lọc của chỉ số."""
    import sqlglot
    from sqlglot import exp

    from lvda import db
    from lvda.agent import metric_sql

    try:
        tree = sqlglot.parse_one(m["canonical_sql"], read="postgres")
        sel = tree.selects[0].unalias()
        if not isinstance(sel, exp.Div):
            return None
        out = []
        for part in (sel.this, sel.expression):
            q = tree.copy()
            q.set("expressions", [exp.alias_(part.copy(), "v")])
            sql = metric_sql.build({**m, "canonical_sql": q.sql(dialect="postgres")}, {"time": t} if t else {})[0]
            v = db.run_readonly(sql, max_rows=2)["rows"][0][0]
            out.append(float(v))
        return out[0], out[1]
    except Exception:  # noqa: BLE001
        return None


def _ratio_check(database_id: int, ids: list[str], metrics: dict[str, Any], prev: dict[str, Any] | None,
                 role: str) -> Answer | None:
    """“aov có bằng gmv chia số đơn không”: chạy SQL chuẩn của cả ba chỉ số trên cùng kỳ rồi so, không trả lời theo cảm tính."""
    from lvda.agent.answer import format_value
    from lvda.metrics import run_certified

    if len(ids) < 3 or any(metrics[i]["status"] != "certified" for i in ids[:3]):
        return None
    t, label = _period(prev)
    vals = []
    for i in ids[:3]:
        try:
            r = run_certified(database_id, i, (t or {}).get("start"), (t or {}).get("end"))
        except Exception:  # noqa: BLE001
            return None
        v = (r.get("rows") or [[None]])[0][-1]
        if not isinstance(v, (int, float)):
            return None
        vals.append(float(v))
    tgt, num, den = (metrics[i] for i in ids[:3])
    if not vals[2]:
        return None
    ratio = vals[1] / vals[2]
    gap = abs(ratio - vals[0]) / abs(vals[0]) * 100 if vals[0] else 100.0

    def fv(m, v):
        return format_value(v, m.get("format", "number"), m.get("unit") or "")

    same = gap < 0.5
    gap_s = f"{gap:.1f}".replace(".", ",")
    head = (f"{'Có' if same else 'Không'}, kiểm{label}: {tgt['name_vi'].lower()} là {fv(tgt, vals[0])}, còn {num['name_vi'].lower()} "
            f"chia {den['name_vi'].lower()} là {fv(num, vals[1])} / {fv(den, vals[2])} = {fv(tgt, ratio)}"
            + ("." if same else f" (lệch {gap_s}%)."))
    if not same:
        # tử và mẫu của chính công thức chỉ số đích (cùng bộ lọc): cho biết phải chia cho tập đơn nào thì mới bằng
        parts = _ratio_parts(tgt, t)
        if parts and abs(parts[0] - vals[1]) <= 0.005 * abs(vals[1]) and parts[1]:
            flt = "; ".join(tgt.get("assumptions") or []) or ", ".join(_metric_card(tgt)["filters"])
            head = (f"Có, nếu số đơn đếm cùng tập với {tgt['name_vi'].lower()} ({flt.lower()}): kiểm{label}, "
                    f"{fv(num, vals[1])} / {fv(den, parts[1])} đơn = {fv(tgt, vals[0])}. Chia cho {den['name_vi'].lower()} "
                    f"({fv(den, vals[2])}) thì ra {fv(tgt, ratio)}, lệch {gap_s}%.")
    pts = []
    for m in (tgt, num, den):
        c = _metric_card(m)
        if role == "engineer":
            pts.append(f"{m['name_vi']}: {c['formula']}" + (f", lọc {'; '.join(c['filters'])}" if c["filters"] else ""))
        else:
            pts.append(f"{m['name_vi']}: {(m.get('description') or '').strip().rstrip('.')}")
    if not same:
        fa, fb = set(_metric_card(tgt)["filters"]), set(_metric_card(den)["filters"])
        if fa != fb and role != "engineer":
            pts.insert(0, f"Hai chỉ số đếm trên tập khác nhau: {tgt['name_vi']} {'; '.join(tgt.get('assumptions') or []).lower()}, "
                          f"{den['name_vi']} {(den.get('description') or '').strip().rstrip('.').lower()}")
        elif fa != fb:
            pts.insert(0, f"Hai chỉ số đếm trên tập đơn khác nhau: {tgt['name_vi']} lọc {', '.join(sorted(fa)) or 'không có'}, "
                          f"{den['name_vi']} lọc {', '.join(sorted(fb)) or 'không có'}")
    return {"text": head, "headline": None, "points": pts, "metric_ids": [ids[0], ids[1]], "verdict": "green",
            "assumptions": [f"Ba số đều chạy bằng SQL chuẩn của chỉ số đã chứng nhận{label}"]}


def _without_filter(m: dict[str, Any], bare: str) -> tuple[str, Any, Any] | None:
    """SQL chuẩn bỏ điều kiện trên cột `bare`, và giá trị chỉ số (toàn bộ dữ liệu) khi giữ / khi bỏ điều kiện đó."""
    import sqlglot
    from sqlglot import exp

    from lvda import db

    tree = sqlglot.parse_one(m["canonical_sql"], read="postgres")
    where = tree.find(exp.Where)
    if not where:
        return None
    conds = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
    keep = [c for c in conds if not any(col.name == bare for col in c.find_all(exp.Column))]
    if len(keep) == len(conds):
        return None
    loose = tree.copy()
    if keep:
        new = keep[0]
        for c in keep[1:]:
            new = exp.and_(new, c)
        loose.find(exp.Where).set("this", new.copy())
    else:
        loose.find(exp.Where).pop()
    loose_sql = loose.sql(dialect="postgres", pretty=True)
    try:
        a = db.run_readonly(m["canonical_sql"], max_rows=2)["rows"][0][-1]
        b = db.run_readonly(loose_sql, max_rows=2)["rows"][0][-1]
    except Exception:  # noqa: BLE001
        a = b = None
    return loose_sql, a, b


def _drop_filter(database_id: int, text: str, ids: list[str], metrics: dict[str, Any], prev: dict[str, Any] | None,
                 role: str) -> Answer | None:
    """“bỏ điều kiện này thì kết quả thế nào”: chạy SQL chuẩn có và không có bộ lọc bắt buộc, đưa câu không có bộ lọc qua bộ
    kiểm SQL để báo phán quyết thật, thay vì đọc lại thẻ định nghĩa."""
    from lvda.agent.answer import format_value
    from lvda.catalog import catalog_for
    from lvda.settings import get_settings
    from lvda.verifier import verify

    if not ids:
        return None
    m = metrics[ids[0]]
    filters = m.get("required_filters") or []
    if not filters or not m.get("canonical_sql"):
        return None
    ctx = _ascii(f"{text} {(prev or {}).get('question') or ''}")
    named = [f for f in filters if f["column"].rsplit(".", 1)[-1].lower() in ctx]
    f = (named or (filters if len(filters) == 1 else []) or [None])[0]
    if not f:
        return None
    bare = f["column"].rsplit(".", 1)[-1]
    eff = _without_filter(m, bare)
    if not eff:
        return None
    loose_sql, a, b = eff
    v = verify(loose_sql, catalog_for(database_id), metric=m, settings=get_settings(database_id))
    fmt, unit = m.get("format", "number"), m.get("unit") or ""
    cond = f"{bare} {f.get('op', '=')} {f['value']}"
    word = {"red": "Đỏ", "yellow": "Vàng", "green": "Xanh"}.get(v.get("verdict"), v.get("verdict"))
    cdesc = _d(_desc(database_id), f["column"])
    head = (f"Bỏ bộ lọc bắt buộc {cond} thì {m['name_vi'].lower()} không còn đúng định nghĩa: bộ kiểm SQL đánh {word}"
            + (f". Trên toàn bộ dữ liệu, số đổi từ {format_value(a, fmt, unit)} thành {format_value(b, fmt, unit)}." if
               isinstance(a, (int, float)) and isinstance(b, (int, float)) else "."))
    pts = [f"Cột {bare}: {cdesc.rstrip('.')}" if cdesc else f"Bộ lọc này là điều kiện bắt buộc của {m['name_vi']}"]
    pts += [x.get("message_vi") or x.get("title") for x in v.get("findings") or [] if x.get("severity") in ("high", "medium")][:2]
    out: Answer = {"text": head, "headline": None, "points": [p for p in pts if p], "metric_ids": [m["id"]],
                   "verdict": v.get("verdict") if v.get("verdict") in ("red", "yellow", "green") else None}
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        # hai con số đều từ SQL vừa chạy: ghi kèm để đối chiếu được (DE mở “Số liệu và truy vấn” xem cả hai câu SQL)
        out["evidence"] = [f"Giữ bộ lọc (SQL chuẩn): {format_value(a, fmt, unit)}", f"Bỏ bộ lọc: {format_value(b, fmt, unit)}"]
        if role == "engineer":
            out["queries"] = [{"label": "SQL chuẩn, giữ bộ lọc", "sql": m["canonical_sql"]},
                              {"label": f"Bỏ {cond}", "sql": loose_sql}]
    return out


def metric_def(database_id: int, text: str, prev: dict[str, Any] | None, role: str = "engineer",
               metric_ids: list[str] | None = None) -> Answer:
    """metric_ids: the metrics the caller's understanding read (V1); the synonym dictionary over the text is then not used."""
    from lvda.metrics import list_metrics
    from lvda.rag import cues

    metrics = {m["id"]: m for m in list_metrics(database_id) if m["status"] != "deprecated"}
    strict = cues.structural()  # V1: the understanding's task and metrics decide, no keyword fallback on the text
    if metric_ids is not None:
        named = [i for i in metric_ids if i in metrics]
    else:
        named = [] if strict else _metric_ids(database_id, text, metrics)
    before = _prev_metric_ids(prev, metrics)
    if before and named and not any(metrics[i]["status"] == "certified" for i in named):
        # “khác do phí ship hay do lọc trạng thái”: “phí ship” khớp chỉ số nháp, nhưng câu hỏi vẫn bàn chỉ số của lượt trước
        named = []
    ids = named or before
    a = _ascii(text)
    task = _task(text)  # JEV đủ chắc thì theo việc JEV đọc; không thì các luật từ khóa bên dưới
    compare = task == "def_specific" if task else (not strict and COMPARE.search(a))
    if len(ids) == 1 and before and before[0] != ids[0] and compare:
        ids = [before[0], ids[0]]  # “vậy payment_total khác gì”: so với chỉ số của lượt trước
    if task == "def_ratio" if task else (not strict and RATIO.search(a)):
        ans = _ratio_check(database_id, named, metrics, prev, role)
        if ans:
            return ans
    if task == "def_drop" if task else (not strict and DROP.search(a)):
        ans = _drop_filter(database_id, text, ids, metrics, prev, role)
        if ans:
            return ans
    if ids and (task in ("def_specific", "def_ratio", "def_drop") or (not strict and SPECIFIC.search(a))):
        ans, quotes, _use = _specific(text, [metrics[i] for i in ids[:2]], database_id)
        if ans:
            base = metric_def_card(metrics, ids, role)
            return {**base, "text": ans, "quotes": quotes, "definition_card": base["text"]}
    return metric_def_card(metrics, ids, role)


def metric_def_card(metrics: dict[str, dict[str, Any]], ids: list[str], role: str = "engineer") -> Answer:
    plain = role != "engineer"  # người xem (BA): ý chính bằng lời, không đưa công thức SQL hay tên cột
    if ids and plain:
        ms = [metrics[i] for i in ids[:2]]
        pts = [f"{m['name_vi']}: {(m.get('description') or '').strip().rstrip('.')}" for m in ms if m.get("description")]             if len(ms) == 2 else []
        for m in ms:
            pts += [f"{m['name_vi'] + ': ' if len(ms) == 2 else ''}{x}" for x in m.get("assumptions") or []]
        pts += [f"Đơn vị: {_metric_card(m)['unit']}" for m in ms[:1]]
        m = ms[0]
        head = m["name_vi"] if len(ms) == 1 else f"{ms[0]['name_vi']} và {ms[1]['name_vi']}"
        desc = (m.get("description") or "").strip().rstrip(".") if len(ms) == 1 else "khác nhau ở các điểm dưới đây"
        return {"text": f"{head}: {desc}." if desc else f"{head}.", "headline": None, "points": pts[:6], "metric_ids": ids[:2],
                "suggestions": [f"{x['name_vi']} theo tháng" for x in ms]}
    out = _metric_def_card(metrics, ids)
    if ids:
        out["metric_ids"] = ids[:2]
    return out


def _metric_def_card(metrics: dict[str, dict[str, Any]], ids: list[str]) -> Answer:
    if not ids:
        names = [m["name_vi"] for m in metrics.values() if m["status"] == "certified"][:3]
        return {"text": "Mình không thấy tên chỉ số nào trong câu. Bạn hỏi kèm tên chỉ số, ví dụ “doanh thu gộp tính thế nào”.",
                "headline": None, "suggestions": [f"{n} tính thế nào" for n in names]}
    if len(ids) == 1:
        m, c = metrics[ids[0]], _metric_card(metrics[ids[0]])
        head = f"{m['name_vi']} ({m['id']} v{m.get('current_version') or m.get('version')}, {STATUS_VI.get(m['status'], m['status'])})"
        desc = (m.get("description") or "").strip().rstrip(".")
        return {"text": f"{head}: {desc}." if desc else f"{head}.", "headline": None, "sql": m.get("canonical_sql"),
                "points": [f"Công thức: {c['formula']}", f"Bộ lọc bắt buộc: {'; '.join(c['filters']) or 'không có'}",
                           f"Đơn vị: {c['unit']}", f"Cột thời gian: {c['time']}"],
                "suggestions": [f"{m['name_vi']} theo tháng"]}
    a, b = metrics[ids[0]], metrics[ids[1]]
    ca, cb = _metric_card(a), _metric_card(b)
    pts = []
    if ca["formula"] != cb["formula"]:
        pts.append(f"Công thức: {a['name_vi']} = {ca['formula']}; {b['name_vi']} = {cb['formula']}")
    only_a = [x for x in ca["filters"] if x not in cb["filters"]]
    only_b = [x for x in cb["filters"] if x not in ca["filters"]]
    if only_a or only_b:
        pts.append("Bộ lọc riêng: " + "; ".join(x for x in [f"{a['name_vi']}: {', '.join(only_a)}" if only_a else "",
                                                             f"{b['name_vi']}: {', '.join(only_b)}" if only_b else ""] if x))
    if ca["tables"] != cb["tables"]:
        pts.append(f"Bảng: {a['name_vi']} đọc {', '.join(ca['tables'])}; {b['name_vi']} đọc {', '.join(cb['tables'])}")
    if ca["unit"] != cb["unit"]:
        pts.append(f"Đơn vị: {a['name_vi']} {ca['unit']}, {b['name_vi']} {cb['unit']}")
    if ca["time"] != cb["time"]:
        pts.append(f"Cột thời gian: {a['name_vi']} theo {ca['time']}, {b['name_vi']} theo {cb['time']}")
    lead = (f"{a['name_vi']} và {b['name_vi']} khác nhau ở {len(pts)} điểm." if pts
            else f"{a['name_vi']} và {b['name_vi']} có cùng công thức, bộ lọc và bảng nguồn.")
    return {"text": lead, "headline": None, "points": pts, "suggestions": [f"{a['name_vi']} theo tháng", f"{b['name_vi']} theo tháng"]}


# ================================================================== schema
JOIN = re.compile(r"\b(join|noi|ket noi|lien ket|khoa ngoai|foreign key|quan he)\b")
GRAIN = re.compile(r"\b(grain|khoa chinh|primary key|moi dong|1 dong|mot dong|duy nhat)\b")
LIST_TABLES = re.compile(r"\b(nhung|cac|bao nhieu) bang\b|\bliet ke (cac )?bang\b")


def _relations(cat, tables: list[str]) -> list[str]:
    s = set(tables)
    rels = [r for r in cat.relationships if r["child"] in s or r["parent"] in s]
    if len(s) >= 2:
        both = [r for r in rels if r["child"] in s and r["parent"] in s]
        rels = both or rels
    return [f"{r['keys'][0]} = {r['keys'][1]}" + (" (mỗi đơn nhiều dòng)" if not r.get("unique_when") else
                                                     f" (lấy 1 dòng: {r['unique_when']['column'].rsplit('.', 1)[-1]} = "
                                                     f"{r['unique_when']['value']})") for r in rels[:6]]


def _domain_answer(database_id: int, key: str, reading: dict[str, Any] | None, desc: dict[str, dict[str, Any]]) -> Answer:
    """Một mảng nghiệp vụ gồm những bảng chính nào; nếu khái niệm còn ứng với giá trị của một cột phân loại (kênh Website, Ứng
    dụng, Sàn TMĐT trong bảng đơn chung) thì nói luôn cách lọc."""
    from lvda.rag import concepts

    d = concepts.domains(database_id).get(key) or {}
    label = d.get("label", key)
    tabs = concepts.main_tables(database_id, key, 10)
    pts = [f"{t.split('.', 1)[-1]}: {_d(desc, t)}" if _d(desc, t) else t.split(".", 1)[-1] for t in tabs]
    con = concepts.pick_values(reading)
    sugg = [ASK_TEMPLATES["schema"].format(t.split(".", 1)[-1]) for t in tabs[:2]]
    if con:
        t, c = con["column"].rsplit(".", 1)
        pts.append(f"Số liệu bán hàng của mảng này nằm trong bảng đơn chung, lọc theo cột {c} ({t.split('.', 1)[-1]}) = "
                   + ", ".join(con["values"]))
        sugg.insert(0, f"Doanh thu theo tháng của {', '.join(con['values'])}")
    text = f"Mảng {label} có {len(d.get('tables') or [])} bảng. Các bảng chính:" if tabs else \
        f"Mảng {label} chưa có bảng chính nào (chỉ có bảng trung gian hoặc tổng hợp)."
    return {"text": text, "headline": None, "points": pts, "suggestions": sugg[:3]}


def schema(database_id: int, text: str, perm: dict[str, Any] | None = None, reading: dict[str, Any] | None = None) -> Answer:
    from lvda.catalog import catalog_for

    cat = catalog_for(database_id)
    a = _ascii(text)
    desc = _desc(database_id)
    hide = (perm or {}).get("hide_pii")
    task = _task(text)  # JEV đủ chắc thì theo việc JEV đọc (liệt kê bảng, join, grain); không thì luật từ khóa
    join = task == "join" if task else bool(JOIN.search(a))
    if task == "list_tables" if task else LIST_TABLES.search(a):
        by_schema: dict[str, list[str]] = {}
        for t in sorted(cat.columns, key=lambda n: _order(n, cat)):
            by_schema.setdefault(t.split(".", 1)[0], []).append(t)
        lead = "Warehouse có " + ", ".join(f"{len(v)} bảng ở {k}" for k, v in by_schema.items()) + "."
        first = next(iter(by_schema.values()), [])
        return {"text": lead, "headline": None,
                "points": [f"{t}: {_d(desc, t)}" if _d(desc, t) else t for t in first[:12]]}
    e = entities(database_id, text, perm, reading)
    tables, cols = e["tables"], e["columns"]
    note = ""
    from lvda.rag import concepts

    dom = concepts.pick_domain(reading)
    if dom and not join and (e.get("guessed") or not (tables or cols)):
        # câu nói về một mảng nghiệp vụ (“thương mại điện tử gồm cái gì”), không nêu tên bảng hay cột: JEV chọn mảng trong danh
        # sách khai báo của catalog → mô tả mảng đó, thay vì hỏi lại tên bảng
        return _domain_answer(database_id, dom, reading, desc)
    if e.get("guessed"):
        return _ask_back(e, "join" if join else "schema")
    if e.get("jev") and tables and cols:
        # JEV chọn bảng và cột độc lập: “cột ngày giao nằm ở đâu” hỏi về cột, “bảng đơn hàng có gì” hỏi về bảng
        from lvda.rag import cues
        from lvda.rag.understand import val

        if cues.structural():
            about_col = val(reading, "ref_kind", 0.5) == "column"  # V1: the understanding named a column, not words
        else:
            about_col = bool(re.search(r"\bcot\b", a) and not re.search(r"\bbang\b", a))
        if about_col:
            tables = []
        else:
            cols = []
    if join:
        ts = tables or list(dict.fromkeys(c.rsplit(".", 1)[0] for c in cols))
        rels = _relations(cat, ts)
        if not ts:
            return {"text": "Bạn nêu tên hai bảng cần nối, ví dụ “join fct_orders với fct_payments bằng cột nào”.", "headline": None}
        if not rels:
            return {"text": f"Catalog chưa khai báo quan hệ nào cho {', '.join(ts)}{note}. Không nên tự join khi chưa rõ khóa.",
                    "headline": None}
        return {"text": f"Khóa nối{note}:", "headline": None, "points": rels}
    if cols and not tables:
        if len({c.rsplit(".", 1)[-1] for c in cols}) == 1 and len(cols) > 1:
            name = cols[0].rsplit(".", 1)[-1]
            return {"text": f"Cột {name} có trong {len(cols)} bảng{note}.", "headline": None,
                    "points": [f"{c.rsplit('.', 1)[0]} ({cat.col_type(c)})" for c in cols[:8]]}
        pts = []
        for c in cols[:3]:
            d = _d(desc, c)
            pts.append(f"{c} ({cat.col_type(c)}){': ' + d if d else ''}{', PII' if c in cat.pii else ''}")
        return {"text": f"Cột liên quan{note}:" if len(pts) > 1 else pts[0] + ".", "headline": None,
                "points": pts if len(pts) > 1 else []}
    if not tables:
        return {"text": "Mình không tìm thấy bảng hay cột nào khớp. Bạn nêu tên bảng hoặc cột cụ thể.", "headline": None}
    t = tables[0]
    grain = cat.meta.get("grains", {}).get(t, [])
    kind = "view" if t in cat.view_sql else "bảng"
    shown = [(c, typ) for c, typ in cat.columns[t].items() if not (hide and f"{t}.{c}" in cat.pii)]
    d = _d(desc, t)
    lead = f"{t} ({kind}, {len(shown)} cột){note}" + (f": {d}." if d else ".")
    pts = [f"Grain: mỗi dòng là một {', '.join(grain)}" if grain else "Grain: chưa khai báo"]
    if task == "grain" if task else GRAIN.search(a):
        return {"text": lead, "headline": None, "points": pts}
    pts.append("Cột: " + ", ".join(f"{c} ({typ})" for c, typ in shown[:14]) + (f", … (+{len(shown) - 14})" if len(shown) > 14 else ""))
    pts += [f"Nối: {r}" for r in _relations(cat, [t])[:3]]
    return {"text": lead, "headline": None, "points": pts, "sql": cat.view_sql.get(t)}


# ================================================================== lineage
# so trên chữ có dấu: bỏ dấu thì “được dựng” (nguồn) trùng “được dùng” (hạ nguồn), “đổi” trùng “đối”
IMPACT = re.compile(r"(ảnh hưởng|anh huong|tác động|tac dong|phụ thuộc|phu thuoc|hạ nguồn|ha nguon|downstream|impact|"
                    r"\bđổi\b|\bxóa\b|\bxoá\b|\bsửa\b|dùng ở đâu|được dùng|đang dùng|những (?:bảng|chỉ số) nào dùng|ai dùng|"
                    r"\baffect|\bbreak|used by|depends on it|who uses)")


def lineage(database_id: int, text: str, prev: dict[str, Any] | None, perm: dict[str, Any] | None = None,
            reading: dict[str, Any] | None = None, metric_ids: list[str] | None = None) -> Answer:
    from lvda import explorer
    from lvda.catalog import catalog_for
    from lvda.metrics import list_metrics
    from lvda.rag.replies import sql_facts
    from lvda.rag.understand import val

    cat = catalog_for(database_id)
    e = entities(database_id, text, perm, reading)
    tables, cols = e["tables"], e["columns"]
    if e.get("guessed") or not (tables or cols):
        named = _metric_lineage(database_id, text, metric_ids)  # “gmv đi qua những bảng nào”: nêu tên chỉ số, không nêu bảng
        if named:
            return named
    if e.get("guessed") and prev and prev.get("final_sql"):
        tables, cols = sql_facts(prev["final_sql"])["tables"], []  # “số này đến từ đâu” khi không nêu tên: lineage của câu trước
    elif e.get("guessed"):
        return _ask_back(e, "lineage")
    if not tables and not cols:
        return {"text": "Bạn nêu tên bảng hoặc cột cần truy lineage, ví dụ “cột delivered_at đến từ đâu”.", "headline": None}
    cols = _one_per_name(cols)
    task = _task(text)
    from lvda.rag import cues

    direction = val(reading, "direction") or (task if task in ("upstream", "downstream") else None)
    if direction is None:  # V1 (structural): the understanding set no direction, so the default; no keyword reading
        direction = "upstream" if cues.structural() else ("downstream" if IMPACT.search(text.lower()) else "upstream")
    if direction == "downstream":
        target = cols[0] if cols else tables[0]
        name, col = (target.rsplit(".", 1) if cols else (target, None))
        imp = explorer.impact(database_id, name, col)
        certified = [m for m in imp["metrics"] if m["status"] == "certified"]
        pts: list[str] = []
        queries: list[dict[str, str]] = []
        full = {m["id"]: m for m in list_metrics(database_id)}
        for m in imp["metrics"][:4]:
            # mỗi chỉ số dùng cột này ở đâu: đổi cột trong bộ lọc bắt buộc thì đổi tập dòng được tính, trong công thức thì đổi giá trị
            fm = full.get(m["id"]) or m
            tag = "" if m["status"] == "certified" else f" ({STATUS_VI.get(m['status'], m['status'])})"
            pts.append(f"{m['name_vi']}{tag}: {_column_role(fm, col, queries) if col else 'đọc bảng này'}")
        pts.append(f"Bảng hạ nguồn: {', '.join(t['name'] for t in imp['tables'][:5])}" + (f" (+{imp['tables_total'] - 5})" if imp["tables_total"] > 5 else "")
                   if imp["tables"] else "Không bảng nào ở hạ nguồn")
        if imp["verified_queries"]:
            pts.append(f"{len(imp['verified_queries'])} truy vấn mẫu đã duyệt đọc tới")
        if imp["questions"]:
            pts.append(f"{imp['questions']} câu hỏi đã hỏi trước đây có dùng tới, nên trả lời lại sẽ ra số khác")
        names = ", ".join(m["name_vi"] for m in certified[:3]) + (f" và {len(certified) - 3} chỉ số khác" if len(certified) > 3 else "")
        lead = (f"Đổi {target} ảnh hưởng {len(certified)} chỉ số đã chứng nhận: {names}." if certified
                else f"Đổi {target} không ảnh hưởng chỉ số đã chứng nhận nào.")
        # nhớ chỉ số bị ảnh hưởng: câu tiếp “bỏ điều kiện này thì sao” cần biết đang nói về chỉ số nào
        out: Answer = {"text": lead, "headline": None, "points": pts, "metric_ids": [m["id"] for m in certified][:2]}
        if queries:
            out["queries"] = queries  # các câu SQL đã chạy để đo mức ảnh hưởng (mở “Số liệu và truy vấn”)
        return out
    if cols:
        pts = []
        for c in cols[:3]:
            direct = cat.direct_lineage.get(c, [])
            raw = cat.mart_lineage.get(c, [])
            if not direct and not raw:
                pts.append(f"{c}: cột gốc, không đọc từ cột nào khác")
                continue
            chain = f"{c} ← {', '.join(direct)}"
            if raw and set(raw) != set(direct):
                chain += f" ← … ← {', '.join(raw)}"
            pts.append(chain)
        return {"text": "Lineage (đọc ngược về nguồn):" if len(pts) > 1 else pts[0] + ".", "headline": None,
                "points": pts if len(pts) > 1 else []}
    idx = explorer.index(database_id)
    pts = []
    for t in tables[:3]:
        up, down = sorted(idx.parents.get(t, ())), sorted(idx.children.get(t, ()))
        pts.append(f"{t}: đọc từ {', '.join(up) or 'không bảng nào (bảng nguồn)'}"
                   + (f"; được {len(down)} bảng dùng" if down else ""))
    return {"text": "Lineage theo bảng:" if len(pts) > 1 else pts[0] + ".", "headline": None, "points": pts if len(pts) > 1 else []}


def _metric_lineage(database_id: int, text: str, metric_ids: list[str] | None = None) -> Answer | None:
    """“gmv đi qua những bảng nào”: câu nêu tên chỉ số, không nêu bảng → bảng, phép tính và bộ lọc mà SQL chuẩn của chỉ số
    đọc, rồi lineage của các bảng đó về nguồn."""
    from lvda import explorer
    from lvda.metrics import list_metrics
    from lvda.rag.replies import sql_facts

    from lvda.rag import cues

    metrics = {m["id"]: m for m in list_metrics(database_id) if m["status"] != "deprecated"}
    if metric_ids is None and not cues.structural():
        ids = _metric_ids(database_id, text, metrics)
    else:
        ids = [i for i in metric_ids or [] if i in metrics]  # the metrics the understanding read
    if not ids:
        return None
    m = metrics[ids[0]]
    f = sql_facts(m.get("canonical_sql") or "")
    c = _metric_card(m)
    idx = explorer.index(database_id)
    pts = [f"Phép tính: {c['formula']}"]
    if c["filters"]:
        pts.append(f"Bộ lọc bắt buộc: {'; '.join(c['filters'])}")
    for t in f["tables"][:3]:
        up = sorted(idx.parents.get(t, ()))
        pts.append(f"{t} đọc từ {', '.join(up)}" if up else f"{t}: bảng nguồn")
    return {"text": f"{m['name_vi']} ({m['id']}) đọc {len(f['tables'])} bảng: {', '.join(f['tables'])}.", "headline": None,
            "points": pts, "sql": m.get("canonical_sql"), "metric_ids": [m["id"]]}


DEP_ASK = re.compile(r"\b(con dung|con duoc dung|dung duoc|ngung|deprecated|thay (?:the|bang)|bang nao thay|dung bang nao|"
                     r"phu thuoc|chi so nao|ai dung|nen dung)\b")


def deprecated_table(database_id: int, text: str, prev: dict[str, Any] | None, named: list[str] | None = None) -> Answer | None:
    """Hỏi về bảng đã ngừng dùng (“fct_orders_v1 còn dùng không”, “chỉ số nào còn phụ thuộc vào nó”, “dùng bảng nào thay”):
    trả lời từ catalog, không chạy truy vấn trên bảng cũ."""
    from lvda.catalog import catalog_for
    from lvda.metrics import list_metrics

    cat = catalog_for(database_id)
    if not cat.deprecated:
        return None
    a = _ascii(text)
    task = _task(text)  # hỏi về bảng ngừng dùng (JEV); không chắc thì luật từ khóa
    if not (task == "deprecated" if task else DEP_ASK.search(a)):
        return None
    from lvda.rag import cues

    strict = cues.structural()  # V1: the tables are the understanding's refs; the reply does not depend on wording
    if named is not None:
        named = list(dict.fromkeys(r if r in cat.deprecated else r.rsplit(".", 1)[0] for r in named))
        named = [t for t in named if t in cat.deprecated]
    else:
        named = [t for t in entities(database_id, text)["tables"] if t in cat.deprecated]
    if not named and prev and not strict and re.search(r"\b(no|bang (?:do|nay)|cai (?:do|nay)|thay)\b", a):
        named = [t for t in ((prev.get("answer") or {}).get("tables") or []) if t in cat.deprecated] or \
            [t for t in entities(database_id, prev.get("question") or "")["tables"] if t in cat.deprecated]
    if not named:
        return None
    t = named[0]
    base = re.sub(r"_v\d+$|_(old|legacy|bak|backup)$", "", t)
    repl = base if base != t and base in cat.columns and base not in cat.deprecated else None
    deps = [m["name_vi"] for m in list_metrics(database_id) if m["status"] != "deprecated"
            and re.search(rf"{re.escape(t)}(?!\w)", m.get("canonical_sql") or "")]
    desc = _d(_desc(database_id), t)
    pts = [f"Chỉ số đang đọc bảng này: {', '.join(deps)}" if deps else "Không chỉ số nào đang đọc bảng này"]
    if repl:
        pts.append(f"Bảng thay thế: {repl}")
    if desc:
        pts.append(f"Ghi chú: {desc}")
    if strict:  # one reply that answers every part (still used? by what? replaced by?), whatever the wording
        lead = (f"{t} đã ngừng dùng" + (f", thay bằng {repl}" if repl else "")
                + (f"; còn {len(deps)} chỉ số đọc bảng này: {', '.join(deps)}." if deps else "; không chỉ số nào còn đọc bảng này."))
    elif re.search(r"\b(phu thuoc|chi so nao|ai dung)\b", a):
        lead = f"Còn {len(deps)} chỉ số đọc {t}: {', '.join(deps)}." if deps else f"Không chỉ số nào còn đọc {t}."
    elif re.search(r"\b(thay|bang nao|nen dung)\b", a) and repl:
        lead = f"Dùng {repl} thay cho {t}."
    else:
        lead = f"{t} đã ngừng dùng" + (f", thay bằng {repl}." if repl else ".")
    return {"text": lead, "headline": None, "points": pts, "tables": [t]}  # tables: để câu tiếp “nó” biết là bảng nào


# ================================================================== quality
# dự phòng khi không gọi được JEV/LLM (bình thường loại kiểm lấy từ phiếu hiểu); có cả cách nói tiếng Anh hay gặp
FRESH = re.compile(r"\b(cap nhat|moi nhat|den ngay nao|den ngay bao nhieu|ngay bao nhieu|den khi nao|do moi|freshness|"
                   r"tre bao lau|update[sd]?|latest|last updated|up to date|newest|fresh)\b")
NULLS = re.compile(r"\b(null|nulls|trong|rong|thieu gia tri|missing|khong co gia tri|empty|blank)\b")
DUPS = re.compile(r"\b(trung|duplicates?|unique|duy nhat|bi lap|lap lai|dup|dupes?)\b")


def quality(database_id: int, text: str, perm: dict[str, Any] | None = None, reading: dict[str, Any] | None = None) -> Answer | None:
    """Kiểm tra chất lượng dựng bằng SQL đếm từ tên trong catalog. Câu không nêu tên bảng/cột (thường có điều kiện riêng,
    như “đơn đã giao mà thiếu ngày giao”) trả None để pipeline số liệu viết SQL."""
    from lvda import explorer
    from lvda.catalog import catalog_for
    from lvda.rag import execute
    from lvda.rag.understand import val

    a = _ascii(text)
    cat = catalog_for(database_id)
    task = _task(text)
    from lvda.rag import cues

    check = val(reading, "check") or (task if task in ("fresh", "nulls", "dups") else None)
    rules = check is None and not cues.structural()  # V1: no check in the understanding → None (the SQL step), no keywords
    fresh = check == "fresh" or rules and FRESH.search(a)
    nulls = check == "nulls" or rules and NULLS.search(a)
    dups = check == "dups" or rules and DUPS.search(a)
    if fresh:
        e = entities(database_id, text, perm, reading)
        if e.get("guessed") or not e["tables"]:
            from lvda.profile import data_range

            r = data_range(database_id)
            if not r:
                return {"text": "Warehouse không có cột thời gian nào để tính độ mới.", "headline": None}
            return {"text": f"Dữ liệu từ {r['start']:%d/%m/%Y} đến {r['end']:%d/%m/%Y}.", "headline": None}
        t = e["tables"][0]
        tcols = [c for c in cat.columns[t] if cat.is_time(f"{t}.{c}")]
        if not tcols:
            return {"text": f"{t} không có cột thời gian nào.", "headline": None}
        sql = f"SELECT {', '.join(f'max({_qi(c)})' for c in tcols[:6])} FROM {_qi(t)}"
        res, err = execute.run(sql)
        if err or not res:
            return {"text": f"Không đọc được độ mới của {t}: {err}", "headline": None, "sql": sql}
        pts = [f"{c}: {_when(v)}" for c, v in zip(tcols, res["rows"][0], strict=False) if v is not None]
        return {"text": f"Giá trị mới nhất trong {t}:", "headline": None, "points": pts, "sql": sql}
    e = entities(database_id, text, perm, reading)
    if e.get("guessed"):
        return None
    e["columns"] = _one_per_name(e["columns"])
    if nulls and e["columns"]:
        jobs = {c: f"SELECT count(*), count(*) FILTER (WHERE {_qi(c.rsplit('.', 1)[1])} IS NULL) FROM {_qi(c.rsplit('.', 1)[0])}"
                for c in e["columns"][:3]}
        pts, sqls = [], []
        for c, sql in jobs.items():
            res, err = execute.run(sql)
            sqls.append(sql)
            if err or not res:
                pts.append(f"{c}: không chạy được ({err})")
                continue
            total, nulls = res["rows"][0]
            pts.append(f"{c}: {_int(nulls)}/{_int(total)} dòng trống ({_pct(nulls, total)})")
        return {"text": pts[0] + "." if len(pts) == 1 else "Tỷ lệ trống:", "headline": None,
                "points": pts if len(pts) > 1 else [], "sql": ";\n".join(sqls)}
    if dups:
        if e["columns"]:
            c = e["columns"][0]
            t, col = c.rsplit(".", 1)
            sql = f"SELECT count({_qi(col)}), count(DISTINCT {_qi(col)}) FROM {_qi(t)}"
            res, err = execute.run(sql)
            if err or not res:
                return {"text": f"Không chạy được kiểm tra trùng cho {c}: {err}", "headline": None, "sql": sql}
            n, d = res["rows"][0]
            if n == d:
                return {"text": f"{c} không trùng: {_int(n)} giá trị khác rỗng, đều khác nhau.", "headline": None, "sql": sql}
            return {"text": f"{c} có trùng: {_int(n)} giá trị nhưng chỉ {_int(d)} khác nhau ({_int(n - d)} dòng lặp).",
                    "headline": None, "sql": sql}
        if e["tables"]:
            t = e["tables"][0]
            k = explorer._key_check(cat, t)
            if not k:
                return {"text": f"{t} chưa khai báo grain nên không kiểm được trùng theo khóa. Bạn nêu tên cột cần kiểm.",
                        "headline": None}
            keys = ", ".join(k["keys"])
            if k["unique"]:
                return {"text": f"{t} không trùng theo grain ({keys}): {_int(k['rows'])} dòng.", "headline": None}
            return {"text": f"{t} có trùng theo grain ({keys}): {_int(k['rows'])} dòng nhưng {_int(k['distinct'])} khóa khác nhau.",
                    "headline": None}
    return None


# ================================================================== sql
WRITE_SQL = re.compile(r"\b(viet|tao|sinh|cho (toi|minh|xin)|lam)\b.*\b(sql|query|truy van)\b")
VERDICT_VI = {"green": "Xanh", "yellow": "Vàng", "red": "Đỏ", "blocked": "bị chặn"}


def sql(database_id: int, text: str, prev: dict[str, Any] | None, task: str | None = None) -> Answer | None:
    """Nhờ viết SQL → None (pipeline số liệu viết và kiểm). Hỏi về SQL vừa chạy → SQL và kết quả kiểm của câu trước.
    task: write_sql | prev_sql đã đọc sẵn (V1)."""
    from lvda.rag import cues
    from lvda.rag.replies import sql_facts

    task = task or _task(text)  # nhờ viết SQL mới hay hỏi SQL vừa chạy (JEV); không chắc thì luật từ khóa
    if task in ("write_sql", "prev_sql"):
        write = task == "write_sql"
    elif cues.structural():
        write = not (prev and prev.get("final_sql"))  # V1 without a task: no keyword reading of the verb
    else:
        write = bool(WRITE_SQL.search(_ascii(text)))
    if write:
        return None
    if prev and prev.get("final_sql"):
        f = sql_facts(prev["final_sql"])
        v = VERDICT_VI.get(prev.get("final_verdict") or "", "chưa kiểm")
        pts = [f"Phép tính: {'; '.join(f['measures'])}" if f["measures"] else "",
               f"Lọc: {'; '.join(f['where'])}" if f["where"] else "Không có điều kiện lọc",
               f"Bảng: {', '.join(f['tables'])}" if f["tables"] else ""]
        return {"text": f"SQL của câu trước, kết quả kiểm: {v}. Muốn so với SQL khác (ví dụ của dashboard) thì dán câu đó vào "
                        "ô hỏi, mình kiểm theo cùng bộ luật.", "headline": None, "sql": prev["final_sql"],
                "based_on": prev.get("question"), "points": [p for p in pts if p]}
    return {"text": "Dán câu SQL vào ô hỏi (bắt đầu bằng SELECT hoặc WITH), mình kiểm theo 12 luật và chạy thử.", "headline": None}
