"""M2 Định tuyến ý định và M3 Khớp chỉ số chuẩn + M3.5 Metric Skills (nạp 3 tầng).

M2: luật tiếng Việt + lexicon_hits chạy trước; chưa rõ thì DecisionPort.classify với 5 nhãn đóng, ngưỡng ba vùng.
M3: top-5 ứng viên (Aho-Corasick + reranker trên tầng 1 của skill) → DecisionPort.choose (có "không cái nào") → vùng cao
    thì nạp tầng 2 (định nghĩa), điền tham số trong allowlist và biên dịch SQL tất định (0 gọi LLM); còn lại sang RAG.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from lvda import config
from lvda.agent import metric_sql
from lvda.agent.nlu import DIMENSIONS
from lvda.rag import decision

INTENTS = {
    "metric": "hỏi một con số/chỉ số kinh doanh đã có định nghĩa (doanh thu, số đơn, điểm đánh giá…), có thể kèm kỳ, chiều chia",
    "adhoc": "hỏi số liệu cần điều kiện hoặc cách tính chưa có trong định nghĩa chỉ số (ngưỡng, lọc đặc biệt, kết hợp nhiều bảng)",
    "definition": "hỏi định nghĩa, cách tính, nguồn gốc, bảng/cột nào chứa dữ liệu (metadata)",
    "sql": "dán một câu SQL để kiểm",
    # "ngoài phạm vi" chỉ là câu không hỏi về dữ liệu. Bước này không thấy schema nên không đoán được warehouse có dữ liệu
    # gì (liệt kê “chi phí, lợi nhuận” ở đây từng làm “chi phí vận chuyển” bị từ chối dù có cột freight_value): câu hỏi về
    # dữ liệu mà warehouse không có do M10 kết luận trên schema thật (luật 11, nói rõ thiếu gì)
    "out_of_scope": "không phải câu hỏi về dữ liệu (chào hỏi, kiến thức chung, nhờ làm việc khác)",
}
INTENTS_CUSTOM = INTENTS
# Cột lọc được phép cho đường chỉ số chuẩn → biểu thức trong SQL chuẩn (alias o/i/p/s của bộ biên dịch)
FILTER_ALLOWLIST = {
    "mart.fct_orders.customer_state": "o.customer_state", "mart.dim_customers.state": "o.customer_state",
    "mart.fct_orders.customer_city": "o.customer_city", "mart.dim_customers.city": "o.customer_city",
    "mart.dim_sellers.state": "s.state", "mart.fct_payments.payment_type": "p.payment_type",
    "mart.fct_order_items.category": "i.category",
}
COND = __import__("re").compile(r"(?<![a-z])(tren|duoi|nhieu hon|it hon|it nhat|toi thieu|toi da|lon hon|nho hon|>=|<=|>|<)\s*\d+"
                                r"(?!\s*(?:ngay|tuan|thang|quy|nam)\b)")
SKILLS_DIR = config.BASE_DIR / "metrics" / "skills"


# ------------------------------------------------------------------ M2
def is_custom(st: dict[str, Any]) -> bool:
    """Warehouse không phải Olist mẫu: không dùng từ điển, khoảng năm và bộ biên dịch chiều riêng của Olist."""
    from lvda.catalog import is_catalog_only

    dbid = (st.get("ctx") or {}).get("database_id")
    return dbid is not None and is_catalog_only(dbid)


def _years_outside_data(st: dict[str, Any]) -> str | None:
    """Năm nêu trong câu nằm ngoài khoảng dữ liệu thật (đọc từ warehouse, không viết cứng): lý do từ chối, không thì None."""
    from lvda.profile import data_range, range_label

    dbid = (st.get("ctx") or {}).get("database_id")
    years = {int(y) for y in re.findall(r"\b((?:19|20)\d\d)\b", st.get("question_ascii") or "")}
    if dbid is None or not years:
        return None
    r = data_range(dbid)
    if not r:
        return None
    out = sorted(y for y in years if y < r["start"].year or y > r["end"].year)
    return f"Dữ liệu chỉ có từ {range_label(r)}, không có năm {', '.join(map(str, out))}." if out else None


def route(st: dict[str, Any]) -> dict[str, Any]:
    a, hits = st["question_ascii"], st["lexicon_hits"]
    types = {h["type"] for h in hits}
    metric_hits = [h for h in hits if h["type"] == "metric"]
    custom = is_custom(st)
    # Không còn danh sách chủ đề cấm (“chi phí”, “lợi nhuận”…): nó chặn cả “chi phí vận chuyển” là dữ liệu có thật. Chủ đề
    # không có dữ liệu do M10 kết luận trên schema thật (luật 11: answerable=false, nói rõ thiếu gì). Chỉ còn kiểm năm hỏi có
    # nằm ngoài khoảng dữ liệu thật của warehouse không
    reason = _years_outside_data(st)
    rule: str | None = None
    if reason:
        rule = "out_of_scope"
    elif "meta" in types and not st["time_ctx"].get("main") and not any(h["type"] == "dimension" for h in hits):
        rule = "definition"
    elif st.get("threshold") or COND.search(a.replace(" ngay qua", "")):
        rule = "adhoc"  # điều kiện so sánh mà định nghĩa chỉ số không diễn tả được
    elif metric_hits or st["followup"].get("inherit", {}).get("metric_id"):
        rule = "metric"
    if rule:
        return {"intent": rule, "p": 1.0, "zone": "high", "adapter": "rules", "reason": reason}
    # luật chưa đủ rõ: DecisionPort phân loại
    hint = ", ".join(sorted(types)) or "không có thuật ngữ nào khớp từ điển"
    d = decision.classify(st["rewritten_question"], INTENTS_CUSTOM if custom else INTENTS, hint)
    intent = d.choice or "out_of_scope"
    if d.zone == "low" and intent != "out_of_scope":
        intent = "adhoc"  # không chắc: cho đi đường RAG, bộ kiểm M11 vẫn chặn
    return {"intent": intent, "p": d.p, "zone": d.zone, "adapter": d.adapter, "tokens": d.tokens, "cost_usd": d.cost_usd,
            "reason": None if intent != "out_of_scope" else ("Câu này không phải câu hỏi về dữ liệu." if custom else "Câu hỏi nằm ngoài dữ liệu của warehouse.")}


# ------------------------------------------------------------------ M3.5 Metric Skills
def skill_tier1(m: dict[str, Any]) -> str:
    return f"{m['name_vi']}: {m.get('description', '')} (tên khác: {', '.join(m.get('synonyms', [])[:6])})"


def skill_tier2(m: dict[str, Any]) -> dict[str, Any]:
    dims = [d for d in DIMENSIONS if metric_sql.supports(m, d)]
    body = ""
    md = SKILLS_DIR / m["id"] / "METRIC.md"
    if md.exists():
        body = md.read_text(encoding="utf-8").split("---", 2)[-1].strip()
    return {"canonical_sql": m["canonical_sql"], "required_filters": m.get("required_filters", []), "time_column": m["time_column"],
            "grain": m.get("grain"), "allowed_dimensions": dims, "allowed_filters": sorted(set(FILTER_ALLOWLIST)), "body": body,
            "assumptions": m.get("assumptions", [])}


def skill_tier3(metric_id: str) -> dict[str, Any]:
    f = SKILLS_DIR / metric_id / "examples.yaml"
    return yaml.safe_load(f.read_text(encoding="utf-8")) or {} if f.exists() else {}


def export_skills(metrics: list[dict[str, Any]], out: Path = SKILLS_DIR) -> int:
    """Xuất sổ chỉ số thành thư mục skill: METRIC.md (tầng 1+2), definition.yaml (tầng 2), examples.yaml (tầng 3)."""
    n = 0
    for m in metrics:
        d = out / m["id"]
        d.mkdir(parents=True, exist_ok=True)
        front = {"name": m["name_vi"], "description": m.get("description", ""), "aliases": m.get("synonyms", []),
                 "status": m["status"], "version": m.get("version", 1)}
        (d / "METRIC.md").write_text("---\n" + yaml.safe_dump(front, allow_unicode=True, sort_keys=False) + "---\n\n"
                                     + f"# {m['name_vi']}\n\n{m.get('description', '')}\n\n"
                                     + "".join(f"- {a}\n" for a in m.get("assumptions", [])), encoding="utf-8")
        definition = {k: m.get(k) for k in ("id", "unit", "format", "grain", "entity_key", "time_column", "canonical_sql", "required_filters")}
        definition["allowed_dimensions"] = [x for x in DIMENSIONS if metric_sql.supports(m, x)]
        (d / "definition.yaml").write_text(yaml.safe_dump(definition, allow_unicode=True, sort_keys=False), encoding="utf-8")
        if not (d / "examples.yaml").exists():
            ex = {"examples": [{"question": f"{m['name_vi']} năm 2017", "params": {"time": "năm 2017"}},
                               {"question": f"{m['name_vi']} theo tháng năm 2018", "params": {"time": "năm 2018", "dimension": "month"}}]}
            (d / "examples.yaml").write_text(yaml.safe_dump(ex, allow_unicode=True, sort_keys=False), encoding="utf-8")
        n += 1
    return n


# ------------------------------------------------------------------ M3
def resolve_metric(st: dict[str, Any], metrics: list[dict[str, Any]], forced_id: str | None = None,
                   reading: dict[str, Any] | None = None) -> dict[str, Any]:
    from lvda.rag import understand

    by_id = {m["id"]: m for m in metrics if m.get("status") != "deprecated"}
    jm = understand.val(reading, "metric")
    jm = jm if jm in by_id else None
    hits = st["lexicon_hits"]
    entity_spans = {h["start"] for h in hits if h["type"] == "entity"}
    lex = [h for h in hits if h["type"] == "metric" and h["id"] in by_id]
    # cụm vừa là tên chỉ số vừa là thực thể ("người bán") chỉ coi là chỉ số khi không còn chỉ số nào khác
    strong = [h for h in lex if h["start"] not in entity_spans] or lex
    prior = {}
    for h in strong:
        prior[h["id"]] = max(prior.get(h["id"], 0), 2.5 + 0.08 * (h["end"] - h["start"]))
    inherit = st["followup"].get("inherit") or {}
    if forced_id and forced_id in by_id:
        chosen, p, zone, adapter, ranked = forced_id, 1.0, "high", "user", []
    elif not strong and inherit.get("metric_id") in by_id:
        chosen, p, zone, adapter, ranked = inherit["metric_id"], 1.0, "high", "turn_memory", []
    elif jm and (not strong or jm in prior):
        # phiếu hiểu đã chọn chỉ số (JEV đọc cả sổ chỉ số) và từ điển không nói khác: dùng luôn, khỏi rerank + hỏi JEV lần hai
        # phiếu hiểu (JEV, đọc cả sổ chỉ số) chắc chắn chỉ số nào: khỏi rerank trên top-5
        f = reading["fields"]["metric"]  # type: ignore[index]
        chosen, p, zone, adapter, ranked = jm, f["p"], "high", "jev-reading", f["ranked"]
    elif not strong and understand.is_none(reading, "metric"):
        return {"metric_id": None, "p": reading["fields"]["metric"]["p"], "zone": "low", "adapter": "jev-reading",  # type: ignore[index]
                "ranked": [], "alternatives": [], "route": "rag", "why": "phiếu hiểu: không chỉ số nào khớp"}
    else:
        # M3.1 top-5: ứng viên từ điển (Aho-Corasick) + tìm lai trên thẻ chỉ số (tầng 1), rồi mới rerank
        top5 = list(dict.fromkeys([h["id"] for h in strong] + _metric_search(st, set(by_id))))[:5]
        # thẻ chỉ số cắt ngắn trước khi rerank: cross-encoder trên CPU tốn theo độ dài (thẻ đủ dài mất 3–9 s)
        options = {i: skill_tier1(by_id[i])[:220] for i in top5} or {m["id"]: skill_tier1(m)[:220] for m in by_id.values()}
        d = decision.choose(st["rewritten_question"], options, allow_none=True, prior=prior)
        chosen, p, zone, adapter, ranked = d.choice, d.p, d.zone, d.adapter, d.ranked
        if strong and chosen not in prior:
            chosen = max(prior, key=prior.get)
            zone, p = "mid", max(p, config.TAU_LOW)
    alternatives = []
    if strong:
        longest = max(strong, key=lambda h: h["end"] - h["start"])
        alternatives = [{"id": m["id"], "name_vi": m["name_vi"], "status": m["status"]} for mid in {h["id"] for h in strong if h["span"] == longest["span"]}
                        if mid != chosen for m in [by_id[mid]]]
    out = {"metric_id": chosen, "p": p, "zone": zone, "adapter": adapter, "ranked": ranked[:5], "alternatives": alternatives}
    if chosen is None or zone == "low":
        return out | {"route": "rag", "why": "không có chỉ số đủ gần"}
    m = by_id[chosen]
    meas = understand.val(reading, "measure")
    if not fits_measure(meas, m.get("format")):
        # “chi phí vận chuyển” (tiền) mà chỉ số gần nhất là “tỉ lệ phí vận chuyển” (%): khác loại đo, trả chỉ số đó là trả lời
        # câu khác. Để M10 viết SQL trên cột thật (freight_value)
        return out | {"route": "rag", "why": f"chỉ số gần nhất ({m['name_vi']}) đo khác loại với câu hỏi"}
    if zone == "mid" and not prior.get(chosen):
        opts = [by_id[i]["name_vi"] for i, _ in ranked[:3] if i in by_id and fits_measure(meas, by_id[i].get("format"))]
        if len(opts) < 2:
            return out | {"route": "rag", "why": "chưa chắc chỉ số nào và không đủ chỉ số cùng loại đo để hỏi lại"}
        return out | {"route": "clarify", "why": "chưa chắc chỉ số nào", "options": opts}
    tier2 = skill_tier2(m)
    # điền tham số: kỳ từ M0.3, chiều và bộ lọc phải nằm trong allowlist
    # chiều chia: JEV đọc (đủ chắc, kể cả “không chia”); không chắc thì từ điển cụm chữ (“theo bang”) làm dự phòng
    jf = ((reading or {}).get("fields") or {}).get("dimension")
    if jf and jf["p"] >= config.TAU_HIGH and (jf["value"] == understand.NONE or jf["value"] in tier2["allowed_dimensions"]):
        said = None if jf["value"] == understand.NONE else jf["value"]
    else:
        said = next((h["id"] for h in hits if h["type"] == "dimension"), None)
    dim = said or inherit.get("dimension") \
        or ("month" if (st["time_ctx"].get("main") or {}).get("split") == "month" else None)  # "3 tháng gần nhất, từng tháng"
    dim_note = None
    if not dim:
        # từ điển không thấy chiều nào ("tháng nào nhiều nhất", "theo từng miền") nhưng phiếu hiểu nói câu hỏi cần chia nhóm:
        # lấy chiều theo phiếu; không có chiều hợp thì để M10 viết SQL, không trả một con số tổng cho câu hỏi chia nhóm
        dim, dim_note, why = dim_from_reading(reading, tier2["allowed_dimensions"])
        if why:
            return out | {"route": "rag", "why": why}
    if dim and dim != "month" and is_custom(st):
        return out | {"route": "rag", "why": "chia theo chiều trên warehouse này cần viết SQL riêng"}
    if dim and dim not in tier2["allowed_dimensions"]:
        return out | {"route": "rag", "why": f"chiều {dim} không thuộc allowlist của chỉ số"}
    time_main = st["time_ctx"].get("main") or inherit.get("time")
    top = None
    from lvda.rag import cues

    ask = cues.get(st.get("question_raw") or "", "ask")  # xếp cao hay thấp nhất: JEV; không chắc thì từ điển (“top”, “ít nhất”)
    if ask is not None:
        agg = ["top"] if ask == "top" else ["bottom"] if ask == "bottom" else []
    else:
        agg = [h["id"] for h in hits if h["type"] == "agg"]
    if dim and dim != "month" and ("top" in agg or "bottom" in agg):
        import re

        n = re.search(r"top\s*(\d{1,2})", st["question_ascii"])  # số N là tách số, không phải hiểu nghĩa
        top = {"n": int(n.group(1)) if n else 5, "order": "asc" if "bottom" in agg else "desc"}
    return out | {"route": "compile", "metric": m, "tier2": tier2, "dim_note": dim_note,
                  "slots": {"metric_id": chosen, "time": time_main, "compare": st["time_ctx"].get("compare"), "dimension": dim,
                            "top": top}}


MEASURE_FORMATS = {"money": {"currency", "number"}, "count": {"integer", "number"}, "quantity": {"integer", "number"}}


def fits_measure(measure: str | None, fmt: str | None) -> bool:
    """Câu hỏi đo tiền/số đếm (phiếu hiểu đủ chắc) mà chỉ số là tỉ lệ, điểm, số ngày thì không khớp. Không rõ thì coi là khớp."""
    allowed = MEASURE_FORMATS.get(measure or "")
    return allowed is None or not fmt or fmt in allowed


GROUP_SHAPES = ("rank", "breakdown", "trend")
ENTITY_DIMS = {"region": "customer_state"}  # khu vực của doanh số: nơi khách mua (bang người bán chỉ khi câu nói rõ)
ENTITY_VI = {"region": "khu vực", "product": "sản phẩm", "customer": "khách hàng", "seller": "người bán"}


def dim_from_reading(reading: dict[str, Any] | None, allowed: list[str]) -> tuple[str | None, str | None, str | None]:
    """(chiều, giả định cần nói, lý do chuyển M10). Phiếu nói câu hỏi xếp hạng/chia nhóm/diễn biến:
    - không theo đối tượng nào ("tháng nào cao nhất") → theo tháng;
    - theo khu vực → bang của khách;
    - theo đối tượng chỉ số không có chiều tương ứng (sản phẩm: danh mục là mức khác) → M10 viết SQL."""
    from lvda.rag import understand

    shape = understand.val(reading, "shape", 0.6)
    if shape not in GROUP_SHAPES:
        return None, None, None
    ent = understand.val(reading, "entity", 0.6) or "none"
    if ent == "none":
        if shape in ("rank", "trend") and "month" in allowed:
            return "month", None, None
        return None, None, "câu hỏi cần chia nhóm mà phiếu hiểu không nói theo gì"
    d = ENTITY_DIMS.get(ent)
    if d and d in allowed:
        return d, "Khu vực được hiểu là bang của khách hàng", None
    return None, None, f"câu hỏi chia theo {ENTITY_VI.get(ent, ent)}, chỉ số chưa có chiều này"


def _metric_search(st: dict[str, Any], ids: set[str]) -> list[str]:
    from lvda.rag.retrieve import fuse, search_index

    dbid = st.get("ctx", {}).get("database_id")
    if dbid is None:
        return []
    rows = search_index(dbid, "metric", "vector", st["question_ascii"], st.get("qvec"), {}, None, k=5) +         search_index(dbid, "metric", "keyword", st["question_ascii"], None, {}, None, k=5)
    return [c["key"] for c in fuse(rows).get("metric", []) if c["key"] in ids]


def compile_sql(metric: dict[str, Any], slots: dict[str, Any], filters: list[dict[str, Any]],
                time_override: dict[str, Any] | None = None) -> tuple[str, list[str]]:
    """Biên dịch tất định từ định nghĩa + tham số. Trả (sql, các bộ lọc thêm)."""
    extra = []
    for f in filters:
        expr = FILTER_ALLOWLIST.get(f["column"])
        if expr:
            extra.append(f"{expr} = '{str(f['value']).replace(chr(39), chr(39) * 2)}'")
    interp = {"time": time_override if time_override is not None else slots.get("time"), "dimension": slots.get("dimension"),
              "top": slots.get("top")}
    sql, _ = metric_sql.build(metric, interp, wrong=False, extra_filters=extra)
    return sql, extra
