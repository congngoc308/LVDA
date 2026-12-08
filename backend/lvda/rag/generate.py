"""M10 Sinh SQL tham số hóa và M11 Kiểm định & sửa theo bậc.

M10: Context Assembler đặt phần tĩnh (luật, dialect) ở đầu prompt cho prefix-cache, rồi glossary/chỉ số liên quan,
     schema_slice, join_hints, value_links, tham số :pN (không bao giờ đưa giá trị PII), ví dụ, câu hỏi.
     Đầu ra JSON có kiểm Pydantic; kiểm bảng/cột bịa (so với slice) và kiểm tham số :pN được dùng.
M11: verifier 12 luật → Xanh/Vàng/Đỏ. Đỏ thì leo thang theo nguyên nhân gốc:
     (a) sửa bằng luật AST (bộ lọc bắt buộc, lọc 1 dòng/đơn) cho đường chỉ số;
     (b) thiếu bảng/cột (V01) → truy xuất sửa M11.4: nạp bảng dự phòng vào slice rồi sinh lại;
     (c) lỗi logic → LLM-nhanh (vòng 1) rồi LLM-mạnh (vòng 2). Quá 2 vòng vẫn Đỏ → giữ lại, chuyển hàng đợi duyệt.
"""

from __future__ import annotations

import json
import re
from typing import Any

import sqlglot
from pydantic import BaseModel, Field
from sqlglot import exp

from lvda.rag.gateway import GatewayUnavailable, get_gateway, wrap_data

STATIC_PREFIX = """Bạn viết MỘT câu SQL PostgreSQL chỉ đọc (SELECT hoặc WITH) cho warehouse.
Luật bắt buộc:
1. Chỉ dùng bảng và cột có trong <schema>. Luôn ghi tên bảng đầy đủ schema.table và đặt alias.
2. Không SELECT *. Không INSERT/UPDATE/DELETE/DDL. Không dùng hàm hệ thống.
3. Đọc kỹ <join_hints>: nếu có bẫy nhân dòng (fan-out/chasm), gộp nhánh 1-n trong CTE về khóa của bảng đo rồi mới join.
4. Giá trị lọc lấy đúng từ <value_links>. Tham số dạng :p1 phải giữ nguyên chữ :p1 trong SQL, không thay bằng giá trị.
5. Nếu câu hỏi có kỳ thời gian thì lọc bằng khoảng [start, end) trên cột thời gian phù hợp.
6. Đặt alias cột kết quả bằng tiếng Anh snake_case. Cột số đo đặt cuối cùng.
Trả JSON: {"sql": "...", "used_tables": [...], "used_columns": ["schema.table.column", ...], "params_used": [":p1"], "assumptions": ["..."]}"""


class SqlOut(BaseModel):
    sql: str
    used_tables: list[str] = Field(default_factory=list)
    used_columns: list[str] = Field(default_factory=list)
    params_used: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)


def assemble(st: dict[str, Any], budget_chars: int = 9000) -> str:
    """Ghép prompt theo tầng ưu tiên; khi vượt ngân sách thì cắt tầng thấp trước (ví dụ → cột phụ)."""
    slice_ = st["schema_slice"]
    schema_lines = []
    for t in slice_["tables"]:
        cols = ", ".join(f"{c['name']} {c['type']}" for c in t["columns"])
        schema_lines.append(f"{t['table']} (grain: {', '.join(t['grain']) or '?'}): {cols}")
    jp = st.get("join_plan") or {}
    joins = [f"{e['child']} JOIN {e['parent']} ON {e['on']}" for e in jp.get("edges", [])]
    vl = st.get("values") or {}
    tc = st["time_ctx"].get("main")
    parts = [
        ("schema", "\n".join(schema_lines)),
        ("join_paths", "\n".join(joins) or "không cần join"),
        ("join_hints", "\n".join(jp.get("hints", [])) + (f"\nKhung CTE gợi ý:\n{jp['cte']}" if jp.get("cte") else "")),
        ("value_links", json.dumps([{"column": v["column"], "value": v["value"]} for v in vl.get("value_links", [])], ensure_ascii=False)),
        ("params", json.dumps(vl.get("param_links", []), ensure_ascii=False)),
        ("time", json.dumps({"start": tc["start"], "end": tc["end"], "label": tc["label"]}, ensure_ascii=False) if tc else "không có"),
        ("metric_context", st.get("metric_context") or ""),
        ("examples", "\n\n".join(f"-- {e['question']}\n{e['sql']}" for e in st.get("exemplars", []))),
    ]
    body = "\n".join(f"<{k}>\n{v}\n</{k}>" for k, v in parts if v)
    while len(body) > budget_chars and st.get("exemplars"):
        st["exemplars"] = st["exemplars"][:-1]
        return assemble(st, budget_chars)
    return f"{body}\n<question>{wrap_data(st['rewritten_question'])}</question>"


def check_output(out: SqlOut, st: dict[str, Any], cat) -> list[str]:
    """Kiểm cột bịa so với catalog và tham số :pN."""
    problems = []
    try:
        tree = sqlglot.parse_one(out.sql, read="postgres")
    except sqlglot.errors.ParseError as e:
        return [f"SQL không phân tích được: {str(e).splitlines()[0][:120]}"]
    for t in tree.find_all(exp.Table):
        full = f"{t.db}.{t.name}" if t.db else t.name
        if t.db and not cat.has_table(full) and not any(c.alias_or_name == t.name for c in tree.find_all(exp.CTE)):
            problems.append(f"Bảng không có trong catalog: {full}")
    want = {p["param"] for p in (st.get("values") or {}).get("param_links", [])}
    for p in want:
        if p not in out.sql:
            problems.append(f"Thiếu tham số {p} trong SQL")
    for v in ((st.get("values") or {}).get("params") or {}).values():
        if str(v) in out.sql:
            problems.append("SQL chứa giá trị nhạy cảm thay vì tham số")
    return problems


def generate(st: dict[str, Any], cat, role: str = "fast", repair: dict[str, Any] | None = None) -> dict[str, Any]:
    gw = get_gateway()
    prompt = STATIC_PREFIX + "\n\n" + assemble(st)
    if repair:
        prompt += (f"\n<previous_sql>\n{repair['sql']}\n</previous_sql>\n<verifier_findings>\n"
                   f"{json.dumps(repair['findings'], ensure_ascii=False)}\n</verifier_findings>\n"
                   "Sửa câu SQL trước để hết các lỗi trên, giữ nguyên ý câu hỏi.")
    r = gw.chat_json(role, "fix_sql" if repair else "generate_sql", prompt, SqlOut, max_tokens=900)
    out: SqlOut = r.data
    out.sql = out.sql.strip().rstrip(";")
    problems = check_output(out, st, cat)
    return {"sql": out.sql, "assumptions": out.assumptions, "used_columns": out.used_columns, "problems": problems,
            "usage": {"provider": r.provider, "model": r.model, "tokens": r.tokens_in + r.tokens_out, "cost_usd": r.cost_usd,
                      "ms": r.ms, "retries": r.retries, "prompt": prompt[-1500:], "raw": r.raw[:1500]}}


def classify_findings(findings: list[dict[str, Any]]) -> dict[str, Any]:
    """Mã lỗi để chọn cách sửa: missing (V01 thiếu bảng/cột) | rule (sửa được bằng luật) | logic."""
    bad = [f for f in findings if f["severity"] not in ("info",) and f["rule"].startswith("V")]
    missing = [f for f in bad if f["rule"] == "V01"]
    names = []
    for f in missing:
        m = re.findall(r"[“\"]([^”\"]+)[”\"]", f["message_vi"])
        names += [x.replace("Unknown column: ", "").replace("Unknown table: ", "") for x in m]
    kind = "missing" if missing else "rule" if bad and all(f["rule"] in ("V03", "V05") and f.get("fix") for f in bad) else "logic"
    return {"kind": kind, "missing": names, "rules": [f["rule"] for f in bad]}


def available() -> bool:
    return get_gateway().available("fast")


__all__ = ["generate", "classify_findings", "available", "GatewayUnavailable"]
