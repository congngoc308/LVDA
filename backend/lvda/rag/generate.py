"""M10 Sinh SQL tham số hóa và M11 Kiểm định & sửa theo bậc.

M10: Context Assembler đặt phần tĩnh (luật, dialect) ở đầu prompt cho prefix-cache, rồi glossary/chỉ số liên quan,
     schema_slice, join_hints, value_links, tham số :pN (không bao giờ đưa giá trị PII), ví dụ, câu hỏi.
     Đầu ra JSON có kiểm Pydantic; kiểm bảng/cột bịa (so với slice) và kiểm tham số :pN được dùng.
M11: verifier 12 luật → Xanh/Vàng/Đỏ. Đỏ thì leo thang theo nguyên nhân gốc:
     (a) sửa bằng luật AST (bộ lọc bắt buộc, lọc 1 dòng/đơn) cho đường chỉ số;
     (b) thiếu bảng/cột (V01) → truy xuất sửa M11.4: nạp bảng dự phòng vào slice rồi sinh lại;
     (c) lỗi logic → LLM-nhanh (vòng 1) rồi LLM-mạnh (vòng 2). Quá 2 vòng vẫn Đỏ → vẫn chạy, câu trả lời mang cờ Đỏ.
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
6. Đặt alias cột kết quả bằng tiếng Anh snake_case, đúng với nội dung thật của cột (cột province_name thì alias là
   province_name, không đổi thành region_name). Cột số đo đặt cuối cùng. Kết quả chia nhóm thì ORDER BY số đo giảm dần
   (trừ khi chia theo thời gian: khi đó xếp theo thời gian tăng dần).
7. Xác định đúng thứ câu hỏi muốn xếp hạng hoặc chia nhóm, rồi nhóm theo cột của thứ đó. Ví dụ “khách hay mua gì” hỏi về
   sản phẩm/danh mục (nhóm theo sản phẩm hoặc danh mục), không phải về khách. Chọn cách hiểu nào thì ghi vào assumptions.
8. Không nhóm theo hay trả cột định danh cá nhân (họ tên, email, số điện thoại, địa chỉ của NGƯỜI) trừ khi câu hỏi xin đích
   danh; dùng mã (id) thay thế. Đối tượng không phải người (cửa hàng, sản phẩm, kênh, chi nhánh, nhà cung cấp) thì trả cột TÊN
   (store_name, product_name…) để người đọc hiểu, kèm mã nếu tên có thể trùng.
   Có hai cột tên cùng nghĩa khác ngôn ngữ (category và category_pt) thì dùng cột không có hậu tố ngôn ngữ.
9. Nếu có <focus> thì đó là cách hiểu câu hỏi đã xác định (nhóm theo gì, xếp theo số đo nào): làm đúng theo đó.
10. assumptions viết cho người đọc kết quả: nói cách hiểu dữ liệu (bảng, cột, kỳ, bộ lọc đã chọn), không nhắc lại các
    hướng dẫn trong prompt này.
11. Nếu <schema> KHÔNG có dữ liệu cần để tính thứ câu hỏi hỏi (ví dụ hỏi chi phí quảng cáo, CAC, lượt truy cập, lợi nhuận,
    tồn kho mà không có bảng/cột nào chứa thông tin đó) thì KHÔNG thay bằng một con số khác gần giống: đặt answerable=false,
    sql="", missing_data = tên ngắn của dữ liệu còn thiếu (tiếng Việt). Ví dụ hỏi lợi nhuận mà không có chi phí: không trả
    doanh thu thay thế, kể cả khi ghi giả định. Nếu vẫn viết SQL cho một đại lượng khác thứ câu hỏi hỏi thì phải ghi tên thứ
    câu hỏi hỏi vào substituted (để trống khi SQL tính đúng thứ được hỏi).
12. Câu hỏi đặt ngưỡng ("nhiều hơn 100 đơn hủy", "trên 10%"): lọc bằng đúng đại lượng đó (HAVING/WHERE so với đúng con số),
    và trả chính đại lượng đó làm cột số đo, không trả một số đo khác.
13. column_labels: nhãn tiếng Việt có dấu, ngắn (1–4 từ), cho từng alias cột kết quả, gọi đúng thứ mà cột nguồn chứa, ví dụ
    {"order_count": "Số đơn hủy", "province_name": "Tỉnh", "area": "Miền"}. Không dùng chữ "Tên" ở đầu nhãn cột chia nhóm.
14. Câu hỏi đòi chia theo một cấp (miền, vùng, quốc gia, danh mục, năm…) thì nhóm theo đúng cột của cấp đó nếu <schema> có
    (ví dụ cột area/zone/region cho "miền"), không thay bằng cấp chi tiết hơn (tỉnh thay cho miền). Không có cột nào cho cấp đó
    thì ghi rõ trong assumptions là dữ liệu không có cấp đó và đang chia theo cấp nào.
15. Bảng danh mục chi tiết có khóa trỏ lên danh mục cấp trên (kênh bán chi tiết → kênh bán, sản phẩm → danh mục): câu hỏi gọi
    tên cấp trên ("từng kênh bán", "theo danh mục") thì nối tiếp lên bảng cấp trên và nhóm theo cột tên của nó. Không nhóm theo
    tên chi tiết vô nghĩa kiểu "Kênh bán chi tiết 1..20" khi đã có cấp có tên đọc được.
16. Tính tiền (doanh thu, doanh số, giá trị đơn) trên bảng có cột trạng thái: xem các giá trị trạng thái trong <value_links>
    hoặc mô tả cột. Quy tắc cố định (để mọi câu tính doanh thu ra cùng một con số): LOẠI đơn hủy, trả hàng, thất bại và đơn mới
    tạo chưa thanh toán (“Mới”, pending); GIỮ đơn đã thanh toán, đang giao, hoàn tất. Ghi vào assumptions các trạng thái đã
    giữ và đã loại. Bảng tổng hợp (agg, theo tháng/ngày) không có cột trạng thái thường
    đã cộng cả đơn hủy, trả hàng: nếu <schema> có bảng chi tiết (fct) với cột trạng thái thì tính tiền từ bảng chi tiết đó,
    không dùng bảng tổng hợp.
17. Câu hỏi PHÂN BỐ của một số đo (giá trị đơn phân bố thế nào, thời gian giao thường bao lâu): không tự đặt mốc khoảng (bạn
    không biết khoảng giá trị thật). Vài giá trị cực lớn làm khoảng đều bị giãn (mọi dòng dồn vào khoảng đầu), nên chia đều 10
    khoảng từ min tới p99: CTE lấy lo = min(x), p99 = percentile_cont(0.99) WITHIN GROUP (ORDER BY x), hi = max(x);
    b = LEAST(width_bucket(x, lo, p99 + 1e-9, 10), 11) (các giá trị trên p99 vào khoảng 11). Mỗi khoảng trả SỐ, không ghép chữ:
    range_from = lo + (b - 1) * (p99 - lo) / 10, range_to = CASE WHEN b = 11 THEN hi ELSE lo + b * (p99 - lo) / 10 END
    (làm tròn 2 chữ số), cột số dòng trong khoảng; xếp theo b tăng dần. column_labels: range_from = tên đại lượng được chia
    (ví dụ “Giá trị đơn hàng”), range_to = “Đến”, cột đếm = “Số đơn” hay đúng thứ được đếm.
18. Câu hỏi nhóm/kỳ nào cao nhất, thấp nhất, nhiều nhất (tháng nào doanh thu cao nhất, tỉnh nào ít đơn nhất): trả MỌI nhóm
    sắp theo số đo, không LIMIT 1, để người đọc thấy nhóm đứng đầu hơn các nhóm khác bao nhiêu. Chỉ giới hạn số dòng khi câu
    hỏi xin top N.
19. Cột mã có ghi chú {mã ngẫu nhiên, warehouse không có tên}: câu hỏi thống kê hay xếp hạng một đối tượng KHÔNG phải người
    (sản phẩm, mặt hàng, cửa hàng…) mà chỉ có mã này thì không nhóm theo mã (danh sách chuỗi ngẫu nhiên không đọc được); nhóm
    theo cấp có tên gần nhất của đối tượng (danh mục, loại…) và ghi vào assumptions “warehouse không có tên <đối tượng>, nên
    thống kê theo <cấp>”. Chỉ trả mã khi câu hỏi xin đích danh từng mã. Đối tượng là người thì vẫn theo luật 8.
20. Nếu có <previous_turn>: câu hiện tại hỏi tiếp câu đó. Giữ nguyên cách tính số đo và các điều kiện lọc của SQL câu trước
    (cùng định nghĩa tỷ lệ, cùng trạng thái được tính), chỉ đổi phần câu mới đổi (cách chia, kỳ, bộ lọc). Buộc phải đổi cách tính
    thì ghi rõ trong assumptions “đổi cách tính so với câu trước: …”. Câu mới hỏi hẳn chuyện khác thì bỏ qua <previous_turn>.
21. Câu hỏi dùng một khái niệm nghiệp vụ không có cột hay giá trị tương ứng (“boom hàng”, “khách quay lại”…): dựa vào cột trạng
    thái và các giá trị thật liệt kê trong [ ] của <schema>; không tự suy từ cột thời gian bị trống. Ghi vào assumptions: dữ liệu
    không có trạng thái đúng nghĩa đó, đang dùng <giá trị thật> gần nhất. Không viết rằng dữ liệu không có cột trạng thái khi
    <schema> có.
22. Câu hỏi chung về tình hình hoạt động, không nêu số đo cụ thể: trả các số đo cốt lõi của hoạt động chính mà warehouse ghi
    nhận (thường là doanh thu và số đơn từ bảng giao dịch chính), không chọn đại lượng phụ chỉ vì <schema> đang có nó. Nếu
    <schema> chỉ có bảng phụ (niêm yết, đổi giá, khảo sát, tồn kho…) mà không có bảng giao dịch chính: KHÔNG tự định nghĩa câu
    hỏi bằng đại lượng phụ; đặt answerable=false, sql="", missing_data = tên dữ liệu cần (ví dụ “đơn hàng và doanh thu”).
    Câu hỏi chỉ nêu phép tính mà không nói của số nào (“tỷ lệ tăng trưởng”, “thay đổi thế nào”, “so với kỳ trước”): áp phép
    tính đó lên số đo cốt lõi ở trên (doanh thu trước), và ghi vào assumptions “câu hỏi không nói tăng trưởng của số nào, đang
    tính theo doanh thu”. missing_data luôn là tên DỮ LIỆU còn thiếu (doanh thu, đơn hàng…), không phải tên phép tính.
Trả JSON: {"sql": "...", "answerable": true, "missing_data": "", "substituted": "", "used_tables": [...], "used_columns": ["schema.table.column", ...],
"params_used": [":p1"], "assumptions": ["..."], "column_labels": {"alias": "Nhãn"}}"""


class SqlOut(BaseModel):
    sql: str = ""
    answerable: bool = True
    missing_data: str = ""
    substituted: str = ""  # SQL tính đại lượng khác thứ được hỏi (thiếu dữ liệu): coi như không trả lời được
    used_tables: list[str] = Field(default_factory=list)
    used_columns: list[str] = Field(default_factory=list)
    params_used: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    column_labels: dict[str, str] = Field(default_factory=dict)


def assemble(st: dict[str, Any], budget_chars: int = 9000) -> str:
    """Ghép prompt theo tầng ưu tiên; khi vượt ngân sách thì cắt tầng thấp trước (ví dụ → cột phụ)."""
    slice_ = st["schema_slice"]
    schema_lines = []
    for t in slice_["tables"]:
        cols = ", ".join(f"{c['name']} {c['type']}" + _enum_note(t["table"], c) + _nameless_note(st, t["table"], c)
                         for c in t["columns"])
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
        ("time", json.dumps({"start": tc["start"], "end": tc["end"], "label": tc["label"],
                             **({"compare_with": {k: cmp_t[k] for k in ("start", "end", "label")},
                                 "note": "câu hỏi hỏi mức thay đổi: trả số của cả hai kỳ (mỗi kỳ một cột hoặc một dòng)"}
                                if (cmp_t := st["time_ctx"].get("compare")) else {})},
                            ensure_ascii=False) if tc else "không có"),
        ("metric_context", st.get("metric_context") or ""),
        ("focus", _focus(st)),
        ("previous_turn", _previous_turn(st)),
        ("examples", "\n\n".join(f"-- {e['question']}\n{e['sql']}" for e in st.get("exemplars", []))),
    ]
    body = "\n".join(f"<{k}>\n{v}\n</{k}>" for k, v in parts if v)
    while len(body) > budget_chars and st.get("exemplars"):
        st["exemplars"] = st["exemplars"][:-1]
        return assemble(st, budget_chars)
    return f"{body}\n<question>{wrap_data(st['rewritten_question'])}</question>"


ENUM_COL = re.compile(r"(^|_)(status|state|trang_thai|type|loai|kind|reason|ly_do|method)$", re.I)
_enum_cache: dict[str, tuple[float, list[str] | None]] = {}


def _enum_note(table: str, col: dict[str, Any]) -> str:
    """Cột trạng thái/loại kiểu chữ, ít giá trị: ghi kèm các giá trị thật (“status text [Hủy, Hoàn tất, …]”) để LLM lọc đúng
    chữ trong dữ liệu (không đoán 'cancelled' khi dữ liệu ghi 'Hủy'). Cột cá nhân và cột nhiều giá trị thì bỏ qua."""
    import time as _t

    if col.get("pii") or not ENUM_COL.search(col["name"]) or not re.search(r"text|char", str(col.get("type")), re.I):
        return ""
    key = f"{table}.{col['name']}"
    hit = _enum_cache.get(key)
    if not hit or _t.monotonic() - hit[0] > 600:
        from lvda.rag import execute

        q = ".".join(f'"{p}"' for p in table.split("."))
        res, err = execute.run(f'SELECT DISTINCT "{col["name"]}" FROM {q} WHERE "{col["name"]}" IS NOT NULL LIMIT 13')
        vals = [str(r[0]) for r in (res or {}).get("rows", [])] if not err else []
        hit = (_t.monotonic(), vals if 0 < len(vals) <= 12 else None)
        _enum_cache[key] = hit
    return f" [{', '.join(v[:30] for v in hit[1])}]" if hit[1] else ""


NAMELESS = "{mã ngẫu nhiên, warehouse không có tên}"
_nameless_cache: dict[str, tuple[float, bool]] = {}


def _nameless_note(st: dict[str, Any], table: str, col: dict[str, Any]) -> str:
    """Cột mã (…_id) có giá trị là chuỗi ký tự ngẫu nhiên (product_id 513f5b5e…) và không bảng nào có cột tên cho mã đó: ghi
    kèm để LLM không nhóm theo mã khi câu hỏi thống kê đối tượng (người đọc không hiểu danh sách mã), mà nhóm theo cấp có tên."""
    import time as _t

    from lvda.rag.execute import HEXLIKE

    name = col["name"]
    if not re.search(r"(^|_)id$", name, re.I) or col.get("pii"):
        return ""
    key = f"{table}.{name}"
    hit = _nameless_cache.get(key)
    if not hit or _t.monotonic() - hit[0] > 600:
        from lvda.catalog import catalog_for
        from lvda.rag import execute

        cat = catalog_for(st["ctx"]["database_id"])
        named = any(name in cs and any(re.search(r"(^|_)(name|title|ten)$", c, re.I) for c in cs) for cs in cat.columns.values())
        q = ".".join(f'"{p}"' for p in table.split("."))
        res, err = (None, "có tên") if named else execute.run(f'SELECT "{name}" FROM {q} WHERE "{name}" IS NOT NULL LIMIT 5')
        vals = [str(r[0]) for r in (res or {}).get("rows", [])] if not err else []
        hit = (_t.monotonic(), bool(vals) and all(HEXLIKE.match(v) for v in vals))
        _nameless_cache[key] = hit
    return f" {NAMELESS}" if hit[1] else ""


def _previous_turn(st: dict[str, Any]) -> str:
    """Câu hỏi tiếp (“theo loại sản phẩm thì sao”): câu và SQL của lượt trước, để giữ cùng cách tính số đo và điều kiện lọc."""
    b = (st.get("ctx") or {}).get("basis")
    if not b or (st.get("ctx") or {}).get("metric_id"):
        return ""
    sql = re.sub(r"[ \t]+", " ", b["sql"])[:1500]
    return f"Câu trước: {b['question']}\nSQL câu trước:\n{sql}"


def _focus(st: dict[str, Any]) -> str:
    from lvda.rag.understand import focus_text

    parts = [focus_text(st.get("reading"))] if st.get("reading") else []
    if (st.get("time_ctx") or {}).get("main") and counts_people(st):
        parts.append(PEOPLE_HINT)
    return "; ".join(p for p in parts if p)


PEOPLE_HINT = ("Câu hỏi đếm khách trong một kỳ: đếm khách CÓ GIAO DỊCH trong kỳ, COUNT(DISTINCT mã khách) trên bảng giao dịch "
               "(đơn hàng) lọc theo cột thời gian của giao dịch; không đếm cả bảng danh mục khách hàng")
PEOPLE_RE = re.compile(r"\b(bao nhieu|so luong|so|dem|tong so|tong)\s+(nguoi\s+)?(khach|nguoi mua|buyer|customer|client)")
CUSTOMER_COL = re.compile(r"(customer|buyer|client|khach)(_?id|_key|_code)?$", re.I)


def counts_people(st: dict[str, Any]) -> bool:
    """Câu đếm số khách (không phải xếp hạng khách): "có bao nhiêu khách hàng", "số khách mua"."""
    from lvda.rag import cues
    from lvda.rag.understand import val

    ent, measure = val(st.get("reading"), "entity", 0.5), val(st.get("reading"), "measure", 0.6)
    if measure not in (None, "count"):
        return False
    people = cues.flag(st.get("question_raw") or "", "people")  # JEV; không chắc thì luật “bao nhiêu khách”
    if people is not None:
        return people
    return bool(PEOPLE_RE.search(st.get("question_ascii") or "")) or (ent == "customer" and measure == "count"
                                                                     and val(st.get("reading"), "shape", 0.6) == "single")


def asks_threshold(question: str) -> bool | None:
    """Câu đặt ngưỡng lọc (“bang nào có hơn 100 đơn hủy”) theo JEV; None khi JEV không chắc (dùng luật tách ngưỡng)."""
    from lvda.rag import cues

    ask = cues.get(question, "ask")
    return None if ask is None else ask == "threshold"


def _clean_assumptions(items: list[str], focus: str) -> list[str]:
    """LLM hay chép lại hướng dẫn trong prompt vào assumptions ("theo yêu cầu trả MỘT con số không GROUP BY"): bỏ đi,
    người đọc không cần."""
    fw = set(re.findall(r"\w+", focus.lower()))
    out = []
    for a in items:
        w = set(re.findall(r"\w+", a.lower()))
        if re.search(r"GROUP BY|theo yêu cầu|<\w+>|prompt|hướng dẫn", a) or (w and fw and len(w & fw) / len(w) > 0.6):
            continue
        out.append(a)
    return out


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
    missing = out.missing_data.strip() if not out.answerable or not out.sql else ""
    if not missing and out.substituted.strip():
        # LLM tự khai là đã tính một con số khác thứ được hỏi (“không có chi phí nên tính doanh thu”): luật 11 cấm trả số thay thế
        missing = out.substituted.strip()
    problems = [] if missing else check_output(out, st, cat)
    return {"sql": out.sql, "missing_data": missing or None, "assumptions": _clean_assumptions(out.assumptions, _focus(st)), "used_columns": out.used_columns, "problems": problems,
            "column_labels": {str(k): str(v)[:40] for k, v in (out.column_labels or {}).items()},
            "usage": {"provider": r.provider, "model": r.model, "tokens": r.tokens_in + r.tokens_out, "cost_usd": r.cost_usd,
                      "ms": r.ms, "retries": r.retries, "prompt": prompt[-1500:], "raw": r.raw[:1500]}}


# ------------------------------------------------------------------ đối chiếu câu hỏi với SQL (sau bộ kiểm 12 luật)
# (tên đối tượng, mẫu câu hỏi (không dấu), mẫu tên bảng.cột được nhóm). Bộ kiểm 12 luật chỉ xem SQL có đúng luật không;
# bước này xem SQL có nhóm theo đúng thứ câu hỏi hỏi không ("khách hay mua gì" mà SQL nhóm theo khách là lệch).
TARGETS = [
    ("sản phẩm hoặc danh mục",
     r"\b(mua|ban|dat) (nhieu )?((cai|mon|thu|mat hang|san pham|loai) )?gi\b|\b(san pham|mat hang|mon|loai hang|danh muc|nganh hang) nao\b"
     r"|\bban chay\b",
     r"product|item|sku|categor|san_pham|danh_muc|mat_hang|hang_hoa"),
    ("khách hàng", r"\bkhach (hang )?nao\b|\bai mua\b", r"customer|client|khach|buyer|member"),
    ("người bán", r"\b(nguoi ban|shop|cua hang|nha ban) nao\b", r"seller|shop|store|vendor|merchant|nguoi_ban"),
    ("khu vực", r"\b(bang|tinh|thanh pho|khu vuc|vung|mien|quoc gia) nao\b", r"state|province|city|region|country|area|zone|district|tinh|thanh_pho|khu_vuc|mien|vung"),
]
QTY_COL = r"\b(\w*_)?(quantity|qty|so_luong|units?_sold|item_count|units)\b"
THRESH_ASK = re.compile(r"\b(nhieu hon|it hon|tren|duoi|lon hon|nho hon|cao hon|thap hon|vuot|it nhat|toi thieu|toi da|>=?|<=?)"
                        r"\s*(\d+(?:[.,]\d+)?)\s*(%|phan tram)?")
TARGET_BY_KEY = dict(zip(("product", "customer", "seller", "region"), TARGETS, strict=True))
NAME_ASK = re.compile(r"\b(ten|ho ten|danh sach|email|so dien thoai|sdt|lien he|dia chi)\b")


def _grouped(sql: str) -> list[str]:
    """“bảng.cột” của các cột được nhóm (GROUP BY, không có thì cột không tổng hợp trong SELECT)."""
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return []
    alias = {t.alias_or_name: t.name for t in tree.find_all(exp.Table)}
    group = tree.args.get("group")
    exprs = group.expressions if group else [s for s in tree.selects if not s.find(exp.AggFunc)]
    out = []
    for e in exprs:
        for c in e.find_all(exp.Column):
            out.append(f"{alias.get(c.table, c.table)}.{c.name}".lower())
    return out


TIME_NAME = re.compile(r"(date|time|_at$|_on$|^month|^year|^day|period|^ngay|^thang|^nam$|_ky$)", re.I)


def time_filtered(sql: str, cat) -> bool | None:
    """SQL có điều kiện (WHERE / ON) trên cột thời gian nào không. None khi không phân tích được."""
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return None
    alias = {t.alias_or_name: f"{t.db}.{t.name}" if t.db else t.name for t in tree.find_all(exp.Table)}
    nodes = list(tree.find_all(exp.Where)) + [j.args["on"] for j in tree.find_all(exp.Join) if j.args.get("on")]
    for n in nodes:
        for c in n.find_all(exp.Column):
            # cột không ghi bảng (“WHERE report_month >= …”, một bảng không alias): xét mọi bảng trong câu
            fulls = [alias[c.table]] if c.table in alias else ([] if c.table else list(alias.values()))
            if (cat is not None and any(cat.is_time(f"{f}.{c.name}") for f in fulls)) or TIME_NAME.search(c.name):
                return True
    return False


def question_checks(question_ascii: str, sql: str, findings: list[dict[str, Any]],
                    reading: dict[str, Any] | None = None, *, cat=None, time_main: dict[str, Any] | None = None,
                    people: bool = False, threshold: bool | None = None) -> list[dict[str, Any]]:
    """Thêm Q01 khi SQL nhóm lệch đối tượng câu hỏi; nâng V10 (lộ cột cá nhân) lên mức cao khi câu hỏi không xin
    đích danh, để vòng sửa thay bằng mã. Trả danh sách findings mới.

    Có phiếu hiểu (JEV) đủ chắc thì đối tượng và việc xin tên lấy từ phiếu; không thì dò bằng mẫu câu như cũ."""
    from lvda.rag import understand
    from lvda.verifier.rules import finding

    out = list(findings)
    ent = understand.val(reading, "entity")
    if ent in TARGET_BY_KEY:
        hits = [TARGET_BY_KEY[ent]]
    elif ent == "none":
        hits = []
    else:
        hits = [t for t in TARGETS if re.search(t[1], question_ascii)]
    grouped = _grouped(sql)
    if len(hits) == 1 and grouped:
        name, _, cols = hits[0]
        if not any(re.search(cols, g) for g in grouped):
            out.append(finding("Q01", "high", f"Câu hỏi hỏi về {name} nhưng SQL nhóm theo {', '.join(dict.fromkeys(grouped))}. "
                                              f"Nhóm theo cột {name}.", ", ".join(grouped), fix={"target": cols}))
    if understand.val(reading, "measure") == "quantity" and not re.search(QTY_COL, sql.lower()):
        # “số hàng đã bán” mà SQL đếm dòng (record_count, COUNT) hay cộng tiền: lệch số đo; vòng sửa nạp bảng có cột số lượng
        out.append(finding("Q02", "high", "Câu hỏi cần số lượng hàng nhưng SQL không cộng cột số lượng nào (quantity/qty). "
                                          "Cộng cột số lượng ở bảng dòng đơn hàng.", "", fix={"quantity": True}))
    if time_main and time_filtered(sql, cat) is False:
        # câu có kỳ ("tháng Tết", "tháng 7") mà SQL không lọc thời gian: con số là của toàn bộ dữ liệu, lệch câu hỏi
        out.append(finding("Q03", "high", f"Câu hỏi hỏi {time_main['label']} nhưng SQL không lọc theo cột thời gian nào. "
                                          f"Lọc khoảng [{time_main['start']}, {time_main['end']}) trên cột thời gian nghiệp vụ"
                                          + (" của bảng giao dịch (đếm khách có giao dịch trong kỳ, không đếm bảng danh mục khách)"
                                             if people else "") + ".", "", fix={"time": True}))
    # con số ngưỡng tách bằng luật (tách số); câu có thật sự đặt ngưỡng không thì theo JEV khi đủ chắc (threshold)
    th = THRESH_ASK.search(question_ascii) if threshold is not False else None
    if th:
        n = th.group(2).replace(",", ".")
        forms = {n, n.rstrip("0").rstrip(".") if "." in n else n}
        if th.group(3):  # “trên 10%”: SQL có thể so với 0.1 hoặc 10
            forms |= {f"{float(n) / 100:g}", f"{float(n) / 100:.2f}".rstrip("0")}
        cmp_ = r"(?:[<>]=?|between)\s*\(?\s*(?:" + "|".join(re.escape(f) for f in forms) + r")\b"
        if not re.search(cmp_, sql.lower()):
            # “bang nào có hơn 100 đơn hủy” mà SQL lọc HAVING > 0 hay không lọc: kết quả không trả lời câu hỏi
            out.append(finding("Q04", "high", f"Câu hỏi đặt ngưỡng “{th.group(0).strip()}” nhưng SQL không so với {n}. Lọc (HAVING/WHERE) "
                                              "bằng đúng đại lượng trong câu với đúng ngưỡng đó, và trả đại lượng đó làm cột số đo.",
                               "", fix={"threshold": n}))
    names = understand.val(reading, "names")
    if not (names if names is not None else NAME_ASK.search(question_ascii)):
        out = [{**f, "severity": "high", "message_vi": f["message_vi"] + " Câu hỏi không xin đích danh: dùng mã thay cho cột này."}
               if f["rule"] == "V10" and f["severity"] != "high" else f for f in out]
    return out


def classify_findings(findings: list[dict[str, Any]]) -> dict[str, Any]:
    """Mã lỗi để chọn cách sửa: missing (V01 thiếu bảng/cột) | rule (sửa được bằng luật) | logic."""
    bad = [f for f in findings if f["severity"] not in ("info",) and f["rule"].startswith("V")]
    missing = [f for f in bad if f["rule"] == "V01"]
    names = []
    for f in missing:
        m = re.findall(r"[“\"]([^”\"]+)[”\"]", f["message_vi"])
        names += [x.replace("Unknown column: ", "").replace("Unknown table: ", "") for x in m]
    kind = "missing" if missing else "rule" if bad and all(f["rule"] in ("V03", "V05") and f.get("fix") for f in bad) else "logic"
    # Q01 nhóm lệch đối tượng: thường do schema đưa LLM thiếu bảng của đối tượng đó → nạp bảng rồi sinh lại
    target = next(((f.get("fix") or {}).get("target") for f in findings if f["rule"] == "Q01"), None)
    qty = any(f["rule"] == "Q02" for f in findings)
    if target or qty:
        kind = "missing"
    return {"kind": kind, "missing": names, "rules": [f["rule"] for f in bad], "target": target, "quantity": qty}


def available() -> bool:
    return get_gateway().available("fast")


__all__ = ["generate", "classify_findings", "available", "GatewayUnavailable"]
