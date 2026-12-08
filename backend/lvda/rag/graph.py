"""LangGraph ask_graph (mục 3, 9): M0 → M1 → M2 → M3 → (chỉ số: thẳng tới M11 | ad-hoc: subgraph truy xuất) → M11 → M12 → M13 → M14.

- Giai đoạn 1 song song bằng Send: 5 index × 2 đường (FTS/trigram, vector) của M5 cùng M9a.
- Giai đoạn 2 song song sau M6: M7, M8, M9b; M10 chờ cả ba.
- M11 có cạnh điều kiện: sửa bằng luật / truy xuất sửa (quay về M6) / sửa bằng model; quá 2 vòng vẫn Đỏ thì giữ lại.
- Checkpointer Postgres theo thread_id: trạng thái lượt trước cấp turn_memory cho M0.5 (câu hỏi nối tiếp).
- Mọi rẽ nhánh chỉ dựa trên intent, vùng tin cậy của DecisionPort và phán quyết của bộ kiểm.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from lvda import config, db
from lvda.agent import mock_llm
from lvda.agent.nlu import DIMENSIONS
from lvda.catalog import catalog_for
from lvda.metrics import list_metrics
from lvda.rag import execute, feedback, m0, m1_cache, onnx_models, plan, retrieve
from lvda.rag.gateway import GatewayUnavailable
from lvda.rag.generate import classify_findings, generate
from lvda.rag.index import ensure_index
from lvda.rag.m2_m3 import compile_sql, resolve_metric, route
from lvda.settings import get_settings
from lvda.verifier import verify

log = logging.getLogger("lvda.rag.graph")


def _acc(old: list | None, new: list | dict | None) -> list:
    """Reducer nối danh sách; {"__reset__": True} xóa (đầu mỗi lượt, vì checkpoint giữ trạng thái lượt trước)."""
    if isinstance(new, dict) and new.get("__reset__"):
        return []
    return (old or []) + (new or [])


class AskState(TypedDict, total=False):
    ctx: dict[str, Any]
    question_raw: str
    question_norm: str
    question_ascii: str
    rewritten_question: str
    canonical: str
    turn_memory: dict[str, Any]
    followup: dict[str, Any]
    flags: list[str]
    time_ctx: dict[str, Any]
    lexicon_hits: list[dict[str, Any]]
    value_mentions: list[dict[str, Any]]
    threshold: dict[str, Any] | None
    qvec: list[float] | None
    cache: dict[str, Any]
    intent: dict[str, Any]
    metric_match: dict[str, Any]
    raw_hits: Annotated[list, _acc]
    exemplar_cands: Annotated[list, _acc]
    domains: dict[str, Any]
    candidates: dict[str, Any]
    retrieved: dict[str, Any]
    schema_slice: dict[str, Any]
    join_plan: dict[str, Any]
    values: dict[str, Any]
    exemplars: list[dict[str, Any]]
    metric_context: str
    sql: str
    sql_source: str
    sql_notes: list[str]
    extra_filters: list[str]
    repair: dict[str, Any] | None
    rounds: int
    attempts: Annotated[list, _acc]
    verdict: dict[str, Any]
    result: dict[str, Any] | None
    reference: dict[str, Any] | None
    exec_info: dict[str, Any]
    outcome: dict[str, Any]
    trace: Annotated[list, _acc]


def _step(name: str, t0: float, **detail) -> dict[str, Any]:
    return {"step": name, "ms": round((time.perf_counter() - t0) * 1000, 1), **detail}


def _metrics(st: AskState) -> dict[str, dict]:
    return {m["id"]: m for m in list_metrics(st["ctx"]["database_id"])}


# ================================================================== M0, M1
def n_m0(st: AskState) -> dict:
    t0 = time.perf_counter()
    a = m0.analyze(st["ctx"]["database_id"], st["question_raw"], st.get("turn_memory") or None)
    qvec = onnx_models.embed_one(a["rewritten_question"])
    return {**a, "qvec": qvec,
            "trace": [_step("M0 chuẩn hóa & phân tích", t0, kind="tool",
                            lexicon=[f"{h['type']}:{h.get('id') or h.get('value')}" for h in a["lexicon_hits"]][:12],
                            time=(a["time_ctx"].get("main") or {}).get("label"), compare=(a["time_ctx"].get("compare") or {}).get("label"),
                            values=[f"{v['span']}→{v.get('value')}" for v in a["value_mentions"]][:8],
                            followup=a["followup"]["mode"], rewritten=a["rewritten_question"], canonical=a["canonical"], flags=a["flags"],
                            embedded=qvec is not None, **({"llm": a["followup"]["llm"]} if a["followup"].get("llm") else {}))]}


def n_m1(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    if ctx.get("no_cache") or ctx.get("metric_id"):
        return {"cache": {"hit": None, "skipped": True}, "trace": [_step("M1 cache", t0, kind="cache", skipped=True)]}
    vers = m1_cache.versions(ctx["database_id"])
    # vector cache nhúng trên bản không dấu: BGE-M3 nhạy với dấu, còn cache phải coi "doanh thu gộp" = "doanh thu gop"
    cvec = onnx_models.embed_one(st["canonical"])
    lk = m1_cache.lookup(ctx["database_id"], st["canonical"], cvec, vers, ctx["perm_group"])
    cache = {"key": lk["key"], "versions": vers, "hit": lk["hit"], "tier": lk["tier"], "cvec": cvec}
    detail: dict[str, Any] = {"tier": lk["tier"] or "miss", "candidates": lk.get("semantic_candidates", [])}
    if not lk["hit"] and lk.get("_semantic_rows"):
        # M1.3 chữ ký tham số tạm tính từ M0 (chỉ số theo từ điển, kỳ, chiều, giá trị)
        hits = st["lexicon_hits"]
        sig = m1_cache.signature({"metric_id": next((h["id"] for h in hits if h["type"] == "metric"), None),
                                  "time": st["time_ctx"].get("main"), "compare": st["time_ctx"].get("compare"),
                                  "dimension": next((h["id"] for h in hits if h["type"] == "dimension"), None),
                                  "filters": [{"column": c, "value": v["value"]} for v in st["value_mentions"] if not v["pii"] for c in v["columns"][:1]]})
        run, conf = m1_cache.confirm_semantic(lk["_semantic_rows"], st["canonical"], sig)
        if run:
            cache.update(hit=run, tier="semantic")
            detail.update(tier="semantic", confirmed=conf)
    return {"cache": cache, "trace": [_step("M1 cache 2 tầng", t0, kind="cache", **detail)]}


def after_m1(st: AskState) -> str:
    if st["cache"].get("hit"):
        return "cached"
    if "followup_ambiguous" in st.get("flags", []) and st["followup"]["mode"] != "slot_delta" and \
            not any(h["type"] == "metric" for h in st["lexicon_hits"]):
        return "clarify_followup"
    return "m2"


def n_cached(st: AskState) -> dict:
    hit = st["cache"]["hit"]
    if "negative" in hit:
        return {"outcome": {"status": "refused", "answer": hit["negative"], "from_cache": "negative"}}
    return {"outcome": {"status": hit["status"], "cached_run": hit, "from_cache": st["cache"]["tier"]}}


def n_clarify_followup(st: AskState) -> dict:
    return {"outcome": {"status": "refused", "clarify": True, "answer": {
        "text": "Mình chưa rõ câu này nối tiếp câu hỏi nào. Bạn hỏi lại đầy đủ giúp mình (ví dụ: “doanh thu gộp ở RJ tháng 3/2018”).",
        "headline": None}}}


# ================================================================== M2, M3
def n_m2(st: AskState) -> dict:
    t0 = time.perf_counter()
    if st["ctx"].get("metric_id"):
        r = {"intent": "metric", "p": 1.0, "zone": "high", "adapter": "user"}
    else:
        r = route(st)
    return {"intent": r, "trace": [_step("M2 định tuyến ý định", t0, kind="llm" if r["adapter"].startswith("llm") else "tool",
                                         intent=r["intent"], p=r["p"], zone=r["zone"], adapter=r["adapter"],
                                         tokens=r.get("tokens", 0), cost_usd=r.get("cost_usd", 0))]}


def after_m2(st: AskState) -> str:
    i = st["intent"]["intent"]
    return {"out_of_scope": "refuse", "definition": "definition", "sql": "refuse"}.get(i, "m3")


def n_refuse(st: AskState) -> dict:
    ms = [m["name_vi"] for m in _metrics(st).values() if m["status"] == "certified"][:3]
    lead = st["intent"].get("reason") or "Mình chưa tìm thấy chỉ số hay bảng nào khớp với câu hỏi."
    return {"outcome": {"status": "refused", "negative_cache": True,
                        "answer": {"text": f"{lead} Mình không viết SQL để tránh đoán sai. Thử hỏi về: {', '.join(ms)}.", "headline": None}}}


def n_definition(st: AskState) -> dict:
    """Hỏi định nghĩa/metadata: chỉ số → định nghĩa chuẩn; bảng/cột → trả lời từ chỉ mục M4/M5 (RAG trên metadata)."""
    t0 = time.perf_counter()
    ctx = st["ctx"]
    metrics = _metrics(st)
    hit = next((h["id"] for h in st["lexicon_hits"] if h["type"] == "metric" and h["id"] in metrics), None)
    if hit:
        m = metrics[hit]
        v = verify(m["canonical_sql"], catalog_for(ctx["database_id"]), m, ctx["settings"])
        return {"metric_match": {"metric_id": hit, "metric": m}, "sql": m["canonical_sql"],
                "attempts": [{"no": 0, "sql": m["canonical_sql"], "source": "metric", "verdict": v["verdict"], "verification": v,
                              "notes": ["Định nghĩa chuẩn của chỉ số"], "latency_ms": v["elapsed_ms"]}],
                "outcome": {"status": "definition", "answer": {"text": f"{m['name_vi']}: {m['description']}", "headline": None}},
                "trace": [_step("M3 định nghĩa chỉ số", t0, kind="tool", metric=hit)]}
    res = []
    for kind in ("table", "column"):
        for mode in ("keyword", "vector"):
            res += retrieve.search_index(ctx["database_id"], kind, mode, st["question_ascii"], st.get("qvec"),
                                         ctx["perm"], None, k=6)
    fused = retrieve.fuse(res)
    tables = [c for c in fused.get("table", [])][:3]
    cols = [c for c in fused.get("column", [])][:5]
    lines = [f"• {t['key']}: {t['body'][:160]}" for t in tables] + [f"• {c['key']}: {c['body'][:140]}" for c in cols]
    text = ("Các bảng/cột liên quan nhất trong warehouse:\n" + "\n".join(lines)) if lines else "Không tìm thấy bảng hay cột nào liên quan."
    return {"outcome": {"status": "definition", "answer": {"text": text, "headline": None}},
            "trace": [_step("M5 tra metadata", t0, kind="tool", tables=[t["key"] for t in tables], columns=[c["key"] for c in cols])]}


def n_m3(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    metrics = list_metrics(ctx["database_id"])
    mm = resolve_metric(st, metrics, ctx.get("metric_id"))
    detail = {"route": mm["route"], "metric": mm.get("metric_id"), "p": mm["p"], "zone": mm["zone"], "adapter": mm["adapter"],
              "ranked": mm.get("ranked", [])[:3], "why": mm.get("why")}
    out: dict[str, Any] = {"metric_match": mm}
    if st["intent"]["intent"] == "adhoc" and mm["route"] == "compile":
        mm["route"], mm["why"] = "rag", "câu hỏi có điều kiện ngoài định nghĩa chỉ số"
        detail.update(route="rag", why=mm["why"])
    if mm["route"] == "compile":
        cat = catalog_for(ctx["database_id"])
        vals = plan.link_values(st, {"tables": [{"table": t, "columns": []} for t in {c.rsplit(".", 1)[0] for c in m1_filters(st)}]},
                                cat, ctx["perm"], st["rewritten_question"])
        # đường chỉ số: chỉ nhận bộ lọc trong allowlist; bộ lọc trùng định nghĩa (ví dụ "đã giao") bỏ qua
        allowed, outside = [], []
        req = {f"{rf['column']}={rf['value']}" for rf in mm["metric"].get("required_filters", [])}
        from lvda.rag.m2_m3 import FILTER_ALLOWLIST

        for v in vals["value_links"]:
            if f"{v['column']}={v['value']}" in req:
                continue
            (allowed if v["column"] in FILTER_ALLOWLIST else outside).append(v)
        inherit = (st.get("followup") or {}).get("inherit") or {}
        if not vals["value_links"] and inherit.get("filters"):
            allowed = [{"column": f["columns"][0] if f.get("columns") else f["column"], "value": f["value"]} for f in inherit["filters"]]
            allowed = [f for f in allowed if f["column"] in FILTER_ALLOWLIST]
        if outside or vals["param_links"]:
            mm["route"], mm["why"] = "rag", f"bộ lọc ngoài allowlist: {', '.join(v['column'] for v in outside) or 'tham số nhạy cảm'}"
            detail.update(route="rag", why=mm["why"])
        else:
            sql, extra = compile_sql(mm["metric"], mm["slots"], allowed)
            mm["slots"]["filters"] = allowed
            out.update(sql=sql, sql_source="metric", extra_filters=extra, values=vals, rounds=0,
                       sql_notes=["Dựng SQL tất định từ định nghĩa chỉ số (0 gọi LLM)"])
            detail.update(sql_compiled=True, filters=[f"{f['column']}={f['value']}" for f in allowed])
    if mm["route"] == "rag":  # M5.0b chọn miền nghiệp vụ trước khi mở các nhánh truy xuất
        domains, dinfo = retrieve.choose_domains(ctx["database_id"], st["rewritten_question"])
        out["ctx"] = {**ctx, "domains": domains}
        detail["domains"] = dinfo
    out["trace"] = [_step("M3 khớp chỉ số chuẩn", t0, kind="tool", **detail)]
    return out


def m1_filters(st: AskState) -> list[str]:
    return [c for v in st.get("value_mentions", []) if not v["pii"] for c in v.get("columns", [])]


def after_m3(st: AskState):
    r = st["metric_match"]["route"]
    if r == "compile":
        return "m11"
    if r == "clarify":
        return "clarify_metric"
    return [Send("m5_branch", {"ctx": st["ctx"], "kind": k, "mode": mode, "question_ascii": st["question_ascii"],
                               "qvec": st.get("qvec")}) for k in retrieve.KINDS for mode in ("keyword", "vector")] + \
        [Send("m9a", st)]


def n_clarify_metric(st: AskState) -> dict:
    opts = st["metric_match"].get("options", [])
    return {"outcome": {"status": "refused", "clarify": True, "answer": {
        "text": f"Bạn muốn hỏi chỉ số nào: {', '.join(opts)}? Hãy hỏi lại kèm tên chỉ số.", "headline": None, "options": opts}}}


# ================================================================== subgraph truy xuất (giai đoạn 1)
def n_m5_branch(p: dict) -> dict:
    t0 = time.perf_counter()
    ctx = p["ctx"]
    rows = retrieve.search_index(ctx["database_id"], p["kind"], p["mode"], p["question_ascii"], p.get("qvec"), ctx["perm"],
                                 ctx.get("domains"))
    return {"raw_hits": rows, "trace": [_step(f"M5 {p['kind']}·{p['mode']}", t0, kind="tool", hits=len(rows),
                                              top=[r["key"] for r in rows[:3]])]}


def n_m9a(st: AskState) -> dict:
    t0 = time.perf_counter()
    metrics = _metrics(st)
    ranked = (st.get("metric_match") or {}).get("ranked", [])
    ex = retrieve.exemplars_vector(st["ctx"]["database_id"], st.get("qvec"), st["question_ascii"], ranked, metrics)
    return {"exemplar_cands": ex, "trace": [_step("M9a ví dụ theo vector", t0, kind="tool", n=len(ex))]}


def n_m5_merge(st: AskState) -> dict:
    t0 = time.perf_counter()
    cat = catalog_for(st["ctx"]["database_id"])
    fused = retrieve.fuse(st.get("raw_hits", []))
    retrieved = retrieve.expand_and_rerank(fused, st["rewritten_question"], cat)
    return {"candidates": {k: [{x: c[x] for x in ("key", "fused", "body", "meta", "trust", "modes")} for c in v[:15]] for k, v in fused.items()},
            "retrieved": retrieved,
            "trace": [_step("M5 gộp RRF + rerank", t0, kind="tool", reranked=retrieved["reranked"],
                            tables=[(t["table"], t["final"]) for t in retrieved["tables"][:6]],
                            columns=[c["key"] for c in fused.get("column", [])[:6]])]}


def n_m6(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    cat = catalog_for(ctx["database_id"])
    if st.get("repair") and st["repair"].get("kind") == "missing":
        sl = st["schema_slice"]
        added = retrieve.add_backup(sl, cat, ctx["perm"], st["repair"].get("missing", []))
        return {"schema_slice": sl, "trace": [_step("M11.4 truy xuất sửa → M6", t0, kind="tool", added=added["added"])]}
    value_tables = {c.rsplit(".", 1)[0] for c in m1_filters(st)}
    mm = st.get("metric_match") or {}
    metrics = _metrics(st)
    metric_tables: set[str] = set()
    if mm.get("metric_id") in metrics:
        from lvda.verifier import metric_analysis

        try:  # noqa: SIM105 - chỉ số hỏng thì bỏ qua phần ưu tiên bảng
            metric_tables = set(metric_analysis(metrics[mm["metric_id"]], cat).tables)
        except Exception:  # noqa: BLE001
            pass
    sl = retrieve.link_schema(st["retrieved"], st["candidates"], cat, ctx["perm"], value_tables, metric_tables)
    return {"schema_slice": sl, "trace": [_step("M6 liên kết schema & cắt gọn", t0, kind="tool",
                                                keep=[t["table"] for t in sl["tables"]], backup=sl["backup_tables"],
                                                slice_tokens=sl.get("slice_tokens"), enough=sl["enough"])]}


def after_m6(st: AskState) -> list[str] | str:
    if not st["schema_slice"].get("enough"):
        return "clarify_context"
    return ["m7", "m8", "m9b"]


def n_clarify_context(st: AskState) -> dict:
    return {"outcome": {"status": "refused", "clarify": True, "answer": {
        "text": "Mình không tìm thấy bảng nào trong warehouse chứa khái niệm của câu hỏi. Bạn diễn đạt lại bằng tên chỉ số hoặc "
                "tên bảng/cột giúp mình.", "headline": None}}}


# ================================================================== giai đoạn 2
def n_m7(st: AskState) -> dict:
    t0 = time.perf_counter()
    cat = catalog_for(st["ctx"]["database_id"])
    trust = {c["key"]: float(c["trust"]) for c in st["candidates"].get("table", [])}
    measures = {c["key"] for c in st["candidates"].get("column", []) if c["meta"].get("role") == "measure"}
    keep = {t["table"] for t in st["schema_slice"]["tables"]}
    jp = plan.plan_joins(st["schema_slice"], cat, trust, {m for m in measures if m.rsplit(".", 1)[0] in keep})
    return {"join_plan": jp, "trace": [_step("M7 join & grain", t0, kind="tool", edges=[e["on"] for e in jp["edges"]],
                                             fanout=bool(jp["fanout"]), chasm=bool(jp["chasm"]), hints=jp["hints"][:3])]}


def n_m8(st: AskState) -> dict:
    t0 = time.perf_counter()
    cat = catalog_for(st["ctx"]["database_id"])
    v = plan.link_values(st, st["schema_slice"], cat, st["ctx"]["perm"], st["rewritten_question"])
    return {"values": v, "trace": [_step("M8 liên kết giá trị & PII", t0, kind="tool",
                                         links=[f"{x['column']}={x['value']}" for x in v["value_links"]],
                                         params=[p["param"] for p in v["param_links"]], notes=v["notes"])]}


def n_m9b(st: AskState) -> dict:
    t0 = time.perf_counter()
    ex = retrieve.rank_exemplars(st.get("exemplar_cands", []), [t["table"] for t in st["schema_slice"]["tables"]])
    mm = st.get("metric_match") or {}
    metrics = _metrics(st)
    ctxt = ""
    if mm.get("metric_id") in metrics:  # tầng 2 của skill làm ngữ cảnh nghiệp vụ cho câu ad-hoc
        m = metrics[mm["metric_id"]]
        ctxt = f"Chỉ số liên quan {m['name_vi']}: {m.get('description', '')}. Định nghĩa chuẩn:\n{m['canonical_sql'].strip()}"
    return {"exemplars": ex, "metric_context": ctxt,
            "trace": [_step("M9b xếp hạng ví dụ (AST + MMR)", t0, kind="tool", chosen=[e["question"] for e in ex])]}


# ================================================================== M10, M11
def n_m10(st: AskState) -> dict:
    t0 = time.perf_counter()
    cat = catalog_for(st["ctx"]["database_id"])
    repair = st.get("repair") if (st.get("repair") or {}).get("kind") in ("logic", "missing") else None
    role = "strong" if repair and st.get("rounds", 0) >= 2 else "fast"
    try:
        g = generate(st, cat, role, repair={"sql": st["sql"], "findings": repair["findings"]} if repair else None)
    except GatewayUnavailable as e:
        legacy = _legacy_adhoc(st)
        if legacy:
            return {"sql": legacy, "sql_source": "rules", "sql_notes": ["Chưa có LLM: viết SQL bằng luật cho câu có ngưỡng"],
                    "repair": None, "trace": [_step("M10 sinh SQL", t0, kind="tool", fallback="rules", error=str(e)[:200])]}
        return {"sql": "", "sql_source": "none", "repair": None,
                "outcome": {"status": "refused", "answer": {"text": "Câu hỏi này cần LLM để viết SQL nhưng chưa cấu hình được nhà cung cấp "
                                                                    f"nào (Groq/DeepSeek). Chi tiết: {str(e)[:160]}", "headline": None}},
                "trace": [_step("M10 sinh SQL", t0, kind="tool", error=str(e)[:300])]}
    u = g["usage"]
    return {"sql": g["sql"], "sql_source": "fix" if repair else "llm", "sql_notes": g["assumptions"] + g["problems"],
            "repair": None,
            "trace": [{**_step("M10 sinh SQL" + (" (sửa)" if repair else ""), t0, kind="llm", tokens=u["tokens"],
                               cost_usd=u["cost_usd"], retries=u["retries"], provider=u["provider"], model=u["model"],
                               input=u["prompt"], output=u["raw"], problems=g["problems"]), "role": role}]}


def _legacy_adhoc(st: AskState) -> str | None:
    th = st.get("threshold")
    if not th:
        return None
    from lvda.agent.nlu import ENTITIES

    a = st["question_ascii"]
    entity = next((k for k, e in ENTITIES.items() if any(p in a for p in e["patterns"])), None)
    state = next((v["value"] for v in st.get("value_mentions", []) if len(str(v.get("value"))) == 2), None)
    return mock_llm.adhoc_sql({"entity": entity, "threshold": th, "state": state, "time": st["time_ctx"].get("main")})


def after_m10(st: AskState) -> str:
    return "m14" if st.get("outcome") else "m11"


def n_m11(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    cat = catalog_for(ctx["database_id"])
    mm = st.get("metric_match") or {}
    metric = mm.get("metric") if st.get("sql_source") in ("metric", "rulefix") else None
    v = verify(st["sql"], cat, metric, ctx["settings"])
    rounds = st.get("rounds", 0)
    att = {"no": rounds, "sql": st["sql"], "source": {"metric": "metric", "rulefix": "fix"}.get(st.get("sql_source"), st.get("sql_source", "llm")),
           "verdict": v["verdict"], "verification": v, "notes": list(st.get("sql_notes") or []),
           "latency_ms": v["elapsed_ms"]}
    out: dict[str, Any] = {"verdict": v, "attempts": [att]}
    if v["verdict"] == "red" and rounds < config.MAX_FIX_ROUNDS:
        findings = [{"rule": f["rule"], "message": f["message_vi"], "fix": f.get("fix")} for f in v["findings"] if f["severity"] != "info"]
        cls = classify_findings(v["findings"])
        if metric is not None:
            cls["kind"] = "rule"
        out["repair"] = {**cls, "findings": findings}
        out["rounds"] = rounds + 1
        att["fix_notes"] = mock_llm.fix_notes(v["findings"])
    out["trace"] = [_step("M11 kiểm định 12 luật", t0, kind="tool", attempt=rounds, verdict=v["verdict"],
                          rules=[f["rule"] for f in v["findings"] if f["severity"] != "info"],
                          next=(out.get("repair") or {}).get("kind"))]
    return out


def after_m11(st: AskState) -> str:
    v = st["verdict"]["verdict"]
    if v in ("green", "yellow", "unchecked"):
        return "m12"
    if v == "red" and st.get("repair"):  # n_m11 chỉ đặt repair khi còn vòng sửa
        return {"rule": "rulefix", "missing": "m6", "logic": "m10"}[st["repair"]["kind"]]
    return "held"


def n_rulefix(st: AskState) -> dict:
    """Sửa bằng luật AST cho đường chỉ số: thêm bộ lọc bắt buộc / lọc 1 dòng mỗi đơn rồi biên dịch lại (0 LLM)."""
    t0 = time.perf_counter()
    mm = st["metric_match"]
    v = st["verdict"]
    add, notes = mock_llm.fix_filters(v["findings"])
    extra = list(dict.fromkeys((st.get("extra_filters") or []) + add))
    interp = {"time": mm["slots"].get("time"), "dimension": mm["slots"].get("dimension"), "top": mm["slots"].get("top")}
    sql, _ = mock_llm.build(mm["metric"], interp, wrong=False, extra_filters=extra)
    return {"sql": sql, "sql_source": "rulefix", "extra_filters": extra, "sql_notes": notes, "repair": None,
            "trace": [_step("M11 sửa bằng luật AST", t0, kind="tool", added=add)]}


def n_held(st: AskState) -> dict:
    v = st["verdict"]
    if v["verdict"] == "blocked":
        return {"outcome": {"status": "blocked", "answer": {"text": v.get("blocked_reason", "Câu SQL bị chặn."), "headline": None}}}
    return {"outcome": {"status": "held", "answer": {
        "text": f"Câu trả lời bị giữ lại: sau {config.MAX_FIX_ROUNDS} lần sửa, câu SQL vẫn chưa qua kiểm định. Đã chuyển vào hàng đợi duyệt.",
        "headline": None}}}


# ================================================================== M12, M13
def n_m12(st: AskState) -> dict:
    t0 = time.perf_counter()
    params = (st.get("values") or {}).get("params") or {}
    metric_path = st.get("sql_source") in ("metric", "rulefix")
    try:
        gate = execute.explain_gate(st["sql"], params, strict=not metric_path)
    except Exception as e:  # noqa: BLE001
        gate = {"ok": True, "issues": [], "warnings": [f"Không chạy được EXPLAIN: {str(e).splitlines()[0][:120]}"]}
    if not gate["ok"]:
        return {"exec_info": {"gate": gate}, "outcome": {"status": "blocked", "answer": {
            "text": "Truy vấn bị chặn trước khi chạy vì quá nặng: " + "; ".join(gate["issues"]), "headline": None}},
            "trace": [_step("M12 cổng EXPLAIN", t0, kind="tool", **gate)]}
    ref_sql = None
    mm = st.get("metric_match") or {}
    if metric_path and mm.get("metric"):
        interp = {"time": mm["slots"].get("time"), "dimension": mm["slots"].get("dimension"), "top": mm["slots"].get("top")}
        ref_sql = mock_llm.reference_sql(mm["metric"], interp)
        if st.get("extra_filters"):
            ref_sql, _ = mock_llm.build(mm["metric"], interp, wrong=False, extra_filters=[f for f in st["extra_filters"]
                                                                                          if "payment_sequential" not in f and "is_latest" not in f])
        if re.sub(r"\s+", " ", ref_sql).strip().lower() == re.sub(r"\s+", " ", st["sql"]).strip().lower():
            ref_sql = None
    (result, err), ref = execute.run_with_reference(st["sql"], params, ref_sql)
    recon = None
    if ref_sql and result:
        from lvda.agent.pipeline import reconcile

        rres, rerr = ref
        recon = reconcile(result, rres) if rres else {"status": "error", "error": rerr}
        recon["reference_sql"] = ref_sql
    elif metric_path:
        recon = {"status": "same_sql"}
    compare = None
    tc = st["time_ctx"].get("compare")
    if result and metric_path and tc and mm.get("metric"):
        csql, _ = compile_sql(mm["metric"], mm["slots"], mm["slots"].get("filters", []), time_override=tc)
        compare, _ = execute.run(csql)
        if compare:
            compare = {**compare, "label": tc["label"], "sql": csql}
    from lvda.rag.index import sync_mark

    fresh = sync_mark(st["ctx"]["database_id"])
    info = {"gate": gate, "reconciliation": recon, "compare": compare,
            "freshness": {"sync_mark": fresh, "data_until": st["time_ctx"].get("anchor")}}
    out: dict[str, Any] = {"result": result, "exec_info": info,
                           "trace": [_step("M12 thực thi an toàn", t0, kind="tool", rows=len(result["rows"]) if result else 0,
                                           error=err, warnings=gate.get("warnings"), params=list(params),
                                           reconcile=(recon or {}).get("status"), compare=bool(compare))]}
    if err:
        out["outcome"] = {"status": "error", "answer": {"text": err, "headline": None}}
    return out


def after_m12(st: AskState) -> str:
    return "m14" if st.get("outcome") else "m13"


def n_m13(st: AskState) -> dict:
    t0 = time.perf_counter()
    ctx = st["ctx"]
    mm = st.get("metric_match") or {}
    result = st["result"]
    metric_path = st.get("sql_source") in ("metric", "rulefix")
    if metric_path:
        ans = execute.answer_metric(mm["metric"], mm["slots"], result, st["question_raw"])
    else:
        ans = execute.answer_adhoc(result, st["question_raw"])
    allowed = re.findall(r"\d+", ((st["time_ctx"].get("main") or {}).get("label", ""))) + ["5"]
    bad = execute.numeric_guard(ans["text"], result, st["question_raw"], allowed)
    assumptions = list(mm["metric"].get("assumptions", [])) if metric_path else \
        ["Chưa có định nghĩa chuẩn: SQL do model viết, chỉ qua các luật chung, cần data engineer duyệt"]
    for n in (st.get("values") or {}).get("notes", []):
        assumptions.append(n)
    if metric_path and mm.get("alternatives"):
        assumptions.append(f"Cụm từ cũng có thể là {', '.join(a['name_vi'] for a in mm['alternatives'])}; đang dùng {mm['metric']['name_vi']}")
    tm = st["time_ctx"].get("main")
    if tm and tm.get("inferred_year"):
        assumptions.append(f"Không ghi năm nên hiểu là {tm['label']} (năm gần nhất có dữ liệu)")
    if tm and tm.get("window") in ("rolling", "todate") or (st["time_ctx"].get("compare")):
        assumptions.append(f"Mốc “hôm nay” là ngày dữ liệu mới nhất: {st['time_ctx']['anchor']}")
    if st["followup"]["mode"] != "none":
        assumptions.append(f"Hiểu câu hỏi nối tiếp là: “{st['rewritten_question']}”")
    if bad:
        assumptions.append("Có số không có trong kết quả truy vấn nên đã dùng bản soạn sẵn")
    info = st.get("exec_info") or {}
    cmp_ = info.get("compare")
    text = ans["text"]
    flt = (mm.get("slots") or {}).get("filters") if metric_path else (st.get("values") or {}).get("value_links")
    if flt:
        text = text.rstrip(".") + " (lọc: " + ", ".join(f"{f['column'].rsplit('.', 1)[-1]} = {f['value']}" for f in flt) + ")."
    if cmp_ and cmp_.get("rows") and result["rows"] and len(result["columns"]) == 1:
        from lvda.agent.answer import format_value

        a, b = result["rows"][0][0], cmp_["rows"][0][0]
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b:
            pct = (a - b) / abs(b) * 100
            delta = f"{'+' if pct >= 0 else '−'}{abs(pct):.1f}".replace(".", ",")
            text += f" So với {cmp_['label']}: {format_value(b, mm['metric'].get('format', 'number'), mm['metric'].get('unit') or '')} ({delta}%)."
    cat = catalog_for(ctx["database_id"])
    fp = (st["verdict"].get("fingerprint") or {})
    lineage = cat.to_raw(set(fp.get("measures_flat", []) or [])) if fp else []
    answer = {**ans, "text": text, "assumptions": assumptions, "reconciliation": info.get("reconciliation") or ({"status": "no_definition"} if not metric_path else None),
              "freshness": info.get("freshness"), "sources": lineage[:8], "compare": cmp_ and {k: cmp_[k] for k in ("label", "rows", "columns")}}
    return {"outcome": {"status": "answered", "answer": answer},
            "trace": [_step("M13 soạn đáp án & Numeric Guard", t0, kind="tool", unsupported_numbers=bad)]}


# ================================================================== M14 + đóng gói run
def n_m14(st: AskState) -> dict:
    t0 = time.perf_counter()
    mm = st.get("metric_match") or {}
    slots = (mm.get("slots") or {}) | {"filters": [{"column": v["column"], "value": v["value"]} for v in (st.get("values") or {}).get("value_links", [])]}
    memory = {"question": st["rewritten_question"], "metric_id": mm.get("metric_id") if mm.get("route") == "compile" or st["outcome"].get("status") == "definition" else None,
              "metric_name": (mm.get("metric") or {}).get("name_vi"), "time": slots.get("time"),
              "time_label": (slots.get("time") or {}).get("label"), "dimension": slots.get("dimension"),
              "dimension_label": DIMENSIONS[slots["dimension"]]["label"] if slots.get("dimension") else None,
              "filters": slots.get("filters", []), "intent": (st.get("intent") or {}).get("intent")}
    cached = (st.get("outcome") or {}).get("cached_run")
    if cached:  # trúng cache: bộ nhớ lượt lấy từ cách hiểu của câu đã lưu
        it = cached.get("interpretation") or {}
        memory.update(metric_id=it.get("metric_id"), metric_name=it.get("metric_name"), time=it.get("time"),
                      time_label=(it.get("time") or {}).get("label"), dimension=it.get("dimension"),
                      dimension_label=it.get("dimension_label"), filters=it.get("filters", []))
    return {"turn_memory": memory, "trace": [_step("M14 ghi phản hồi (outbox)", t0, kind="tool")]}


def build_graph(checkpointer=None):
    g = StateGraph(AskState)
    for name, fn in [("m0", n_m0), ("m1", n_m1), ("cached", n_cached), ("clarify_followup", n_clarify_followup), ("m2", n_m2),
                     ("refuse", n_refuse), ("definition", n_definition), ("m3", n_m3), ("clarify_metric", n_clarify_metric),
                     ("m5_branch", n_m5_branch), ("m9a", n_m9a), ("m5_merge", n_m5_merge), ("m6", n_m6),
                     ("clarify_context", n_clarify_context), ("m7", n_m7), ("m8", n_m8), ("m9b", n_m9b), ("m10", n_m10),
                     ("m11", n_m11), ("rulefix", n_rulefix), ("held", n_held), ("m12", n_m12), ("m13", n_m13), ("m14", n_m14)]:
        g.add_node(name, fn)
    g.add_edge(START, "m0")
    g.add_edge("m0", "m1")
    g.add_conditional_edges("m1", after_m1, ["cached", "clarify_followup", "m2"])
    g.add_conditional_edges("m2", after_m2, ["refuse", "definition", "m3"])
    g.add_conditional_edges("m3", after_m3, ["m11", "clarify_metric", "m5_branch", "m9a"])
    g.add_edge("m5_branch", "m5_merge")
    g.add_edge("m9a", "m5_merge")
    g.add_edge("m5_merge", "m6")
    g.add_conditional_edges("m6", after_m6, ["m7", "m8", "m9b", "clarify_context"])
    g.add_edge(["m7", "m8", "m9b"], "m10")
    g.add_conditional_edges("m10", after_m10, ["m11", "m14"])
    g.add_conditional_edges("m11", after_m11, ["m12", "rulefix", "m6", "m10", "held"])
    g.add_edge("rulefix", "m11")
    g.add_conditional_edges("m12", after_m12, ["m13", "m14"])
    for n in ("m13", "held", "refuse", "definition", "clarify_metric", "clarify_context", "clarify_followup", "cached"):
        g.add_edge(n, "m14")
    g.add_edge("m14", END)
    return g.compile(checkpointer=checkpointer)


# ================================================================== điểm vào
_graph = None
_pool = None
_glock = threading.Lock()


def get_graph():
    global _graph, _pool
    if _graph is None:
        with _glock:
            if _graph is None:
                from langgraph.checkpoint.postgres import PostgresSaver
                from psycopg.rows import dict_row
                from psycopg_pool import ConnectionPool

                _pool = ConnectionPool(config.OWNER_DSN, max_size=8, open=True,
                                       kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
                saver = PostgresSaver(_pool)
                saver.setup()
                _graph = build_graph(saver)
    return _graph


def _role(database_id: int, user_id: int | None) -> str:
    if user_id is None:
        return "engineer"
    r = db.fetch_one("SELECT role FROM app.database_members WHERE database_id = %s AND user_id = %s", (database_id, user_id))
    return (r or {}).get("role") or "viewer"


def ask(database_id: int, user_id: int | None, question: str, *, context_run_id: str | None = None, metric_id: str | None = None,
        request_id: str | None = None, persist: bool = True, no_cache: bool = False) -> dict[str, Any]:
    from lvda.agent.pipeline import _persist

    t_all = time.perf_counter()
    ensure_index(database_id)
    role = _role(database_id, user_id)
    perm_group = "engineer" if role == "engineer" else "viewer"
    thread_id = None
    if context_run_id:
        r = db.fetch_one("SELECT interpretation FROM app.qa_runs WHERE id = %s AND database_id = %s", (context_run_id, database_id))
        thread_id = ((r or {}).get("interpretation") or {}).get("thread_id")
    thread_id = thread_id or f"t_{uuid.uuid4().hex[:16]}"
    graph = get_graph()
    cfg = {"configurable": {"thread_id": thread_id}, "recursion_limit": 60}
    memory = None
    if context_run_id:
        prev = graph.get_state(cfg)
        memory = (prev.values or {}).get("turn_memory") if prev else None
    rid = request_id or uuid.uuid4().hex[:12]
    init: AskState = {
        "ctx": {"database_id": database_id, "user_id": user_id, "role": role, "perm_group": perm_group,
                "perm": {"hide_pii": perm_group != "engineer"}, "metric_id": metric_id, "no_cache": no_cache,
                "settings": get_settings(database_id), "request_id": rid},
        "question_raw": question, "turn_memory": memory or {}, "raw_hits": {"__reset__": True},
        "exemplar_cands": {"__reset__": True}, "attempts": {"__reset__": True}, "trace": {"__reset__": True},
        "outcome": {}, "repair": None, "rounds": 0, "sql": "", "sql_source": "", "sql_notes": [], "extra_filters": [],
        "metric_match": {}, "values": {}, "result": None, "exec_info": {}, "verdict": {}, "schema_slice": {}, "join_plan": {},
        "exemplars": [], "metric_context": "", "candidates": {}, "retrieved": {}, "intent": {}, "cache": {},
    }
    final = graph.invoke(init, cfg)
    run = _to_run(final, thread_id, rid, t_all)
    if persist:
        run = _persist(database_id, user_id, run)
        _enqueue_feedback(final, run)
    return run


def _to_run(st: dict[str, Any], thread_id: str, rid: str, t_all: float) -> dict[str, Any]:
    out = st.get("outcome") or {}
    mm = st.get("metric_match") or {}
    trace = st.get("trace") or []
    if out.get("cached_run"):
        c = out["cached_run"]
        run = {k: c.get(k) for k in ("question", "intent", "attempts", "result", "answer", "final_verdict", "final_sql", "status", "input_kind")}
        run["metric"] = c.get("metric")
        run["interpretation"] = {**(c.get("interpretation") or {}), "thread_id": thread_id, "cache": out["from_cache"]}
        run["question"] = st["question_raw"]
        run["answer"] = {**(run.get("answer") or {}), "cache": out["from_cache"]}
    else:
        metric = mm.get("metric") if mm.get("route") == "compile" or out.get("status") == "definition" else None
        slots = mm.get("slots") or {}
        attempts = st.get("attempts") or []
        verdict = attempts[-1]["verdict"] if attempts else None
        chips = [x for x in [(metric or {}).get("name_vi") or ("Ad-hoc (RAG)" if st.get("sql_source") in ("llm", "fix") else None),
                             (slots.get("time") or st["time_ctx"].get("main") or {}).get("label"),
                             f"so với {st['time_ctx']['compare']['label']}" if st["time_ctx"].get("compare") else None,
                             f"theo {DIMENSIONS[slots['dimension']]['label'].lower()}" if slots.get("dimension") else None,
                             *[f"{v['column'].rsplit('.', 1)[-1]} = {v['value']}" for v in (st.get("values") or {}).get("value_links", [])]] if x]
        intent = (st.get("intent") or {}).get("intent")
        kind = {"metric": "metric", "adhoc": "adhoc", "definition": "definition", "out_of_scope": "out_of_scope"}.get(intent, intent)
        if kind == "metric" and mm.get("route") == "rag":
            kind = "adhoc"
        run = {"question": st["question_raw"], "input_kind": "question", "intent": kind, "metric": metric,
               "attempts": attempts, "result": st.get("result") if out.get("status") == "answered" else None,
               "answer": out.get("answer"), "status": out.get("status", "error"),
               "final_verdict": verdict if out.get("status") not in ("refused",) else None,
               "final_sql": st.get("sql") or None,
               "interpretation": {"kind": kind, "metric_id": (metric or {}).get("id"), "metric_name": (metric or {}).get("name_vi"),
                                  "metric_status": (metric or {}).get("status"), "time": slots.get("time") or st["time_ctx"].get("main"),
                                  "dimension": slots.get("dimension"),
                                  "dimension_label": DIMENSIONS[slots["dimension"]]["label"] if slots.get("dimension") else None,
                                  "top": slots.get("top"), "chips": chips, "alternatives": mm.get("alternatives", []),
                                  "thread_id": thread_id, "rewritten_question": st.get("rewritten_question"),
                                  "followup": st["followup"]["mode"], "flags": st.get("flags", []), "engine": "graph",
                                  "route": mm.get("route"), "cache": None,
                                  "filters": slots.get("filters") or [{"column": v["column"], "value": v["value"]}
                                                                      for v in (st.get("values") or {}).get("value_links", [])]}}
    llm_steps = [s for s in trace if s.get("kind") == "llm" or s.get("llm")]
    providers = [s.get("provider") for s in llm_steps if s.get("provider")]
    run.update(id="qa_" + uuid.uuid4().hex[:12], request_id=rid, error=None,
               usage={"llm": providers[-1] if providers else "none", "model": next((s.get("model") for s in reversed(llm_steps) if s.get("model")), "-"),
                      "tokens": sum(int(s.get("tokens") or 0) for s in trace), "cost_usd": round(sum(float(s.get("cost_usd") or 0) for s in trace), 6),
                      "retries": sum(int(s.get("retries") or 0) for s in trace),
                      "cache_hits": int(bool((run.get("interpretation") or {}).get("cache"))),
                      "llm_calls": len(llm_steps), "latency_ms": round((time.perf_counter() - t_all) * 1000), "steps": trace,
                      "engine": "langgraph"})
    run["_state"] = {"canonical": st.get("canonical"), "cache": st.get("cache"), "qvec": st.get("qvec"), "rewritten": st.get("rewritten_question"),
                     "slots": mm.get("slots"), "values": st.get("values"), "sql_source": st.get("sql_source"),
                     "negative": out.get("negative_cache")}
    return run


def _enqueue_feedback(st: dict[str, Any], run: dict[str, Any]) -> None:
    """M14: ghi outbox; luồng nền ghi cache và đề xuất tri thức."""
    s = run.pop("_state", {})
    cache = s.get("cache") or {}
    dbid = st["ctx"]["database_id"]
    try:
        if cache.get("key") and not cache.get("hit"):
            if s.get("negative"):
                feedback.enqueue(dbid, run["id"], "negative_cache", {"key": cache["key"], "answer": run["answer"]})
            elif run["status"] in ("answered", "definition") and run.get("final_verdict") in ("green", "yellow", None):
                snap = {k: v for k, v in run.items() if k not in ("usage",)}
                slots = (s.get("slots") or {}) | {"filters": (s.get("values") or {}).get("value_links", [])}
                feedback.enqueue(dbid, run["id"], "cache_store", {
                    "key": cache["key"], "question": s.get("canonical") or run["question"], "signature": m1_cache.signature(slots),
                    "perm_group": st["ctx"]["perm_group"], "versions": cache["versions"], "qvec": cache.get("cvec"), "run": snap})
        if s.get("sql_source") in ("llm", "fix") and run.get("final_verdict") in ("yellow", "red"):
            feedback.enqueue(dbid, run["id"], "suggestion", {
                "kind": "metric_skill_draft", "title": f"Nháp chỉ số cho: {s.get('rewritten') or run['question']}"[:200],
                "question": run["question"], "sql": run.get("final_sql"), "verdict": run.get("final_verdict")})
    except Exception:  # noqa: BLE001 - phản hồi không được làm hỏng câu trả lời
        log.exception("enqueue feedback")
    run.pop("_state", None)
    json.dumps(run, default=str)  # đảm bảo run tuần tự hóa được
