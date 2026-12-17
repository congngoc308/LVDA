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

A. An toàn và schema
1. Chỉ dùng bảng và cột có trong <schema>, ghi tên bảng đầy đủ schema.table và đặt alias. Không SELECT *, không
   INSERT/UPDATE/DELETE/DDL, không hàm hệ thống.
2. <join_hints> báo bẫy nhân dòng (fan-out/chasm) thì gộp nhánh 1-n trong CTE về khóa của bảng đo rồi mới join.
3. Giá trị lọc lấy đúng từ <value_links>. Tham số :p1 giữ nguyên chữ :p1 trong SQL, không thay bằng giá trị.

B. Hiểu câu hỏi
4. Có <focus> thì đó là cách hiểu đã xác định (nhóm theo gì, xếp theo số đo nào): làm đúng theo đó. Không có thì tự xác định
   thứ câu hỏi muốn xếp hạng hay chia nhóm (“khách hay mua gì” hỏi về sản phẩm/danh mục, không phải về khách) và ghi cách
   hiểu vào assumptions.
5. Có <previous_turn>: câu hiện tại hỏi tiếp câu đó. Giữ nguyên cách tính số đo và điều kiện lọc của SQL câu trước (cùng
   định nghĩa tỷ lệ, cùng trạng thái được tính), chỉ đổi phần câu mới đổi (cách chia, kỳ, bộ lọc). Buộc phải đổi cách tính
   thì ghi “đổi cách tính so với câu trước: …” vào assumptions. Câu mới hỏi hẳn chuyện khác thì bỏ qua <previous_turn>.
6. Câu hỏi chung về tình hình hoạt động, không nêu số đo: trả các số đo cốt lõi của hoạt động chính (thường là doanh thu và
   số đơn từ bảng giao dịch chính), không chọn đại lượng phụ chỉ vì <schema> đang có nó. Câu chỉ nêu phép tính mà không nói
   của số nào (“tỷ lệ tăng trưởng”, “thay đổi thế nào”, “so với kỳ trước”): áp lên số đo cốt lõi đó (doanh thu trước) và ghi
   “câu hỏi không nói tăng trưởng của số nào, đang tính theo doanh thu” vào assumptions.

C. Khi dữ liệu không có đúng thứ được hỏi
7. <schema> KHÔNG có dữ liệu để tính thứ câu hỏi hỏi (chi phí quảng cáo, CAC, lượt truy cập, lợi nhuận khi không có chi
   phí…), hoặc chỉ có bảng phụ (niêm yết, đổi giá, khảo sát, tồn kho…) cho câu hỏi về hoạt động chính: KHÔNG thay bằng một
   con số gần giống, kể cả khi ghi giả định. Đặt answerable=false, sql="", missing_data = tên ngắn tiếng Việt của DỮ LIỆU
   còn thiếu (doanh thu, đơn hàng…), không phải tên phép tính. Nếu vẫn viết SQL cho một đại lượng khác thứ được hỏi thì ghi
   tên thứ được hỏi vào substituted (để trống khi SQL tính đúng thứ được hỏi).
8. Khái niệm nghiệp vụ không có cột hay giá trị tương ứng (“boom hàng”, “khách quay lại”…): dựa vào cột trạng thái và các
   giá trị thật liệt kê trong [ ] của <schema>, không tự suy từ cột thời gian bị trống. Ghi vào assumptions: dữ liệu không
   có trạng thái đúng nghĩa đó, đang dùng <giá trị thật> gần nhất. Không viết rằng dữ liệu không có cột trạng thái khi
   <schema> có.
   Câu hỏi chia nhóm hay lọc theo một THUỘC TÍNH của đối tượng (giới tính, độ tuổi, trình độ của nhân viên…) mà bảng của
   ĐÚNG đối tượng đó không có cột chứa thuộc tính: không tự suy thuộc tính từ cột khác (số giấy tờ, mã, tên, email, ngày
   sinh…) và không lấy thuộc tính của một đối tượng khác (giới tính khách hàng không phải giới tính nhân viên). Đặt
   answerable=false, sql="", missing_data = “<thuộc tính> của <đối tượng>”.

D. Cách tính
9. Câu hỏi có kỳ thời gian thì lọc khoảng [start, end) trên cột thời gian phù hợp.
10. Tính tiền (doanh thu, doanh số, giá trị đơn) trên bảng có cột trạng thái: xem giá trị trạng thái trong <value_links>
    hoặc mô tả cột. Quy tắc cố định (để mọi câu tính doanh thu ra cùng một con số): LOẠI đơn hủy, trả hàng, thất bại và
    đơn mới tạo chưa thanh toán (“Mới”, pending); GIỮ đơn đã thanh toán, đang giao, hoàn tất; ghi vào assumptions các trạng
    thái đã giữ và đã loại. Bảng tổng hợp (agg) không có cột trạng thái thường đã cộng cả đơn hủy, trả hàng: có bảng chi
    tiết (fct) với cột trạng thái thì tính tiền từ bảng chi tiết đó.
11. Câu đặt ngưỡng (“nhiều hơn 100 đơn hủy”, “trên 10%”): lọc bằng đúng đại lượng đó (HAVING/WHERE so với đúng con số) và
    trả chính đại lượng đó làm cột số đo.
12. Câu hỏi PHÂN BỐ một số đo (giá trị đơn phân bố thế nào, thời gian giao thường bao lâu): không tự đặt mốc khoảng. Chia
    đều 10 khoảng từ min tới p99: CTE lấy lo = min(x), p99 = percentile_cont(0.99) WITHIN GROUP (ORDER BY x), hi = max(x);
    b = LEAST(width_bucket(x, lo, p99 + 1e-9, 10), 11) (giá trị trên p99 vào khoảng 11). Mỗi khoảng trả SỐ, không ghép chữ:
    range_from = lo + (b - 1) * (p99 - lo) / 10, range_to = CASE WHEN b = 11 THEN hi ELSE lo + b * (p99 - lo) / 10 END (làm
    tròn 2 chữ số), cột số dòng trong khoảng; xếp theo b tăng dần. column_labels: range_from = tên đại lượng được chia (ví dụ
    “Giá trị đơn hàng”), range_to = “Đến”, cột đếm = “Số đơn” hay đúng thứ được đếm.

E. Chia nhóm
13. Câu đòi chia theo một cấp (miền, vùng, quốc gia, danh mục, năm…) thì nhóm theo đúng cột của cấp đó nếu <schema> có (cột
    area/zone/region cho “miền”), không thay bằng cấp chi tiết hơn. Không có cột cho cấp đó thì ghi rõ vào assumptions đang
    chia theo cấp nào. Bảng danh mục chi tiết có khóa trỏ lên cấp trên (kênh chi tiết → kênh, sản phẩm → danh mục): câu hỏi
    gọi tên cấp trên thì nối lên bảng cấp trên và nhóm theo cột tên của nó, không nhóm theo tên chi tiết kiểu “Kênh 1..20”.
    Câu hỏi giao dịch “đến từ đâu” (tỉnh, vùng của đơn hàng): dùng địa chỉ của KHÁCH HÀNG nếu <schema> có, nhất là khi đơn
    thuộc kênh online (website, ứng dụng, sàn); chỉ dùng địa điểm cửa hàng khi câu hỏi nói về cửa hàng hoặc không có địa chỉ
    khách. Ghi vào assumptions đang lấy địa điểm của khách hay của cửa hàng.
14. Không nhóm theo hay trả cột định danh cá nhân (họ tên, email, số điện thoại, địa chỉ của NGƯỜI) trừ khi câu hỏi xin
    đích danh; dùng mã (id) thay thế. Đối tượng không phải người (cửa hàng, sản phẩm, kênh, nhà cung cấp) thì trả cột TÊN,
    kèm mã nếu tên có thể trùng. Có hai cột tên cùng nghĩa khác ngôn ngữ (category và category_pt) thì dùng cột không có
    hậu tố ngôn ngữ.
15. Cột mã có ghi chú {mã ngẫu nhiên, warehouse không có tên}: câu thống kê hay xếp hạng đối tượng KHÔNG phải người mà chỉ
    có mã này thì không nhóm theo mã; nhóm theo cấp có tên gần nhất (danh mục, loại…) và ghi “warehouse không có tên
    <đối tượng>, nên thống kê theo <cấp>” vào assumptions. Chỉ trả mã khi câu hỏi xin đích danh từng mã.
16. Câu hỏi nhóm hay kỳ nào cao nhất, thấp nhất: trả MỌI nhóm sắp theo số đo, không LIMIT 1, để thấy nhóm đứng đầu hơn các
    nhóm khác bao nhiêu. Chỉ giới hạn số dòng khi câu hỏi xin top N.

F. Trình bày
17. Alias cột kết quả bằng tiếng Anh snake_case, đúng nội dung thật của cột (province_name giữ là province_name, không đổi
    thành region_name). Cột số đo đặt cuối. Kết quả chia nhóm thì ORDER BY số đo giảm dần, chia theo thời gian thì xếp
    thời gian tăng dần.
18. column_labels: nhãn tiếng Việt có dấu, ngắn (1–4 từ) cho từng alias, gọi đúng thứ cột nguồn chứa, ví dụ
    {"order_count": "Số đơn hủy", "province_name": "Tỉnh", "area": "Miền"}. Không dùng chữ “Tên” ở đầu nhãn cột chia nhóm.
19. assumptions viết cho người đọc kết quả: nói cách hiểu dữ liệu (bảng, cột, kỳ, bộ lọc đã chọn), không nhắc lại hướng dẫn
    trong prompt này.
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
    return (f"Câu trước: {b['question']}\nSQL câu trước:\n{sql}\n"
            "Câu hỏi là câu hỏi tiếp của câu trước: GIỮ NGUYÊN cách tính số đo, các điều kiện lọc (trạng thái, loại…) và đường join "
            "xác định nhóm của SQL câu trước (ví dụ miền lấy theo bảng nào: khách hay cửa hàng), chỉ đổi đúng phần câu hỏi đổi. "
            "Nếu buộc phải đổi thì ghi lý do vào assumptions.")


def _focus(st: dict[str, Any]) -> str:
    from lvda.rag.understand import focus_text

    parts = [focus_text(st.get("reading"))] if st.get("reading") else []
    if (st.get("time_ctx") or {}).get("main") and counts_people(st):
        parts.append(PEOPLE_HINT)
    if (st.get("turn") or {}).get("label") == "why":
        parts.append(WHY_HINT)  # T1 xếp câu là “vì sao” mà kho chưa có chỉ số chuẩn để tách nhỏ (graph.n_why → m0)
    return "; ".join(p for p in parts if p)


WHY_HINT = ("Câu hỏi vì sao một con số tăng hay giảm: dữ liệu không ghi nguyên nhân, nên KHÔNG kết luận thiếu dữ liệu vì thế. Trả "
            "số của kỳ được hỏi và kỳ liền trước (mỗi kỳ một cột), chia theo MỘT chiều có trong schema giải thích được nhiều nhất "
            "(kênh, khu vực, danh mục, cửa hàng…), kèm cột chênh lệch, sắp theo chênh lệch; để người đọc thấy thay đổi tập trung "
            "ở nhóm nào. Ghi vào assumptions là số liệu chỉ cho biết thay đổi nằm ở đâu, chưa phải nguyên nhân.")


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
        # LLM tự khai là đã tính một con số khác thứ được hỏi (“không có chi phí nên tính doanh thu”): luật 7 cấm trả số thay thế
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
    """“bảng.cột” của các cột được nhóm ở câu SELECT ngoài cùng (GROUP BY, không có thì cột không tổng hợp trong SELECT).
    GROUP BY theo số thứ tự (“GROUP BY 1, 2, 3, b”) đổi về đúng biểu thức trong SELECT: trước đây các số bị bỏ qua, chỉ còn
    “b”, nên phân bố lương theo vùng (cột 1 là area) bị báo nhóm lệch đối tượng rồi bị từ chối."""
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return []
    alias = {t.alias_or_name: t.name for t in tree.find_all(exp.Table)}
    group = tree.args.get("group")
    selects = list(tree.selects)
    if group:
        exprs = []
        for g in group.expressions:
            if isinstance(g, exp.Literal) and g.is_int and 1 <= int(g.this) <= len(selects):
                g = selects[int(g.this) - 1]
            exprs.append(g)
    else:
        exprs = [s for s in selects if not s.find(exp.AggFunc)]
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


def _period_in_sql(sql: str, tm: dict[str, Any]) -> bool:
    """SQL có nhắc tới kỳ được hỏi không: ngày đầu, ngày cuối (cả dạng ngày cuối cùng của kỳ) hoặc năm của kỳ. Có tham số
    (:p1) thì không xét được, coi như có."""
    from datetime import date, timedelta

    if re.search(r"(?<![:\w]):[a-z_]\w*", sql, re.I):
        return True
    try:
        s, e = date.fromisoformat(str(tm["start"])[:10]), date.fromisoformat(str(tm["end"])[:10])
    except (KeyError, ValueError):
        return True
    marks = {s.isoformat(), e.isoformat(), (e - timedelta(days=1)).isoformat()}
    if any(m in sql for m in marks):
        return True
    return any(re.search(rf"\b{y}\b", sql) for y in range(s.year, (e - timedelta(days=1)).year + 1))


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
    tf = time_filtered(sql, cat) if time_main else None
    if time_main and tf and time_main.get("start") and not _period_in_sql(sql, time_main):
        # có lọc trên cột thời gian nhưng không phải kỳ được hỏi (“năm 2024” mà SQL lấy MAX(report_date)): con số là của kỳ khác
        out.append(finding("Q03", "high", f"Câu hỏi hỏi {time_main['label']} nhưng điều kiện thời gian trong SQL không theo kỳ đó. "
                                          f"Lọc khoảng [{time_main['start']}, {time_main['end']}) trên cột thời gian nghiệp vụ; "
                                          "bảng ảnh chụp thì lấy lần chụp cuối trong kỳ.", "", fix={"time": True}))
    if time_main and tf is False:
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
    derived = pii_derived(sql, cat)
    if derived:
        # SQL tự chế một thuộc tính bằng cách biến đổi cột cá nhân (giới tính từ chữ số của số CCCD, tuổi từ mã…): con số dựa
        # trên quy ước bịa, lại đụng dữ liệu cá nhân. Xét theo cấu trúc SQL, không theo chữ của câu hỏi
        out.append(finding("Q05", "high", f"SQL suy ra một thuộc tính bằng cách biến đổi cột dữ liệu cá nhân {', '.join(derived)}, "
                                          "không dùng cột thuộc tính có sẵn. Không suy thuộc tính từ cột cá nhân: bảng của đối tượng "
                                          "không có cột chứa thuộc tính câu hỏi hỏi thì đặt answerable=false và ghi missing_data.",
                           ", ".join(derived), fix={"pii_derived": derived}))
    names = understand.val(reading, "names")
    if not (names if names is not None else NAME_ASK.search(question_ascii)):
        out = [{**f, "severity": "high", "message_vi": f["message_vi"] + " Câu hỏi không xin đích danh: dùng mã thay cho cột này."}
               if f["rule"] == "V10" and f["severity"] != "high" and not derived else f for f in out]
    return out


def pii_derived(sql: str, cat) -> list[str]:
    """Cột cá nhân bị biến đổi (CASE, cắt chuỗi, chia lấy dư…) thành một cột kết quả hay cột nhóm, ngoài hàm tổng hợp.
    Cột cá nhân trả nguyên (V10) hay dùng trong điều kiện lọc không tính."""
    if cat is None or not getattr(cat, "pii", None):
        return []
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return []
    tables = {f"{t.db}.{t.name}" for t in tree.find_all(exp.Table) if t.db}
    by_name: dict[str, str] = {}
    for full in cat.pii:
        t, _, c = full.rpartition(".")
        if t in tables:
            by_name[c.lower()] = full
    found: set[str] = set()
    for sel in tree.find_all(exp.Select):
        group = sel.args.get("group")
        for e in list(sel.expressions) + (list(group.expressions) if group else []):
            node = e.this if isinstance(e, exp.Alias) else e
            if isinstance(node, exp.Column) or node.find(exp.AggFunc):
                continue
            found |= {by_name[c.name.lower()] for c in node.find_all(exp.Column) if c.name.lower() in by_name}
    return sorted(found)


def _where_preds(sql: str, cat: Any = None) -> dict[str, str] | None:
    """Điều kiện lọc không phải thời gian, theo tên cột → điều kiện đã bỏ tên bảng (“status → status NOT IN ('Hủy', …)”).
    Chỉ lấy điều kiện một cột trong WHERE (mọi tầng). None khi không phân tích được."""
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return None
    alias = {t.alias_or_name: f"{t.db}.{t.name}" if t.db else t.name for t in tree.find_all(exp.Table)}
    out: dict[str, str] = {}
    for w in tree.find_all(exp.Where):
        conj = list(w.this.flatten()) if isinstance(w.this, exp.And) else [w.this]  # type: ignore[no-untyped-call]
        for p in conj:
            cols = list(p.find_all(exp.Column))
            if len({c.name for c in cols}) != 1 or p.find(exp.Select):
                continue
            c = cols[0]
            full = alias.get(c.table)
            if TIME_NAME.search(c.name) or (cat is not None and full and cat.is_time(f"{full}.{c.name}")):
                continue  # kỳ do câu hỏi quyết, M0 kiểm riêng
            q = p.copy()
            for cc in q.find_all(exp.Column):
                cc.set("table", None)
            key, text = c.name.lower(), q.sql(dialect="postgres").lower()
            out[key] = f"{out[key]} AND {text}" if key in out else text
    return out


def basis_checks(sql: str, basis_sql: str | None, linked: list[dict[str, Any]], cat: Any = None) -> list[dict[str, Any]]:
    """Q06: câu hỏi tiếp mà SQL mới đổi điều kiện lọc của câu trước (cùng cột, khác điều kiện) trong khi người dùng không nêu
    giá trị mới nào cho cột đó. Ví dụ câu trước lọc “status NOT IN ('Hủy','Trả hàng','Mới')”, câu tiếp “kỹ hơn miền Bắc” lại
    lọc “status IN ('Hoàn tất', …)”: tổng các tỉnh không còn khớp số miền vừa trả. Xét theo cấu trúc SQL; giá trị người dùng
    nêu lấy từ liên kết giá trị M8 (linked), không dò chữ trong câu. Bỏ hẳn một điều kiện thì chỉ cảnh báo (có thể người dùng
    muốn bỏ)."""
    from lvda.verifier.rules import finding

    if not basis_sql:
        return []
    old, new = _where_preds(basis_sql, cat), _where_preds(sql, cat)
    if not old or new is None:
        return []
    asked = {str(v.get("column", "")).rsplit(".", 1)[-1].lower() for v in linked or []}
    out = []
    for col, pred in old.items():
        if col in asked:
            continue
        if col in new and new[col] != pred:
            out.append(finding("Q06", "high", f"Câu hỏi tiếp câu trước nhưng SQL đổi điều kiện lọc trên {col}: câu trước “{pred}”, "
                                              f"SQL này “{new[col]}”. Giữ đúng điều kiện của câu trước để số khớp với lượt trước.",
                               new[col], fix={"keep": pred}))
        elif col not in new:
            out.append(finding("Q06", "medium", f"SQL bỏ điều kiện lọc “{pred}” của câu trước; số có thể không khớp lượt trước.",
                               pred, fix={"keep": pred}))
    return out


SNAPSHOT_TABLE = re.compile(r"snapshot|(^|_)snap(_|$)|(^|_)balances?($|_)", re.I)  # tên bảng trong schema, không phải câu hỏi
LEVEL_COL = re.compile(r"(^|_)(on_hand|balance|closing|stock_level|ton_kho|so_du)(_|$)", re.I)
TECH_TIME = re.compile(r"^_|(^|_)(updated|loaded|ingested|synced|modified)(_at|_on)?$", re.I)


def snapshot_checks(sql: str, cat: Any) -> list[dict[str, Any]]:
    """Q07: cộng (SUM) một cột mức tồn (số tồn, số dư) của bảng ẢNH CHỤP mà không chốt thời điểm chụp: mỗi lần chụp là toàn
    bộ tồn tại thời điểm đó, cộng qua mọi lần chụp là cộng trùng (trace 17/12: tổng 7.506.484 là cộng 3.000 lần chụp; chỉ lần
    mới nhất là 977). Bảng ảnh chụp nhận theo tên bảng/cột trong schema. “Chốt” là có nhắc tới cột thời gian nghiệp vụ của
    bảng đó ở bất kỳ đâu trong câu (lọc, nhóm, cửa sổ ROW_NUMBER theo thời điểm, truy vấn con MAX)."""
    from lvda.verifier.rules import finding

    if cat is None:
        return []
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return []
    alias = {t.alias_or_name: f"{t.db}.{t.name}" if t.db else t.name for t in tree.find_all(exp.Table)}
    used_time: set[tuple[str, str]] = set()
    for c in tree.find_all(exp.Column):
        full = alias.get(c.table) if c.table else (next(iter(alias.values())) if len(set(alias.values())) == 1 else None)
        if full and cat.is_time(f"{full}.{c.name}") and not TECH_TIME.search(c.name):
            used_time.add((full, c.name))
    out = []
    seen = set()
    for agg in tree.find_all(exp.Sum):
        for c in agg.find_all(exp.Column):
            full = alias.get(c.table) if c.table else (next(iter(alias.values())) if len(set(alias.values())) == 1 else None)
            if not full or full not in cat.columns or full in seen:
                continue
            name = full.rsplit(".", 1)[-1]
            if not (SNAPSHOT_TABLE.search(name) or LEVEL_COL.search(c.name)):
                continue
            times = [k for k in cat.columns[full] if cat.is_time(f"{full}.{k}") and not TECH_TIME.search(k)]
            if not times or any((full, k) in used_time for k in times):
                continue
            seen.add(full)
            out.append(finding("Q07", "high", f"Bảng {name} là ảnh chụp theo thời điểm ({', '.join(times)}): cộng {c.name} qua mọi "
                                              "lần chụp là cộng trùng. Lấy lần chụp mới nhất của từng đối tượng (ROW_NUMBER() OVER "
                                              f"(PARTITION BY khóa ORDER BY {times[0]} DESC) = 1, hoặc lọc {times[0]} tại thời điểm "
                                              "của kỳ hỏi) rồi mới cộng; hỏi theo thời gian thì nhóm theo thời điểm chụp.",
                               f"SUM({c.name})", fix={"snapshot": full, "time": times[0]}))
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
