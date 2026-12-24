"""Trả lời bằng chữ cho các lượt không phải hỏi số (T1): explain, why, chat, other.

Nguyên tắc: dữ kiện lấy từ dữ liệu thật (SQL, định nghĩa chỉ số, kết quả truy vấn); LLM chỉ diễn đạt. Mọi con số và đoạn
trích LLM viết ra phải có trong dữ kiện, sai thì bỏ bản LLM và dùng bản soạn sẵn.

explain  khía cạnh rõ (cách tính, nguồn, kỳ) → đọc thẳng, 0 LLM. Câu kiểu "có tính X không" → LLM trả lời chỉ từ
         dữ kiện, kèm trích dẫn nguyên văn; trích dẫn không có trong dữ kiện thì bỏ.
why      chạy chỉ số theo kỳ này/kỳ trước, theo tháng, theo từng chiều (SQL dựng từ định nghĩa, chạy song song) → tìm
         chỗ thay đổi mạnh nhất → LLM tóm tắt. Không có chỉ số thì nói rõ và gợi ý.
chat     chào, cảm ơn, hỏi khả năng → câu soạn sẵn. Câu khác về agent → LLM với thông tin thật của hệ thống.
other    LLM trả lời ngắn, không đưa số không có trong ngữ cảnh.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel

from lvda.agent.nlu import strip_accents
from lvda.rag.gateway import GatewayUnavailable, get_gateway, wrap_data

Usage = dict[str, Any]
NUM = re.compile(r"\d[\d.,]*\d|\d")


def _nums(text: str) -> set[str]:
    return {n.rstrip(".,") for n in NUM.findall(text or "")}


def _unsupported(text: str, *sources: str) -> list[str]:
    allowed: set[str] = set()
    for s in sources:
        allowed |= _nums(s)
    return [n for n in _nums(text) if n not in allowed]


def _usage(r) -> Usage:
    return {"provider": r.provider, "model": r.model, "tokens": r.tokens_in + r.tokens_out, "cost_usd": r.cost_usd}


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


# ================================================================== explain
def _parse(sql: str):
    import sqlglot

    try:
        return sqlglot.parse_one(sql, read="postgres")
    except Exception:  # noqa: BLE001
        return None


def sql_facts(sql: str) -> dict[str, Any]:
    """Phép tính, bộ lọc, nhóm, bảng của một câu SQL."""
    from sqlglot import exp

    tree = _parse(sql) if sql else None
    if tree is None:
        return {"measures": [], "where": [], "group_by": [], "tables": []}
    measures = [s.sql(dialect="postgres") for s in tree.selects if s.find(exp.AggFunc)]
    where: list[str] = []
    for w in tree.find_all(exp.Where):
        parts = list(w.this.flatten()) if isinstance(w.this, exp.And) else [w.this]
        where += [p.sql(dialect="postgres") for p in parts]
    group = tree.args.get("group")
    ctes = {c.alias_or_name for c in tree.find_all(exp.CTE)}
    tables: list[str] = []
    for t in tree.find_all(exp.Table):
        name = ".".join(x for x in (t.db, t.name) if x)
        if t.name not in ctes and name not in tables:
            tables.append(name)
    return {"measures": measures, "where": where, "group_by": [g.sql(dialect="postgres") for g in group.expressions] if group else [],
            "tables": tables}


def explain_facts(database_id: int, prev: dict[str, Any]) -> dict[str, Any]:
    from lvda.metrics import get_metric
    from lvda.profile import data_range, range_label

    ans = prev.get("answer") or {}
    it = prev.get("interpretation") or {}
    m = get_metric(database_id, prev["metric_id"]) if prev.get("metric_id") else None
    f: dict[str, Any] = {"question": prev.get("question"), "answer": ans.get("text"), "sql": prev.get("final_sql") or "",
                         **sql_facts(prev.get("final_sql") or ""), "assumptions": ans.get("assumptions") or [],
                         "verdict": prev.get("final_verdict")}
    res = prev.get("result") or {}
    if isinstance(res, dict) and res.get("rows"):
        # bảng kết quả thật (tới 30 dòng): câu tóm tắt chỉ nêu cao nhất/thấp nhất, thiếu dòng này thì “2024 và 2025 có bằng
        # nhau không” bị trả lời là không, trái với chính bảng đã trả
        rows = res["rows"]
        f["result"] = {"columns": res.get("columns"), "rows": rows[:30], "total_rows": len(rows)}
    if m:
        from lvda.rag.engineer import FORMAT_VI

        fmt = FORMAT_VI.get(m.get("format") or "", "số")
        f["unit"] = f"{m['unit']} ({fmt})" if m.get("unit") else fmt
        f["metric"] = {"name": m["name_vi"], "version": m.get("current_version") or m.get("version"),
                       "description": (m.get("description") or "").rstrip(". "),
                       "formula": sql_facts(m.get("canonical_sql") or "")["measures"],
                       "required_filters": [f"{x['column']} {x.get('op', '=')} {x['value']}" for x in m.get("required_filters") or []]}
    tm = it.get("time") or {}
    from lvda.catalog import catalog_for
    from lvda.rag.generate import time_filtered

    f["time_filtered"] = bool(tm.get("start")) or bool(f["sql"] and time_filtered(f["sql"], catalog_for(database_id)))
    r = data_range(database_id)
    f["period"] = (f"{tm['label']} (từ {tm['start']} đến trước {tm['end']})" if tm.get("start") else tm.get("label")) or \
        ("toàn bộ dữ liệu" + (f", từ {range_label(r)}" if r else ""))
    fr = ans.get("freshness")
    if isinstance(fr, dict):
        f["freshness"] = fr.get("max") or fr.get("latest") or fr.get("label")
    # bảng SQL đọc có dữ liệu tới ngày nào: kỳ của câu trước có thể kéo quá ngày đó (“đến trước 01/01/2027” khi đơn chỉ tới
    # 26/09/2026)
    from lvda.rag import retrieve

    cat = catalog_for(database_id)
    until = []
    for t in f["tables"][:3]:
        last = retrieve.latest(cat, t) if t in cat.columns else None
        if last and (not tm.get("end") or last.isoformat() < tm["end"]):
            until.append(f"Bảng {t.split('.', 1)[-1]} chỉ có dữ liệu tới {last.strftime('%d/%m/%Y')}.")
    f["data_until"] = until
    src = [s if isinstance(s, str) else s.get("table") or s.get("name") for s in ans.get("sources") or []]
    f["lineage"] = [s for s in src if s and s not in f["tables"]][:6]
    return f


def _sum_note(f: dict[str, Any]) -> str:
    """“Sao tổng không bằng 100%”: các số trong bảng là tỷ lệ (hay trung bình) tính RIÊNG trong từng nhóm, mẫu số là chính nhóm
    đó, không phải phần của một tổng chung; nên cộng các nhóm lại không ra 100% (hay ra tổng) là đúng."""
    calc = "; ".join(f.get("measures") or [])
    groups = ", ".join(f.get("group_by") or []) or "từng nhóm"
    ratio = bool(re.search(r"/|avg\(|rate|ty_le|ti_le|percent|ratio", calc, re.I)) or (f.get("unit") in ("%", "percent"))
    if ratio:
        return (f"Mỗi số là tỷ lệ tính riêng trong từng nhóm ({groups}): tử số và mẫu số đều chỉ gồm các dòng của nhóm đó"
                + (f" (phép tính: {calc})" if calc else "") + ". Đó không phải phần trăm của một tổng chung, nên cộng các nhóm lại "
                "không ra 100%. Muốn xem mỗi nhóm chiếm bao nhiêu phần của tổng thì hỏi tỷ trọng, ví dụ “mỗi nhóm chiếm bao nhiêu "
                "% số đơn hủy”.")
    return ("Các số trong bảng là giá trị của từng nhóm" + (f" (phép tính: {calc})" if calc else "") + ". Nếu bảng chỉ có một phần "
            "các nhóm (top N) hoặc một đơn hàng thuộc nhiều nhóm thì cộng lại sẽ không bằng tổng chung.")


def _explain_template(kind: str, f: dict[str, Any]) -> str:
    m = f.get("metric")
    calc = "; ".join(f["measures"]) or None
    lines: list[str] = []
    if kind == "how":
        if m:
            lines.append(f"Câu trước dùng chỉ số chuẩn {m['name']} (v{m['version']}): {m['description'] or 'chưa có mô tả'}.")
            lines.append("SQL được dựng tự động từ định nghĩa này, không qua LLM.")
        else:
            lines.append("Chưa có chỉ số chuẩn cho câu này nên agent tự viết SQL từ schema, vì vậy kết quả cao nhất là Vàng.")
        if calc:
            lines.append(f"Phép tính: {calc}.")
        if f["where"]:
            lines.append("Điều kiện lọc: " + "; ".join(f["where"]) + ".")
        if f["group_by"]:
            lines.append("Chia nhóm theo: " + ", ".join(f["group_by"]) + ".")
    elif kind == "source":
        if f["tables"]:
            lines.append("Số liệu lấy từ bảng " + ", ".join(f["tables"]) + ".")
        if f["lineage"]:
            lines.append("Truy ngược về nguồn: " + ", ".join(f["lineage"]) + ".")
    elif kind == "period":
        lines.append(f"Câu trước tính cho {f['period']}.")
        if f.get("freshness"):
            lines.append(f"Dữ liệu mới nhất: {f['freshness']}.")
        lines += f.get("data_until") or []
    elif kind == "sum":
        lines.append(_sum_note(f))
    elif kind == "unit":
        lines.append(f"Đơn vị: {f['unit']}, theo định nghĩa chỉ số {m['name']}." if m and f.get("unit")
                     else "Câu trước không dùng chỉ số chuẩn nên không có đơn vị khai báo sẵn; xem tên cột trong SQL bên dưới.")
    else:  # filter, hoặc LLM không dùng được: đưa đủ phép tính và bộ lọc để người dùng tự đối chiếu
        if calc:
            lines.append(f"Phép tính của câu trước: {calc}.")
        lines.append(("Điều kiện lọc: " + "; ".join(f["where"]) + ".") if f["where"] else "Câu trước không có điều kiện lọc nào.")
        lines += [f"Giả định: {a.rstrip('.')}." for a in f["assumptions"][:3]]
    return " ".join(lines)


class _Grounded(BaseModel):
    answer: str
    quotes: list[str] = []
    enough: bool = True


# "đây là tổng khách hàng trong tết hay tổng khách hàng": hỏi kết quả trước là cách hiểu nào → trả lời thẳng một vế
EITHER_LEAD = re.compile(r"^(?:(?:vay|the|vay thi|the thi|cho hoi)\s+)?(?:(?:day|do|cai nay|cai do|so nay|so do|con so nay|"
                         r"con so do|ket qua nay|ket qua do|ket qua tren|no|5\.000)\s+)?(?:la|co phai la|phai la|tinh)\s+")
TAIL = re.compile(r"\s*(?:vay|the|a|nhi|nhe|ha|chu|z)?\s*[?.!]*\s*$")
TIME_WORD = re.compile(r"\b(thang|nam|quy|tuan|ngay|tet|le|dip|hom|ky|mua|trong \w+ \d|\d{1,2}/\d{4})\b")


def either(text: str) -> tuple[str, str] | None:
    """(vế A, vế B) của câu "đây là A hay B"; None nếu không phải dạng này. JEV quyết câu có phải dạng này không (khi đủ
    chắc); luật chỉ còn để tách hai vế."""
    from lvda.rag import cues
    from lvda.rag.m0 import normalize

    kind = cues.get(text, "kind")
    if kind is not None and kind != "either":
        return None
    norm, a = normalize(text)
    lead = EITHER_LEAD.match(a)
    i = a.find(" hay ", lead.end() if lead else 0)
    if not lead or i < 0:
        return None
    j = i + len(" hay ")
    if a[j:].startswith("la "):
        j += 3
    x = norm[lead.end():i].strip(" ,")
    y = norm[j:]
    y = y[:len(y) - len(TAIL.search(a[j:]).group(0))].strip(" ,") if TAIL.search(a[j:]) else y.strip(" ,")
    if not x or not y or len(x.split()) > 14 or len(y.split()) > 14:
        return None
    return x, y


def _which(f: dict[str, Any], x: str, y: str) -> tuple[str | None, Usage]:
    """Vế nào đúng với câu trả lời trước. Khác nhau ở thời gian thì xét SQL có lọc thời gian không (tất định); không thì
    hỏi JEV (chọn một trong hai), rồi LLM."""
    from lvda.rag import decision
    from lvda.rag.understand import _q

    if _differs_in_time(x, y):
        tx = bool(TIME_WORD.search(strip_accents(x)))
        return ("a" if tx else "b") if f.get("time_filtered") else ("b" if tx else "a"), {}
    state = {k: f.get(k) for k in ("question", "answer", "sql", "period", "where", "measures") if f.get(k)}
    r = decision.jev_ask(state, {"which": _q("choice", "Con số trong câu trả lời trước là cái nào?",
                                             {"a": x, "b": y, "neither": "không phải cả hai"})})
    a = (r or {}).get("answers", {}).get("which")
    if a and a["p"] >= 0.7:
        return (None if a["value"] == "neither" else a["value"]), {"provider": "jev", "tokens": r["tokens"], "cost_usd": r["cost_usd"]}
    try:
        g = get_gateway().chat_json("fast", "explain_which",
                                    "Dựa CHỈ trên dữ kiện của câu trả lời trước (SQL, kỳ, bộ lọc), con số đó là vế a hay vế b? "
                                    f"Không khớp vế nào thì neither.\nDữ kiện: {wrap_data(state)}\na: {wrap_data(x)}\nb: {wrap_data(y)}",
                                    _Which, max_tokens=60)
    except GatewayUnavailable:
        return None, {}
    return (None if g.data.choice == "neither" else g.data.choice), _usage(g)


class _Which(BaseModel):
    choice: Literal["a", "b", "neither"]


def _differs_in_time(x: str, y: str) -> bool:
    return bool(TIME_WORD.search(strip_accents(x))) != bool(TIME_WORD.search(strip_accents(y)))


def explain(database_id: int, text: str, prev: dict[str, Any]) -> tuple[dict[str, Any], Usage]:
    from lvda.rag.turn import aspect

    from lvda.rag import cues

    f = explain_facts(database_id, prev)
    strict = cues.structural()  # V1: the aspect is the understanding's `explain`, no reading of the question's words
    pair = None if strict else either(text)
    if pair:
        x, y = pair
        pick, use = _which(f, x, y)
        base = {"headline": None, "sql": f["sql"] or None, "based_on": prev.get("question"), "aspect": "either"}
        if pick:
            chosen, other = (x, y) if pick == "a" else (y, x)
            if _differs_in_time(x, y):
                why = (f"Câu trước tính cho {f['period']}." if f.get("time_filtered") else
                       "Câu trước không lọc theo thời gian nên tính trên toàn bộ dữ liệu.")
            else:
                why = _explain_template("filter", f)
            return {**base, "text": f"Đây là {chosen}. {why}", "suggestions": [other[:1].upper() + other[1:]]}, use
    # khía cạnh (kỳ, nguồn, cách tính, đơn vị, bộ lọc): JEV đọc theo nghĩa; JEV không chắc thì so với câu mẫu như cũ.
    # Có khía cạnh thì trả lời bằng khuôn dựng từ SQL, không gọi LLM
    about = cues.get(text, "about")
    kind = about if about and about != "other" else ("other" if strict else aspect(text))
    base = {"headline": None, "sql": f["sql"] or None, "based_on": prev.get("question"), "aspect": kind}
    if kind in ("how", "source", "period", "unit", "sum"):
        return {**base, "text": _explain_template(kind, f)}, {}
    facts = {k: v for k, v in f.items() if v not in (None, [], "")}
    try:
        r = get_gateway().chat_json(
            "fast", "explain_answer",
            "Trả lời câu hỏi của người dùng về câu trả lời trước, CHỈ dựa trên dữ kiện (SQL, định nghĩa, giả định, bảng kết quả "
            "result). Câu hỏi về giá trị của các dòng (hai năm có bằng nhau không, nhóm nào cao hơn) thì đọc đúng các dòng trong "
            "result, không suy từ câu tóm tắt. "
            "Trả lời ngắn, tối đa 3 câu, tiếng Việt, đi thẳng vào có/không nếu câu hỏi là có/không. "
            "quotes: các đoạn trích NGUYÊN VĂN từ dữ kiện làm căn cứ (ví dụ một điều kiện WHERE hoặc một phép tính). "
            "Nếu dữ kiện không đủ để trả lời chắc chắn thì enough=false và nói rõ thiếu gì.\n"
            f"Dữ kiện: {wrap_data(facts)}\nCâu hỏi: {wrap_data(text)}", _Grounded, max_tokens=400)
    except GatewayUnavailable:
        return {**base, "text": _explain_template("filter", f)}, {}
    dump = _squash(json.dumps(facts, ensure_ascii=False, default=str))
    quotes = [q for q in r.data.quotes if q.strip()]
    bad_quote = [q for q in quotes if _squash(q) not in dump]
    bad_num = _unsupported(r.data.answer, json.dumps(facts, ensure_ascii=False, default=str), text)
    use = _usage(r) | {"unsupported_numbers": bad_num, "bad_quotes": bad_quote}
    if bad_quote or bad_num or not r.data.answer.strip():
        # LLM trích sai hoặc đưa số không có trong dữ kiện: không dùng, trả dữ kiện gốc
        return {**base, "text": _explain_template("filter", f), "aspect": "filter"}, use
    out = r.data.answer.strip()
    if not r.data.enough:
        out += " " + _explain_template("filter", f)
    return {**base, "text": out, "quotes": quotes[:4]}, use


# ================================================================== thắc mắc / nghi kết quả của một lượt có SQL tự viết
def probes(database_id: int, sql: str, role: str = "viewer") -> list[dict[str, Any]]:
    """Truy vấn kiểm trên chính các quy ước mà SQL tự đặt ra: mỗi cột kết quả dựng bằng CASE thì đếm phân bố của biểu thức
    mà CASE dựa vào, trên bảng gốc. Ví dụ “giới tính = chữ số đầu của national_id chẵn/lẻ” → đếm giá trị của biểu thức đó,
    thấy mọi dòng cùng một giá trị. Xét theo cấu trúc SQL; viewer không thấy giá trị suy từ cột cá nhân."""
    import sqlglot
    from sqlglot import exp

    from lvda.catalog import catalog_for
    from lvda.rag import execute

    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return []
    cat = catalog_for(database_id)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sel in tree.find_all(exp.Select):
        src = sel.args.get("from")
        tbl = src.this if src else None
        if not isinstance(tbl, exp.Table) or not tbl.db:
            continue
        full = f"{tbl.db}.{tbl.name}"
        for e in sel.expressions:
            case = (e.this if isinstance(e, exp.Alias) else e)
            if not isinstance(case, exp.Case):
                continue
            for cond in case.args.get("ifs") or []:
                c = cond.this
                target = c.this if isinstance(c, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)) else c
                cols = list(target.find_all(exp.Column))
                key = target.sql(dialect="postgres")
                if not cols or key in seen:
                    continue
                seen.add(key)
                pii = [f"{full}.{x.name}" for x in cols if f"{full}.{x.name}" in cat.pii]
                q = (f"SELECT {key} AS gia_tri, COUNT(*) AS so_dong FROM {full} AS {tbl.alias_or_name} "
                     "GROUP BY 1 ORDER BY 2 DESC LIMIT 10")
                res, err = execute.run(q)
                if err or not res:
                    continue
                total = sum(int(r[1]) for r in res["rows"])
                if pii and role != "engineer":
                    vals = f"{len(res['rows'])} giá trị khác nhau trên {total:,} dòng".replace(",", ".")
                else:
                    vals = "; ".join(f"{r[0]}: {int(r[1]):,} dòng".replace(",", ".") for r in res["rows"][:5])
                out.append({"label": f"Kiểm {key} trên {tbl.name}", "sql": q, "distinct": len(res["rows"]), "total": total,
                            "pii": pii, "fact": f"Biểu thức {key} trên bảng {tbl.name} ({total:,} dòng)".replace(",", ".")
                                                + f" cho: {vals}" + (". Biểu thức này dựa trên cột dữ liệu cá nhân" if pii else "")})
                if len(out) >= 3:
                    return out
    return out


def challenge(database_id: int, text: str, prev: dict[str, Any], role: str = "viewer") -> tuple[dict[str, Any], Usage]:
    """Người dùng thắc mắc hay nghi kết quả của một lượt (“tại sao không có nam”). Giải thích từ SQL, giả định, kết quả và
    truy vấn kiểm trên dữ liệu thật; nói thẳng khi cách tính dựa trên quy ước không có căn cứ. Không chạy lại số liệu."""
    from lvda.rag import execute

    f = explain_facts(database_id, prev)
    checks = probes(database_id, prev.get("final_sql") or "", role)
    one = execute.single_valued(prev.get("result"), prev.get("final_sql") or "", {})
    facts: dict[str, Any] = {k: f[k] for k in ("question", "answer", "sql", "assumptions", "where", "group_by", "period", "result")
                             if f.get(k) not in (None, [], "")}
    if checks:
        facts["kết quả truy vấn kiểm"] = [c["fact"] for c in checks]
    if one:
        facts["cột chỉ có một giá trị"] = f"cột {one['column']} chỉ có giá trị {one['value']} ở mọi dòng của kết quả"
    base = {"headline": None, "sql": f["sql"] or None, "based_on": prev.get("question"), "aspect": "challenge",
            "evidence": [c["fact"] for c in checks] or None, "queries": [{"label": c["label"], "sql": c["sql"]} for c in checks] or None}
    lines = [f"Câu trước tính như sau: {'; '.join(a.rstrip('.') for a in f['assumptions'][:3])}." if f["assumptions"] else
             _explain_template("how", f)]
    lines += [c["fact"] + "." for c in checks]
    if one:
        lines.append(f"Vì vậy cột {one['column']} chỉ có một giá trị ({one['value']}) ở mọi dòng.")
    fallback = {**base, "text": " ".join(lines)}
    try:
        r = get_gateway().chat_json(
            "fast", "challenge_answer",
            "Người dùng thắc mắc hoặc nghi kết quả của câu trả lời trước. Giải thích ngắn (tối đa 3 câu, tiếng Việt) vì sao kết quả "
            "ra như vậy, CHỈ dựa trên dữ kiện: SQL, giả định, kết quả, kết quả truy vấn kiểm. Nếu cách tính dựa trên một quy ước "
            "tự đặt không có căn cứ trong dữ liệu (tự suy một thuộc tính từ cột khác, đoán ý nghĩa của mã) thì nói thẳng con số "
            "không đáng tin và dữ liệu đang thiếu gì. quotes: đoạn trích NGUYÊN VĂN từ dữ kiện làm căn cứ.\n"
            f"Dữ kiện: {wrap_data(facts)}\nCâu người dùng: {wrap_data(text)}", _Grounded, max_tokens=400)
    except GatewayUnavailable:
        return fallback, {}
    dump = json.dumps(facts, ensure_ascii=False, default=str)
    bad = _unsupported(r.data.answer, dump, text) + [q for q in r.data.quotes if q.strip() and _squash(q) not in _squash(dump)]
    use = _usage(r) | {"unsupported": bad}
    if bad or not r.data.answer.strip():
        return fallback, use
    return {**base, "text": r.data.answer.strip(), "quotes": [q for q in r.data.quotes if q.strip()][:4]}, use


# ================================================================== why
def _full_month_before(d: date) -> tuple[date, date]:
    """Tháng trọn vẹn gần nhất tính tới ngày d (dữ liệu tháng cuối thường chưa đủ ngày)."""
    first = date(d.year, d.month, 1)
    if (d + timedelta(days=1)).month != d.month:
        return first, (d + timedelta(days=1))
    e = first
    s = date(e.year - (e.month == 1), 12 if e.month == 1 else e.month - 1, 1)
    return s, e


def _dims_for(database_id: int, m: dict[str, Any]) -> list[str]:
    from lvda.agent.metric_sql import DIM_EXPR, supports
    from lvda.catalog import is_catalog_only

    if is_catalog_only(database_id):
        return []  # warehouse khác: bộ dựng SQL chỉ chia được theo tháng
    allowed = set(m.get("allowed_dimensions") or DIM_EXPR)
    return [d for d in DIM_EXPR if d in allowed and supports(m, d)][:3]


def _value(res: dict[str, Any] | None) -> float | None:
    if not res or not res["rows"]:
        return None
    v = res["rows"][0][-1]
    return float(v) if isinstance(v, (int, float)) else None


def _pct(a: float | None, b: float | None) -> str | None:
    if a is None or not b:
        return None
    p = (a - b) / abs(b) * 100
    return f"{'+' if p >= 0 else '−'}{abs(p):.1f}%".replace(".", ",")


COMPOSITION = re.compile(r"\b(den tu|nguon nao|tu dau ma co|dong gop|co cau|chiem bao nhieu|phan bo|chu yeu (?:tu|o|la)|"
                         r"gom nhung|nhom nao (?:nhieu|lon)|phan lon)\b")


def _additive(m: dict[str, Any]) -> bool:
    """Chỉ số cộng được (SUM/COUNT, không chia): phần đóng góp của từng nhóm cộng lại bằng tổng."""
    sql = (m.get("canonical_sql") or "").upper()
    head = sql.split(" FROM ", 1)[0]
    return bool(re.search(r"\b(SUM|COUNT)\(", head)) and "/" not in head and "AVG(" not in head


def _pct_s(x: float) -> str:
    return f"{abs(x):.0f}%" if abs(x) >= 10 else f"{abs(x):.1f}%".replace(".", ",")


def _signed(v: float, fv) -> str:
    return ("+" if v >= 0 else "−") + fv(abs(v))


def drilldown(database_id: int, m: dict[str, Any], period: dict[str, Any], mode: str = "change") -> dict[str, Any]:
    """Chạy chỉ số theo kỳ này/kỳ trước, theo tháng và theo chiều (SQL dựng từ định nghĩa, chạy song song), rồi tính sẵn
    insight: mức đóng góp của từng nhóm vào thay đổi, so sánh theo ngày khi kỳ chưa đủ dữ liệu, cơ cấu kỳ hiện tại.
    mode="change": vì sao tăng/giảm. mode="composition": con số đến từ đâu."""
    from lvda.agent.answer import _label, format_value
    from lvda.agent.nlu import DIMENSIONS
    from lvda.profile import data_range
    from lvda.rag import execute, m0
    from lvda.rag.m2_m3 import compile_sql

    fmt, unit, name = m.get("format", "number"), m.get("unit") or "", m["name_vi"]
    fv = lambda v: format_value(v, fmt, unit)  # noqa: E731
    additive = _additive(m)
    prev_p = m0._shift(period, "pop")
    start, end = date.fromisoformat(period["start"]), date.fromisoformat(period["end"])
    dims = _dims_for(database_id, m)
    top = {"n": 30, "order": "desc"}
    jobs: dict[str, str] = {"now": compile_sql(m, {"time": period}, [])[0], "before": compile_sql(m, {"time": prev_p}, [])[0]}
    if mode == "change":
        series_t = {"start": m0._add_months(end, -12).isoformat(), "end": period["end"]}
        jobs["series"] = compile_sql(m, {"time": series_t, "dimension": "month"}, [])[0]
    for d in dims:
        jobs[f"{d}:now"] = compile_sql(m, {"time": period, "dimension": d, "top": top}, [])[0]
        if mode == "change":
            jobs[f"{d}:before"] = compile_sql(m, {"time": prev_p, "dimension": d, "top": top}, [])[0]
    with ThreadPoolExecutor(min(8, len(jobs))) as ex:
        futs = {k: ex.submit(execute.run, sql) for k, sql in jobs.items()}
        res = {k: f.result()[0] for k, f in futs.items()}

    def groups(key: str) -> dict[str, float]:
        return {str(r[0]): float(r[-1]) for r in (res.get(key) or {}).get("rows", []) if isinstance(r[-1], (int, float))}

    facts: list[str] = []
    insights: list[dict[str, Any]] = []  # {score, text}: xếp theo mức giải thích được
    now, before = _value(res["now"]), _value(res["before"])
    if now is None:
        return {"facts": [f"Không có dữ liệu {name.lower()} cho {period['label']}."], "insights": [], "queries": [], "dims": [],
                "period": period, "previous": prev_p, "headline_fact": None}
    delta = now - before if before is not None else None
    ch = _pct(now, before)
    if mode == "composition" or not ch:
        head = f"{name} {period['label']}: {fv(now)}."
    else:  # kèm sẵn mức chênh để LLM không phải tự tính (số tự tính bị bộ chặn số loại)
        head = f"{name} {period['label']}: {fv(now)}, {prev_p['label']}: {fv(before)} ({ch}, {_signed(delta, fv)})."
    facts.append(head)

    # kỳ chưa đủ ngày dữ liệu: so theo ngày để tách phần "thấp vì thiếu ngày"
    r = data_range(database_id)
    if r and r["end"] < end - timedelta(days=1) and additive and before:
        have = (min(end, r["end"] + timedelta(days=1)) - start).days
        full = (end - start).days
        pstart, pend = date.fromisoformat(prev_p["start"]), date.fromisoformat(prev_p["end"])
        per_now, per_before = now / max(have, 1), before / max((pend - pstart).days, 1)
        dch = _pct(per_now, per_before)
        txt = (f"Dữ liệu {period['label']} mới có {have}/{full} ngày (tới {r['end'].strftime('%d/%m/%Y')}). "
               f"Tính bình quân mỗi ngày: {fv(per_now)} so với {fv(per_before)} ({dch}).")
        facts.append(txt)
        insights.append({"score": 1e9, "text": txt})

    if mode == "change" and "series" in res:
        rows = [(row[0], float(row[-1])) for row in (res["series"] or {}).get("rows", []) if isinstance(row[-1], (int, float))]
        if len(rows) >= 4:
            vals = [v for _, v in rows[:-1]]
            avg = sum(vals) / len(vals)
            hi = max(rows, key=lambda x: x[1])
            facts.append(f"12 tháng gần đây: trung bình {fv(avg)}/tháng, cao nhất {_label(hi[0])} ({fv(hi[1])}).")
            if avg:
                insights.append({"score": abs(now - avg) / abs(avg) * 0.5,
                                 "text": f"So với trung bình 12 tháng ({fv(avg)}), {period['label']} {_pct(now, avg)}."})

    for d in dims:
        label = DIMENSIONS[d]["label"].lower()
        a = groups(f"{d}:now")
        if not a:
            continue
        if mode == "composition":
            total = sum(a.values()) if additive else None
            ranked = sorted(a.items(), key=lambda x: -x[1])[:3]
            if additive and total:
                shares = [(g, v / total * 100) for g, v in ranked]
                top3 = sum(s for _, s in shares)
                txt = f"Theo {label}: " + ", ".join(f"{g} {_pct_s(sh)}" for g, sh in shares) + f" (3 nhóm đầu chiếm {_pct_s(top3)})."
                insights.append({"score": shares[0][1], "text": txt})
            else:
                txt = f"Theo {label}: " + ", ".join(f"{g} {fv(v)}" for g, v in ranked) + "."
                insights.append({"score": 0, "text": txt})
            facts.append(txt)
            continue
        b = groups(f"{d}:before")
        moves = sorted(((g, a.get(g, 0.0) - b.get(g, 0.0)) for g in set(a) | set(b)), key=lambda x: x[1])
        if not moves or delta is None or delta == 0:
            continue
        same = [x for x in (moves if delta < 0 else list(reversed(moves))) if (x[1] < 0) == (delta < 0)][:2]
        against = [x for x in (list(reversed(moves)) if delta < 0 else moves) if (x[1] < 0) != (delta < 0)][:1]
        if additive:
            parts = [f"{g} {_signed(v, fv)} ({_pct_s(v / delta * 100)} mức {'giảm' if delta < 0 else 'tăng'})" for g, v in same]
            score = abs(same[0][1] / delta * 100) if same else 0
        else:
            parts = [f"{g} {fv(b.get(g, 0))} → {fv(a.get(g, 0))}" for g, _ in same]
            score = 0
        if against:
            g, v = against[0]
            parts.append(f"ngược chiều: {g} {_signed(v, fv) if additive else fv(b.get(g, 0)) + ' → ' + fv(a.get(g, 0))}")
        txt = f"Theo {label}: " + "; ".join(parts) + "."
        facts.append(txt)
        insights.append({"score": score, "text": txt, "dim": d})

    insights.sort(key=lambda x: -x["score"])
    chart_data = None
    best = next((i["dim"] for i in insights if i.get("dim")), None)
    if mode == "change" and additive and best and before is not None and delta:
        # cầu nối kỳ trước → kỳ này theo chiều giải thích được nhiều nhất: biểu đồ thác nước, mỗi bước là mức đóng góp
        a, b = groups(f"{best}:now"), groups(f"{best}:before")
        moves = sorted(((g, a.get(g, 0.0) - b.get(g, 0.0)) for g in set(a) | set(b)), key=lambda x: -abs(x[1]))
        top_moves = moves[:6]
        rest = delta - sum(v for _, v in top_moves)
        steps = [{"label": prev_p["label"], "value": before, "type": "total"}]
        steps += [{"label": str(g), "value": v, "type": "delta"} for g, v in top_moves]
        if abs(rest) > abs(delta) * 0.005:
            steps.append({"label": "Khác", "value": rest, "type": "delta"})
        steps.append({"label": period["label"], "value": now, "type": "total"})
        chart_data = {"waterfall": {"steps": steps, "title": f"{name}: {prev_p['label']} → {period['label']} theo "
                                    f"{DIMENSIONS[best]['label'].lower()}", "format": fmt, "unit": unit}}
    elif mode == "composition" and additive and best:
        a = groups(f"{best}:now")
        chart_data = {"composition": {"labels": list(a), "values": list(a.values()), "format": fmt, "unit": unit,
                                      "title": f"{name} {period['label']} theo {DIMENSIONS[best]['label'].lower()}"}}
    queries = [{"label": f"{name} {period['label']}", "sql": jobs["now"]}]
    if mode == "change":
        queries += [{"label": f"{name} {prev_p['label']}", "sql": jobs["before"]}, {"label": f"{name} theo tháng", "sql": jobs["series"]}]
    queries += [{"label": f"{name} {period['label']} theo {DIMENSIONS[d]['label'].lower()}", "sql": jobs[f"{d}:now"]} for d in dims]
    best_dims = [i["dim"] for i in insights if i.get("dim")] or dims
    return {"facts": facts, "insights": insights, "queries": queries, "dims": best_dims, "period": period, "previous": prev_p,
            "headline_fact": head, "mode": mode, "chart_data": chart_data}


class _Insight(BaseModel):
    headline: str
    points: list[str] = []


WHY_PROMPT = """Bạn là chuyên viên phân tích dữ liệu, trả lời người quản lý bận rộn. Dưới đây là dữ kiện ĐÃ TÍNH từ dữ liệu thật.

Viết:
- headline: MỘT câu kết luận, tối đa 25 từ, trả lời thẳng câu hỏi. Nêu điều quan trọng nhất (thay đổi bao nhiêu và chủ yếu do đâu,
  hoặc con số đến chủ yếu từ đâu). Không mở đầu kiểu "Dựa trên dữ liệu", "Theo phân tích".
- points: 2–3 ý, mỗi ý tối đa 20 từ, xếp theo mức ảnh hưởng giảm dần. Mỗi ý phải có tên nhóm cụ thể và con số (mức đóng góp %,
  chênh lệch). Ưu tiên insight: nhóm nào chiếm phần lớn thay đổi, có nhóm nào đi ngược chiều, mức thay đổi thật sau khi tính
  theo ngày nếu kỳ chưa đủ dữ liệu.

Quy tắc:
- Chỉ dùng con số có trong dữ kiện, chép đúng định dạng (dấu chấm, dấu phẩy, đơn vị). Không tự tính số mới.
- Không lặp lại cùng một con số ở headline và points.
- Không đoán nguyên nhân ngoài dữ liệu (mùa vụ, cạnh tranh, marketing…). Nói "tập trung ở", "chủ yếu từ", không nói "do".
- Nếu kỳ chưa đủ ngày dữ liệu, headline phải nói rõ con số thấp một phần vì thiếu ngày, kèm mức so sánh theo ngày.
- Tiếng Việt tự nhiên, ngắn, không dùng từ tiếng Anh nếu có từ Việt."""


def why(database_id: int, text: str, prev: dict[str, Any] | None, metric_id: str | None = None,
        period: dict[str, Any] | None = None) -> tuple[dict[str, Any], Usage]:
    """metric_id, period: what the caller's understanding read (V1); the synonym dictionary and the time parser over the text
    are then not used."""
    from lvda.agent.nlu import DIMENSIONS
    from lvda.metrics import list_metrics
    from lvda.profile import data_range
    from lvda.rag import cues, m0
    from lvda.rag.turn import _ascii

    strict = cues.structural()
    metrics = {m["id"]: m for m in list_metrics(database_id) if m["status"] != "deprecated"}
    a = None if strict else m0.analyze(database_id, text, None)
    named = None if a is None else next((h["id"] for h in a["lexicon_hits"] if h["type"] == "metric" and h["id"] in metrics), None)
    mid = (metric_id if metric_id in metrics else None) or named or (prev or {}).get("metric_id")
    m = metrics.get(mid) if mid else None
    if not m:
        # không có chỉ số chuẩn để tách nhỏ: graph đưa câu sang đường viết SQL (so kỳ, chia nhóm) thay vì từ chối. Trước đây
        # câu “vì sao doanh thu tháng 5 giảm” trên kho chưa có chỉ số bị từ chối kèm gợi ý hỏi lại đúng câu đó
        return {"no_metric": True}, {}
    period = period or (a["time_ctx"].get("main") if a else None) or ((prev or {}).get("interpretation") or {}).get("time")
    if not period or not period.get("start"):
        r = data_range(database_id)
        s, e = _full_month_before(r["end"] if r else date.today())
        period = m0._span("month", s, e)
    ask = cues.get(text, "ask")  # cơ cấu hay mức thay đổi: JEV; không chắc thì luật “đến từ đâu”, “đóng góp”
    comp = ask in ("composition", "share") if ask else (not strict and bool(COMPOSITION.search(_ascii(text))))
    mode = "composition" if comp else "change"
    dd = drilldown(database_id, m, period, mode)
    sug = [f"{m['name_vi']} {period['label']} theo {DIMENSIONS[d]['label'].lower()}" for d in dd["dims"][:2]] or [f"{m['name_vi']} theo tháng"]
    # phân rã chỉ cho biết thay đổi nằm ở nhóm nào; nguyên nhân thật (khuyến mãi, mùa vụ…) không có trong dữ liệu
    caveat = ("Số liệu chỉ cho biết thay đổi nằm ở nhóm nào, chưa phải nguyên nhân: dữ liệu không có khuyến mãi, mùa vụ hay "
              "chiến dịch nên mình không kết luận vì sao")
    base = {"headline": None, "evidence": dd["facts"], "queries": dd["queries"], "suggestions": sug,
            "caveat": caveat if mode == "change" else None, "chart_data": dd.get("chart_data")}
    if not dd["insights"]:
        return {**{k: v for k, v in base.items() if k != "caveat"}, "text": dd["facts"][0], "evidence": dd["facts"][1:]}, {}
    # bản soạn sẵn: câu chính + 3 insight mạnh nhất (đã xếp theo mức giải thích được)
    fallback = {**base, "text": dd["headline_fact"], "points": [i["text"] for i in dd["insights"][:3]]}
    facts = {"câu hỏi": text, "loại": "con số đến từ đâu" if mode == "composition" else "vì sao thay đổi",
             "dữ kiện chính": dd["headline_fact"], "insight đã tính (xếp theo mức ảnh hưởng)": [i["text"] for i in dd["insights"]]}
    try:
        r = get_gateway().chat_json("fast", "why_summary", f"{WHY_PROMPT}\n\nDữ kiện: {wrap_data(facts)}", _Insight,
                                    max_tokens=500, temperature=0.2)
    except GatewayUnavailable:
        return _with_caveat(fallback), {}
    out = [r.data.headline.strip(), *[p.strip() for p in r.data.points if p.strip()][:3]]
    bad = _unsupported(" ".join(out), json.dumps(facts, ensure_ascii=False))
    use = _usage(r) | {"unsupported_numbers": bad}
    if bad or not out[0]:
        return _with_caveat(fallback), use
    return _with_caveat({**base, "text": out[0], "points": out[1:]}), use


def _with_caveat(ans: dict[str, Any]) -> dict[str, Any]:
    """Ý cuối của câu “vì sao”: nói rõ đây là phân rã số liệu, không phải nguyên nhân (người đọc dễ hiểu “chủ yếu từ” là “do”)."""
    c = ans.pop("caveat", None)
    return {**ans, "points": [*(ans.get("points") or []), c]} if c else ans


# ================================================================== hỏi về lịch ("trung thu có bao nhiêu ngày")
CAL_Q = re.compile(r"\b(bao nhieu ngay|may ngay|keo dai|nghi (?:may|bao nhieu)|ngay nao|ngay may|ngay bao nhieu|khi nao|"
                   r"bao gio|luc nao|vao ngay|la ngay|roi vao|ngay gi|thu may|am lich|duong lich)\b")
DATA_WORD = re.compile(r"\b(doanh thu|don|khach|ban|mua|so luong|gia tri|ty le|tang|giam|loi nhuan|chi phi|san pham|hang hoa|"
                       r"bao nhieu (?:don|khach|tien)|tong)\b")


def _rule_vi(rule: dict[str, Any]) -> str:
    t = rule["type"]
    if t == "lunar":
        return f"ngày {rule['day']}/{rule['month']} âm lịch"
    if t == "solar":
        return f"ngày {rule['day']}/{rule['month']}"
    if t == "weekday":
        wd = ["thứ Hai", "thứ Ba", "thứ Tư", "thứ Năm", "thứ Sáu", "thứ Bảy", "Chủ nhật"][rule["weekday"]]
        return f"{wd} thứ {rule['n']} của tháng {rule['month']}" + (f", lùi {rule['shift']} ngày" if rule.get("shift") else "")
    if t == "solar_term":
        return f"ngày mặt trời ở kinh độ {rule['degree']}°, thường rơi vào đầu tháng {rule['month']}"
    if t == "months":
        return f"từ tháng {rule['months'][0]} đến tháng {rule['months'][-1]}"
    if t == "fiscal_year":
        return f"năm bắt đầu từ tháng {rule['start_month']}"
    return "các khoảng ngày đã khai báo"


def calendar_question(database_id: int, text: str) -> dict[str, Any] | None:
    """Câu hỏi về chính một dịp (ngày nào, kéo dài mấy ngày): trả lời từ lịch, không gọi LLM. Gợi ý là câu số liệu trên dịp đó.
    Câu có chữ số liệu ("tết có bao nhiêu đơn") thì None để đi pipeline số liệu."""
    from lvda.rag import calendar_vn as cal
    from lvda.rag.m0 import anchor_now, normalize

    from lvda.rag import cues

    a = normalize(text)[1]
    kind = cues.get(text, "kind")  # hỏi chính dịp lễ hay hỏi số liệu trong dịp: JEV; không chắc thì luật từ khóa
    if not (kind == "calendar" if kind else CAL_Q.search(a) and not DATA_WORD.search(a)):
        return None
    hit = cal.detect(a, cal.events(database_id))  # tên dịp lấy từ lịch đã khai báo (tra tên, không phải hiểu nghĩa)
    if not hit:
        return None
    ev = cal.events(database_id)[hit[0]]
    rule = ev["rule"]
    lines = [f"{ev['name']} là {_rule_vi(rule)}" + (f", kéo dài {rule['days']} ngày." if rule.get("days", 1) > 1 else ".")]
    if rule.get("holiday"):
        b, n = rule["holiday"]
        lines.append(f"Khi hỏi số liệu “dịp {ev['name']}”, mình tính {n} ngày, bắt đầu "
                     + (f"{-b} ngày trước ngày chính." if b < 0 else "từ ngày chính."))
    today = date.today()
    dates = []
    for y in (today.year, today.year + 1):
        r = cal.occurrence(ev, y, "day")
        if r:
            s, e = r
            last = e - timedelta(days=1)
            dates.append(f"năm {y}: {s.strftime('%d/%m/%Y')}" + (f" đến {last.strftime('%d/%m/%Y')}" if last != s else ""))
    if dates:
        lines.append("Ngày cụ thể " + "; ".join(dates) + ".")
    anchor = anchor_now(database_id)
    seen = [y for y in range(anchor.year, anchor.year - 4, -1) if (r := cal.occurrence(ev, y, None)) and r[0] <= anchor]
    sug = [f"Doanh thu {ev['name']} {seen[0]}", f"Số đơn {ev['name']} {seen[0]}"] if seen else []
    return {"text": " ".join(lines), "headline": None, "suggestions": sug}


# ================================================================== chat
class _Text(BaseModel):
    answer: str


CAPABILITY = ("Mình trả lời câu hỏi số liệu trên warehouse này: viết SQL, tự kiểm rồi mới chạy. Bạn có thể hỏi một con số, "
              "chia theo thời gian hay nhóm, hỏi vì sao một chỉ số thay đổi, hỏi định nghĩa chỉ số, bảng, cột, cách join, "
              "lineage, cột nào trống hay trùng, hoặc dán SQL để kiểm.")


def chat(database_id: int, text: str, task: str | None = None) -> tuple[dict[str, Any], Usage]:
    """task: greet | thanks | capability read by the caller's understanding (V1); otherwise the legacy rules below."""
    from lvda import llm_keys
    from lvda.metrics import list_metrics
    from lvda.rag import cues
    from lvda.rag.turn import GREET, THANKS, _ascii, chat_kind

    a = _ascii(text)
    if cues.structural():
        thanks, greet, capability = task == "thanks", task == "greet", task == "capability"
    else:
        thanks, greet = bool(THANKS.match(a)), bool(GREET.match(a))
        capability = not thanks and not greet and chat_kind(text) == "capability"
    if thanks:
        return {"text": "Không có gì. Cần số liệu gì bạn cứ hỏi tiếp.", "headline": None}, {}
    ms = [m["name_vi"] for m in list_metrics(database_id) if m["status"] == "certified"]
    sug = [f"{n} theo tháng" for n in ms[:3]]
    if greet or capability:
        return {"text": ("Chào bạn. " if greet else "") + CAPABILITY, "headline": None, "suggestions": sug}, {}
    st = llm_keys.status(database_id)
    info = {"vai trò": CAPABILITY, "mô hình ngôn ngữ": f"{st.get('provider')} ({st.get('model')})" if st.get("model") else "chưa cắm",
            "chỉ số chuẩn": ms[:12], "an toàn": "chỉ đọc dữ liệu, mọi SQL qua bộ kiểm 12 luật trước khi chạy, cột dữ liệu cá nhân bị che"}
    try:
        r = get_gateway().chat_json("fast", "chat_reply",
                                    "Bạn là agent số liệu LVDA. Trả lời câu người dùng hỏi về bạn trong tối đa 2 câu tiếng Việt, chỉ "
                                    f"dựa trên thông tin sau.\nThông tin: {wrap_data(info)}\nCâu: {wrap_data(text)}",
                                    _Text, max_tokens=200)
    except GatewayUnavailable:
        return {"text": CAPABILITY, "headline": None, "suggestions": sug}, {}
    bad = _unsupported(r.data.answer, json.dumps(info, ensure_ascii=False), text)
    return {"text": CAPABILITY if bad else r.data.answer.strip(), "headline": None, "suggestions": sug}, _usage(r)


# ================================================================== other
class _Reply(BaseModel):
    answer: str
    suggestions: list[str] = []


def reply(database_id: int, text: str, prev: dict[str, Any] | None) -> tuple[dict[str, Any], Usage]:
    """Loại "khác": LLM trả lời bằng chữ. Số nào không có trong ngữ cảnh thì bỏ câu trả lời, chỉ giữ gợi ý."""
    from lvda.metrics import list_metrics

    ms = [m["name_vi"] for m in list_metrics(database_id) if m["status"] == "certified"][:12]
    ctx: dict[str, Any] = {"metrics": ms}
    if prev:
        ctx["previous"] = {"question": prev.get("question"), "answer": (prev.get("answer") or {}).get("text"),
                           "sql": prev.get("final_sql")}
    try:
        r = get_gateway().chat_json(
            "fast", "turn_reply",
            "Bạn là agent số liệu trên warehouse của người dùng, KHÔNG phải trợ lý kiến thức chung. Trả lời ngắn (tối đa 2 câu) "
            "bằng tiếng Việt. Câu hỏi kiến thức chung (văn hóa, lịch sử, ý nghĩa…) thì nói ngắn là bạn chỉ trả lời số liệu "
            "trong dữ liệu. KHÔNG tự đưa ra con số nào không có trong ngữ cảnh. suggestions: tối đa 3 câu hỏi SỐ LIỆU hỏi được "
            "trên dữ liệu (dùng tên chỉ số trong ngữ cảnh), không gợi ý câu hỏi kiến thức.\n"
            f"Ngữ cảnh: {wrap_data(ctx)}\nCâu người dùng: {wrap_data(text)}", _Reply, max_tokens=400)
    except GatewayUnavailable:
        return {"text": "Mình chưa trả lời được câu này. Bạn thử hỏi một con số cụ thể trong dữ liệu.", "headline": None}, {}
    bad = _unsupported(r.data.answer, json.dumps(ctx, ensure_ascii=False), text)
    answer = r.data.answer.strip()
    if bad:
        answer = "Câu này cần số liệu cụ thể, mình không đoán. Bạn hỏi thử một trong các câu bên dưới."
    # chỉ giữ gợi ý là câu số liệu: gợi ý kiến thức chung kéo người dùng ra khỏi việc hỏi dữ liệu
    from lvda.rag.turn import local

    def is_data(s: str) -> bool:
        x = local(s, False)
        return (x.get("label") or x.get("guess")) == "data"

    sug = [s for s in r.data.suggestions if s.strip() and is_data(s)][:3]
    if not sug:
        sug = [f"{n} theo tháng" for n in ms[:2]]
    return {"text": answer, "headline": None, "suggestions": sug}, _usage(r) | {"unsupported_numbers": bad}
