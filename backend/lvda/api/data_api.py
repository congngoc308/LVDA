"""Trang Dữ liệu (UI-06): catalog, lineage mart → raw, mô tả cột (DATA-04), kiểm khóa (DATA-05),
nạp lại mart (MET-06, REV-05). Và cấu hình luật / LLM (VER-08, US-12)."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from lvda import db, explorer, llm_keys, settings, warehouse
from lvda.catalog import get_catalog, is_catalog_only, rebuild_catalog
from lvda.security import Member, audit, direct_engineer, engineer, member, request_id

router = APIRouter(prefix="/api/db/{db_id}", tags=["data"])


class DescriptionBody(BaseModel):
    column: str = Field(..., max_length=200)
    description: str = Field(..., min_length=1, max_length=1000)


class ApproveBody(BaseModel):
    table: str = Field(..., max_length=200)


class RuleSetting(BaseModel):
    rule: str
    enabled: bool = True
    severity: Literal["high", "medium", "low"] | None = None


class RulesBody(BaseModel):
    rules: list[RuleSetting]


@router.get("/catalog")
def catalog(db_id: int, m: Member = Depends(member)):
    cat = get_catalog()
    desc = warehouse.descriptions(db_id)
    usage = warehouse.metric_usage(db_id)
    tables = []
    for full, cols in cat.columns.items():
        td = desc.get(full)
        raw_tables = sorted({r.rsplit(".", 1)[0] for c in cols for r in cat.mart_lineage.get(f"{full}.{c}", [])})
        tables.append({
            "name": full, "schema": full.split(".")[0], "deprecated": full in cat.deprecated,
            "grain": cat.meta.get("grains", {}).get(full, []), "description": td,
            "sources": raw_tables, "sql": cat.view_sql.get(full),
            "columns": [{"name": c, "type": t, "pii": f"{full}.{c}" in cat.pii,
                         "raw": cat.mart_lineage.get(f"{full}.{c}", []), "description": desc.get(f"{full}.{c}"),
                         "metrics": usage.get(f"{full}.{c}", [])} for c, t in cols.items()],
        })
    tables.sort(key=lambda t: (t["schema"] != "mart", t["deprecated"], t["name"]))
    return {"tables": tables, "relationships": [r for r in cat.relationships if r["child"].startswith("mart.")]}


@router.get("/keys")
def keys(db_id: int, m: Member = Depends(member)):
    return warehouse.key_checks()


@router.put("/descriptions")
def edit_description(db_id: int, body: DescriptionBody, request: Request, m: Member = Depends(engineer)):
    db.execute(
        """INSERT INTO app.column_descriptions (database_id, column_name, description, status, source, updated_by)
           VALUES (%s,%s,%s,'approved','human',%s)
           ON CONFLICT (database_id, column_name) DO UPDATE SET description = EXCLUDED.description, status = 'approved',
             source = 'human', updated_by = EXCLUDED.updated_by, updated_at = now()""",
        (db_id, body.column, body.description.strip(), m.user.id))
    explorer.invalidate(db_id)
    audit(db_id, m.user.id, "description.edit", body.column, {}, request_id(request))
    return {"ok": True}


@router.post("/descriptions/approve")
def approve_descriptions(db_id: int, body: ApproveBody, request: Request, m: Member = Depends(engineer)):
    rows = db.fetch_all(
        """UPDATE app.column_descriptions SET status = 'approved', updated_by = %s, updated_at = now()
           WHERE database_id = %s AND status = 'draft' AND (column_name = %s OR column_name LIKE %s) RETURNING column_name""",
        (m.user.id, db_id, body.table, body.table + ".%"))
    explorer.invalidate(db_id)
    audit(db_id, m.user.id, "description.approve", body.table, {"count": len(rows)}, request_id(request))
    return {"approved": len(rows)}


@router.post("/mart/reload")
def reload_mart(db_id: int, request: Request, m: Member = Depends(engineer)):
    if is_catalog_only(db_id):
        # database chỉ duyệt danh mục: không có chỉ số để kiểm lại, chỉ crawl lại warehouse
        cat = rebuild_catalog(db_id)
        res = {"views": len(cat.view_sql), "stale_metrics": [], "disabled_queries": [], "key_checks": [], "keys_ok": True}
    else:
        res = warehouse.reload_mart(db_id)
    explorer.invalidate(db_id)
    audit(db_id, m.user.id, "mart.reload", "mart",
          {"stale": [s["id"] for s in res["stale_metrics"]], "disabled_queries": len(res["disabled_queries"]),
           "keys_ok": res["keys_ok"]}, request_id(request))
    return res


@router.get("/settings")
def get_settings(db_id: int, m: Member = Depends(engineer)):
    return settings.describe(db_id)


@router.put("/settings/rules")
def save_rules(db_id: int, body: RulesBody, request: Request, m: Member = Depends(direct_engineer)):
    before = settings.get_settings(db_id).get("rules") or {}
    after = settings.save_rules(db_id, [r.model_dump() for r in body.rules])["rules"]
    if before != after:
        audit(db_id, m.user.id, "settings.rules", "rules", {"from": before, "to": after}, request_id(request))
    return settings.describe(db_id)


class LlmKeyBody(BaseModel):
    # chỉ cần api_key: nhà cung cấp nhận theo định dạng khóa, model lấy từ nhà cung cấp và xếp mạnh → yếu
    provider: str | None = Field(None, max_length=40)  # khi không nhận ra định dạng khóa
    model: str | None = Field(None, max_length=100)  # model muốn dùng trước (tùy chọn)
    api_key: str | None = Field(None, max_length=300)  # để trống: giữ khóa đã lưu
    scope: Literal["database", "shared"] = "database"  # shared: dùng cho mọi database chưa có khóa riêng


@router.get("/settings/llm-key")
def get_llm_key(db_id: int, m: Member = Depends(engineer)):
    return llm_keys.describe(db_id)


@router.put("/settings/llm-key")
def save_llm_key(db_id: int, body: LlmKeyBody, request: Request, m: Member = Depends(direct_engineer)):
    try:
        llm_keys.save(db_id, body.provider, body.model, body.api_key, m.user.id, shared=body.scope == "shared")
    except llm_keys.LlmKeyError as e:
        raise HTTPException(422, str(e)) from None
    # nhật ký chỉ ghi nhà cung cấp, model và phạm vi, không ghi khóa
    k = llm_keys.get(db_id)
    audit(db_id, m.user.id, "settings.llm_key", (k.provider if k else body.provider) or "",
          {"model": (k.model if k else body.model), "key_changed": bool(body.api_key), "scope": body.scope}, request_id(request))
    return llm_keys.describe(db_id)


class ModelsBody(BaseModel):
    provider: str = Field(..., max_length=40)
    api_key: str | None = Field(None, max_length=300)  # để trống: dùng khóa đã lưu của nhà cung cấp này
    scope: Literal["database", "shared"] = "database"


@router.post("/settings/llm-models")
def list_llm_models(db_id: int, body: ModelsBody, m: Member = Depends(direct_engineer)):
    """Model mà khóa gọi được, lấy thẳng từ nhà cung cấp. POST để khóa không nằm trên URL hay nhật ký truy cập."""
    try:
        return llm_keys.available_models(db_id, body.provider, body.api_key, body.scope == "shared")
    except llm_keys.LlmKeyError as e:
        raise HTTPException(422, str(e)) from None


@router.delete("/settings/llm-key")
def delete_llm_key(db_id: int, request: Request, scope: Literal["database", "shared"] = "database",
                   m: Member = Depends(direct_engineer)):
    llm_keys.remove(db_id, shared=scope == "shared")
    audit(db_id, m.user.id, "settings.llm_key_removed", "", {"scope": scope}, request_id(request))
    return llm_keys.describe(db_id)


class JevKeyBody(BaseModel):
    api_key: str = Field(..., max_length=300)
    scope: Literal["database", "shared"] = "database"


@router.get("/settings/jev-key")
def get_jev_key(db_id: int, m: Member = Depends(engineer)):
    return llm_keys.jev_describe(db_id)


@router.put("/settings/jev-key")
def save_jev_key(db_id: int, body: JevKeyBody, request: Request, m: Member = Depends(direct_engineer)):
    try:
        llm_keys.jev_save(db_id, body.api_key, m.user.id, shared=body.scope == "shared")
    except llm_keys.LlmKeyError as e:
        raise HTTPException(422, str(e)) from None
    audit(db_id, m.user.id, "settings.jev_key", "jev", {"key_changed": True, "scope": body.scope}, request_id(request))
    return llm_keys.jev_describe(db_id)


@router.delete("/settings/jev-key")
def delete_jev_key(db_id: int, request: Request, scope: Literal["database", "shared"] = "database",
                   m: Member = Depends(direct_engineer)):
    llm_keys.jev_remove(db_id, shared=scope == "shared")
    audit(db_id, m.user.id, "settings.jev_key_removed", "", {"scope": scope}, request_id(request))
    return llm_keys.jev_describe(db_id)


class CalendarBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    aliases: list[str] = Field(default_factory=list, max_length=20)
    kind: Literal["solar", "lunar", "months", "ranges", "fiscal_year"]
    month: int | None = Field(None, ge=1, le=12)
    day: int | None = Field(None, ge=1, le=31)
    days: int = Field(1, ge=1, le=120)
    months: list[int] = Field(default_factory=list, max_length=12)
    ranges: list[dict[str, str]] = Field(default_factory=list, max_length=50)


def _calendar_rule(b: CalendarBody) -> dict:
    from datetime import date

    if b.kind in ("solar", "lunar"):
        if not b.month or not b.day:
            raise HTTPException(422, "Cần tháng và ngày.")
        return {"type": b.kind, "month": b.month, "day": b.day, "days": b.days, "holiday": [0, b.days]}
    if b.kind == "months":
        ms = sorted({m for m in b.months if 1 <= m <= 12})
        if not ms or ms != list(range(ms[0], ms[-1] + 1)):
            raise HTTPException(422, "Chọn các tháng liền nhau.")
        return {"type": "months", "months": ms}
    if b.kind == "fiscal_year":
        if not b.month:
            raise HTTPException(422, "Cần tháng bắt đầu năm tài khóa.")
        return {"type": "fiscal_year", "start_month": b.month}
    out = []
    for r in b.ranges:
        try:
            s, e = date.fromisoformat(r["start"]), date.fromisoformat(r["end"])
        except (KeyError, ValueError):
            raise HTTPException(422, "Khoảng ngày không hợp lệ.") from None
        if e < s:
            raise HTTPException(422, "Ngày kết thúc trước ngày bắt đầu.")
        out.append({"start": s.isoformat(), "end": e.isoformat()})
    if not out:
        raise HTTPException(422, "Cần ít nhất một khoảng ngày.")
    return {"type": "ranges", "ranges": out}


def _calendar(db_id: int) -> dict:
    from lvda.rag import calendar_vn

    own = db.fetch_all("""SELECT c.key, c.name, c.aliases, c.rule, c.updated_at, u.name AS updated_by FROM app.business_calendar c
                          LEFT JOIN app.users u ON u.id = c.updated_by WHERE c.database_id = %s ORDER BY c.name""", (db_id,))
    return {"events": own, "builtin": [{"key": k, "name": v["name"]} for k, v in calendar_vn.BUILTIN.items()]}


@router.get("/calendar")
def get_calendar(db_id: int, m: Member = Depends(member)):
    return _calendar(db_id)


@router.put("/calendar/{key}")
def save_calendar(db_id: int, key: str, body: CalendarBody, request: Request, m: Member = Depends(engineer)):
    """Dịp riêng của database (mùa cao điểm, năm tài khóa, chiến dịch). key mới thì tạo, đã có thì sửa."""
    import re

    from lvda.rag import calendar_vn

    if not re.fullmatch(r"[a-z0-9_]{1,40}", key):
        raise HTTPException(422, "Khóa chỉ gồm chữ thường không dấu, số và dấu gạch dưới.")
    rule = _calendar_rule(body)
    aliases = [a.strip() for a in body.aliases if a.strip()][:20]
    scope = "month" if body.kind == "months" else "holiday"
    db.execute("""INSERT INTO app.business_calendar (database_id, key, name, aliases, rule, scope, updated_by)
                  VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (database_id, key) DO UPDATE SET name = EXCLUDED.name,
                  aliases = EXCLUDED.aliases, rule = EXCLUDED.rule, scope = EXCLUDED.scope, updated_by = EXCLUDED.updated_by,
                  updated_at = now()""", (db_id, key, body.name.strip(), aliases, db.jsonb(rule), scope, m.user.id))
    calendar_vn.clear(db_id)
    audit(db_id, m.user.id, "calendar.save", key, {"name": body.name, "rule": rule}, request_id(request))
    return _calendar(db_id)


@router.delete("/calendar/{key}")
def delete_calendar(db_id: int, key: str, request: Request, m: Member = Depends(engineer)):
    from lvda.rag import calendar_vn

    db.execute("DELETE FROM app.business_calendar WHERE database_id = %s AND key = %s", (db_id, key))
    db.execute("DELETE FROM app.time_phrases WHERE database_id = %s AND ir->>'event' = %s", (db_id, key))
    calendar_vn.clear(db_id)
    audit(db_id, m.user.id, "calendar.delete", key, {}, request_id(request))
    return _calendar(db_id)


@router.get("/trace/{req_id}")
def trace_by_request(db_id: int, req_id: str, m: Member = Depends(engineer)):
    """OBS-01: mở trace của một câu hỏi bất kỳ theo request_id."""
    from lvda.runs import get_run

    row = db.fetch_one("SELECT id FROM app.qa_runs WHERE database_id = %s AND request_id = %s", (db_id, req_id.strip()))
    if not row:
        raise HTTPException(404, "Không có câu hỏi nào với request_id này.")
    return get_run(db_id, row["id"], m.role)


@router.get("/verified-queries")
def verified_queries(db_id: int, m: Member = Depends(engineer)):
    return db.fetch_all(
        """SELECT q.id, q.question, q.sql, q.metric_id, q.active, q.inactive_reason, q.created_at, u.name AS approved_by_name
           FROM app.verified_queries q LEFT JOIN app.users u ON u.id = q.approved_by
           WHERE q.database_id = %s ORDER BY q.id DESC""", (db_id,))


