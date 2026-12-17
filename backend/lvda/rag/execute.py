"""M12 Thực thi an toàn và M13 Soạn đáp án + Numeric Guard.

M12.1 Cổng EXPLAIN (FORMAT JSON) 3 tiêu chí: trần Total Cost/Plan Rows; Seq Scan không Filter trên bảng lớn;
      Nested Loop không điều kiện join (tích Đề-các).
M12.2 Chạy SQL chính và SQL đối chiếu chuẩn song song (cùng bộ lọc), role chỉ đọc, timeout, giới hạn dòng.
M12.3 Bind tham số :pN ở tầng driver (giá trị không bao giờ nằm trong văn bản SQL đã ghi log/gửi model).
M12.5 Gắn độ tươi dữ liệu (mốc đồng bộ / ngày dữ liệu mới nhất).
M13   Template tất định, Numeric Guard (mọi con số phải có trong kết quả), nguồn lineage, màu theo phán quyết.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg

from lvda import config
from lvda.agent.answer import _label, compose, format_value, guard_numbers
from lvda.db import _jsonable


def _bind(sql: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not params:
        return sql, {}
    s = sql.replace("%", "%%")
    s = re.sub(r":(p\d+)\b", lambda m: f"%({m.group(1)})s", s)
    return s, params


def _walk(node: dict[str, Any]):
    yield node
    for ch in node.get("Plans", []) or []:
        yield from _walk(ch)


def explain_gate(sql: str, params: dict[str, Any], strict: bool) -> dict[str, Any]:
    s, p = _bind(sql, params)
    with psycopg.connect(config.READER_DSN, autocommit=False) as conn:
        conn.execute(f"SET LOCAL statement_timeout = {config.STATEMENT_TIMEOUT_MS}")
        cur = psycopg.ClientCursor(conn)
        cur.execute("EXPLAIN (FORMAT JSON) " + s, p or None)
        plan = cur.fetchone()[0][0]["Plan"]
        conn.rollback()
    issues, warnings = [], []
    if plan.get("Total Cost", 0) > config.EXPLAIN_MAX_COST:
        issues.append(f"Chi phí ước tính {plan['Total Cost']:.0f} vượt trần {config.EXPLAIN_MAX_COST:.0f}")
    for n in _walk(plan):
        if n.get("Node Type") == "Seq Scan" and not n.get("Filter") and n.get("Plan Rows", 0) > config.EXPLAIN_FACT_ROWS:
            msg = f"Quét toàn bảng {n.get('Schema', '')}.{n.get('Relation Name')} (~{n['Plan Rows']:,} dòng) không có bộ lọc"
            (issues if strict and n["Plan Rows"] > config.EXPLAIN_BLOCK_ROWS else warnings).append(msg)
        if n.get("Node Type") == "Nested Loop" and not n.get("Join Filter"):
            kids = n.get("Plans", [])
            parameterized = any("Index Cond" in k or "Recheck Cond" in k or k.get("Node Type") in ("Memoize", "Materialize")
                                and any("Index Cond" in g for g in _walk(k)) for k in kids)
            if not parameterized and all(k.get("Plan Rows", 0) > 1 for k in kids):
                issues.append("Nested Loop không có điều kiện join (tích Đề-các)")
    return {"ok": not issues, "issues": issues, "warnings": warnings, "total_cost": plan.get("Total Cost"),
            "plan_rows": plan.get("Plan Rows")}


def run(sql: str, params: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str | None]:
    s, p = _bind(sql, params or {})
    try:
        with psycopg.connect(config.READER_DSN, autocommit=False) as conn:
            conn.execute(f"SET LOCAL statement_timeout = {config.STATEMENT_TIMEOUT_MS}")
            conn.execute("SET LOCAL default_transaction_read_only = on")
            cur = conn.execute(s, p or None)
            cols = [d.name for d in cur.description] if cur.description else []
            rows = cur.fetchmany(config.MAX_ROWS + 1)
            conn.rollback()
    except psycopg.errors.QueryCanceled:
        return None, "Truy vấn chạy quá 10 giây nên đã bị hủy."
    except psycopg.Error as e:
        return None, f"Lỗi khi chạy SQL: {str(e).splitlines()[0]}"
    out = [[_jsonable(v) for v in r] for r in rows[:config.MAX_ROWS]]
    for j, c in enumerate(cols):
        # EXTRACT(YEAR …) trả numeric: 2024 thành 2024.0 trên bảng, biểu đồ, câu chữ. Cột thời gian toàn số nguyên thì để int
        vals = [r[j] for r in out if r[j] is not None]
        if vals and TIME_COL.search(c) and all(isinstance(v, float) and v.is_integer() for v in vals):
            for r in out:
                if r[j] is not None:
                    r[j] = int(r[j])
    for j, c in enumerate(cols):
        # DATE_TRUNC('quarter', …) trả ngày đầu quý (“2024-04-01”): đọc như tháng 4 là sai. Đổi thành “2024-Q2” (vẫn xếp đúng)
        if QUARTER_COL.search(c):
            for r in out:
                m = re.match(r"(\d{4})-(\d{2})-01", str(r[j] or ""))
                if m and int(m.group(2)) in (1, 4, 7, 10):
                    r[j] = f"{m.group(1)}-Q{(int(m.group(2)) - 1) // 3 + 1}"
                elif m2 := re.fullmatch(r"(\d{4})-?Q?([1-4])", str(r[j] or "")):  # TO_CHAR(…, 'YYYY-Q') → “2025-4”
                    r[j] = f"{m2.group(1)}-Q{m2.group(2)}"
    return {"columns": cols, "rows": out, "truncated": len(rows) > config.MAX_ROWS}, None


def run_with_reference(sql: str, params: dict[str, Any], ref_sql: str | None):
    """SQL chính và SQL đối chiếu chạy song song."""
    if not ref_sql:
        return run(sql, params), None
    with ThreadPoolExecutor(2) as ex:
        a, b = ex.submit(run, sql, params), ex.submit(run, ref_sql, {})
        return a.result(), b.result()


# ------------------------------------------------------------------ M13
def single_valued(result: dict | None, sql: str, labels: dict[str, str]) -> dict[str, Any] | None:
    """Cột chia nhóm (không phải số đo cuối, không phải cột số) có đúng một giá trị trên ≥ 2 dòng, mà SQL không tự lọc cột
    đó bằng một giá trị (WHERE x = …): kết quả không chia được theo cột này."""
    import sqlglot
    from sqlglot import exp

    rows, cols = (result or {}).get("rows") or [], (result or {}).get("columns") or []
    if len(rows) < 2 or len(cols) < 2:
        return None
    fixed: set[str] = set()
    try:
        for w in sqlglot.parse_one(sql, read="postgres").find_all(exp.Where):
            for eq in w.find_all(exp.EQ):
                fixed |= {c.name.lower() for c in eq.find_all(exp.Column)}
    except sqlglot.errors.ParseError:
        pass
    for i, c in enumerate(cols[:-1]):
        vals = {r[i] for r in rows}
        v = next(iter(vals))
        if len(vals) == 1 and v is not None and not isinstance(v, (int, float)) and c.lower() not in fixed:
            return {"column": c, "label": labels.get(c) or c, "value": v}
    return None


def same_result(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    """Hai bảng kết quả trùng cột và trùng từng giá trị (số so sau khi làm tròn, vì bản đã lưu là JSON)."""
    if not a or not b or not a.get("rows") or list(a.get("columns") or []) != list(b.get("columns") or []):
        return False
    ra, rb = a["rows"], b.get("rows") or []
    if len(ra) != len(rb):
        return False

    def norm(v: Any) -> Any:
        try:
            return round(float(v), 6) if not isinstance(v, (str, bool)) and v is not None else v
        except (TypeError, ValueError):
            return str(v)

    return all([norm(x) for x in r1] == [norm(x) for x in r2] for r1, r2 in zip(ra, rb, strict=True))


def answer_metric(metric: dict, slots: dict[str, Any], result: dict[str, Any], question: str) -> dict[str, Any]:
    interp = {"time": slots.get("time"), "dimension": slots.get("dimension"), "top": slots.get("top"),
              "dimension_label": None}
    if slots.get("dimension"):
        from lvda.agent.nlu import DIMENSIONS

        interp["dimension_label"] = DIMENSIONS[slots["dimension"]]["label"]
    return compose(metric, interp, result)


def is_empty(result: dict[str, Any] | None) -> bool:
    """Không dòng nào, hoặc cột số đo (cột cuối) toàn NULL: SUM trên tập rỗng ra 1 dòng NULL, không phải kết quả thật."""
    if not result:
        return False
    rows = result.get("rows") or []
    return not rows or all(r[-1] is None for r in rows)


COND_ASK = re.compile(r"\b(nhieu hon|it hon|tren|duoi|lon hon|nho hon|cao hon|thap hon|vuot|it nhat|toi thieu|toi da|>=?|<=?)\s*\d")


def _plain(s: str) -> str:
    from lvda.rag.turn import _ascii

    return _ascii(s or "")


HEXLIKE = re.compile(r"^[0-9a-f]{16,}$|^[0-9a-f]{8}-[0-9a-f]{4}-", re.I)
RATE_COL = re.compile(r"(rate|ratio|pct|percent|share|proportion|fraction|ty_le|ti_le|ty_trong)", re.I)  # cả “…_percentage”, “share_pct”


def _col_words(col: str) -> str:
    """Tên cột kết quả đọc được: “late_rate” → “late rate”."""
    return re.sub(r"_+", " ", str(col)).strip() or "kết quả"


def _short(col: str, v: Any) -> str:
    """Mã băm 32 ký tự không ai đọc được: ghi “product_id 513f5b5e…” thay vì cả chuỗi."""
    s = str(v)
    return f"{col} {s[:8]}…" if HEXLIKE.match(s) else s


def _fmt_for(col: str, values: list[Any]) -> str:
    nums = [float(v) for v in values if isinstance(v, (int, float))]
    if RATE_COL.search(str(col)) and nums and all(0 <= v <= 1 for v in nums):
        return "percent"  # cột tỷ lệ 0–1 đọc là phần trăm (0,09 → 9,0%)
    return "integer" if nums and all(float(v).is_integer() for v in nums) else "number"


def adhoc_columns(result: dict[str, Any], labels: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Nhãn và định dạng từng cột của kết quả ad-hoc (nhãn tiếng Việt do bước sinh SQL đặt, không có thì đọc từ alias)."""
    labels = labels or {}
    rows, out = result.get("rows") or [], []
    for j, c in enumerate(result.get("columns") or []):
        vals = [r[j] for r in rows]
        num = bool(vals) and all(isinstance(v, (int, float)) or v is None for v in vals) and not re.search(r"(^id$|_id$|year|nam)", str(c))
        lab = labels.get(c) or _col_words(c)
        if not num:
            lab = re.sub(r"^(tên|ten)\s+(?=\S)", "", lab, flags=re.I)  # “Tên tỉnh” → “Tỉnh”: cột chia nhóm gọi theo thứ nó chứa
        out.append({"key": c, "label": lab[:1].upper() + lab[1:], "kind": "measure" if num else "dimension",
                    "format": _fmt_for(c, vals) if num else None, "unit": None})
    return out


def answer_adhoc(result: dict[str, Any], question: str, stale: dict[str, str] | None = None, no_data: bool = False,
                 period: str | None = None, labels: dict[str, str] | None = None) -> dict[str, Any]:
    rows, cols = result["rows"], result["columns"]
    labels = labels or {}
    if no_data or is_empty(result):
        why = "; ".join(f"bảng {t.split('.', 1)[-1]} mới có dữ liệu tới {d}" for t, d in (stale or {}).items())
        lead = f"Không có dữ liệu cho {period}" if period and no_data else "Không có dữ liệu cho câu hỏi này"
        tail = f": {why}." if why else ": truy vấn trả về trống."
        from lvda.rag.generate import asks_threshold

        th = asks_threshold(question)  # JEV; không chắc thì luật “hơn 100”, “trên 10%”
        if not no_data and not why and (th if th is not None else COND_ASK.search(_plain(question))):
            # “bang nào có hơn 100 đơn hủy”: trống nghĩa là không nhóm nào đạt điều kiện, không phải thiếu dữ liệu
            lead, tail = "Không có nhóm nào thỏa điều kiện trong câu hỏi" + (f" ({period})" if period else ""), \
                ". Truy vấn chạy bình thường nhưng không có dòng nào đạt ngưỡng."
        return {"text": lead + tail, "headline": None, "empty": True,
                "numbers": [n for d in (stale or {}).values() for n in d.split("/")]}
    last = rows[0][-1]
    measure = (labels.get(cols[-1]) or _col_words(cols[-1])).lower()
    if len(rows) == 1 and len(cols) == 1 and isinstance(last, (int, float)):
        v = format_value(last, _fmt_for(cols[0], [last]))
        return {"text": f"{measure[:1].upper() + measure[1:]}{' ' + period if period else ''}: {v}.", "headline": v,
                "headline_note": measure}
    if isinstance(last, (int, float)) and len(cols) >= 2:
        from lvda.rag import cues

        # câu hỏi về quan hệ giữa hai số đo (JEV đọc): mới nói hệ số tương quan; không thì nói mức và xu hướng
        out = _grouped_text(rows, cols, labels, measure, truncated=bool(result.get("truncated")),
                            relation=cues.get(question, "ask") == "relation")
        named = _named_rows(rows, cols, question)
        if named and len(rows) > 1 and len(cols) == 2:
            # “miền bắc chiếm bao nhiêu phần”: câu hỏi nêu tên nhóm có trong kết quả → nói số của nhóm đó trước, rồi mới
            # tới ý chung của cả bảng (tra tên trong kết quả, không đoán theo chữ của câu hỏi)
            fmt = _fmt_for(cols[-1], [r[-1] for r in rows if isinstance(r[-1], (int, float))])
            ranked = sorted([r for r in rows if isinstance(r[-1], (int, float))], key=lambda r: -r[-1])
            lead = "; ".join(f"{_label(r[0])}: {measure} {format_value(r[-1], fmt)}, đứng thứ {ranked.index(r) + 1}/{len(ranked)}"
                             for r in named if r in ranked)
            if lead:
                out = {**out, "text": f"{lead[:1].upper() + lead[1:]}. {out['text']}",
                       "numbers": [*out.get("numbers", []), *[str(ranked.index(r) + 1) for r in named if r in ranked],
                                   str(len(ranked))]}
        return out
    return {"text": f"Có {len(rows)} kết quả{' (đã cắt bớt)' if result.get('truncated') else ''}, xem ở bảng.", "headline": None,
            "numbers": [str(len(rows))]}


RANGE_FROM = re.compile(r"(^|_)(range_)?(from|start|lo|low|lower|min)(_|$)|^range_from$", re.I)
RANGE_TO = re.compile(r"(^|_)(range_)?(to|end|hi|high|upper|max)(_|$)|^range_to$", re.I)


def percent_scale(result: dict[str, Any], labels: dict[str, str], sql: str) -> tuple[dict[str, Any], dict[str, str]]:
    """Cột tỷ lệ mà SQL đã nhân 100 (13,33 thay cho 0,1333; nhãn “Tỷ lệ … (%)”): chia lại 100 để bảng, biểu đồ và câu chữ cùng
    hiện “13,3%”, như lượt tính tỷ lệ dạng 0–1. Không thấy SQL nhân 100 thì giữ nguyên."""
    cols, rows = result.get("columns") or [], result.get("rows") or []
    if not rows or not re.search(r"\*\s*100(\.0*)?\b|\b100(\.0*)?\s*\*", sql or ""):
        return result, labels
    fix = []
    for j, c in enumerate(cols):
        vals = [r[j] for r in rows if isinstance(r[j], (int, float))]
        if RATE_COL.search(str(c)) and vals and len(vals) == sum(r[j] is not None for r in rows) \
                and all(0 <= v <= 100 for v in vals) and max(vals) > 1:
            fix.append(j)
    if not fix:
        return result, labels
    rows2 = [[(v / 100 if j in fix and isinstance(v, (int, float)) else v) for j, v in enumerate(r)] for r in rows]
    labels2 = {**labels, **{cols[j]: re.sub(r"\s*\(%\)\s*$", "", labels[cols[j]]) for j in fix if cols[j] in labels}}
    return {**result, "rows": rows2}, labels2


def distribution(result: dict[str, Any], labels: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Kết quả câu hỏi PHÂN BỐ (luật 12: mỗi khoảng một dòng, cột số đầu khoảng, cuối khoảng, số dòng): đổi thành bảng
    “khoảng → số dòng” với nhãn số kiểu Việt (29,28–118,17), và câu trả lời lấy ĐẠI LƯỢNG được chia làm chủ ngữ (giá trị đơn
    hàng), không lấy cột đếm (“số đơn: tổng 8.811…” đọc như trả lời câu hỏi khác). Không phải dạng này thì None."""
    labels = labels or {}
    cols, rows = result.get("columns") or [], result.get("rows") or []
    lo = next((i for i, c in enumerate(cols) if RANGE_FROM.search(str(c))), None)
    hi = next((i for i, c in enumerate(cols) if RANGE_TO.search(str(c))), None)
    if lo is None or hi is None or lo == hi or len(rows) < 2:
        return None
    cnt = next((i for i in range(len(cols) - 1, -1, -1) if i not in (lo, hi) and not re.search(r"bucket|bin|idx|index", str(cols[i]), re.I)), None)
    if cnt is None or not all(isinstance(r[lo], (int, float)) and isinstance(r[hi], (int, float)) and isinstance(r[cnt], (int, float))
                              for r in rows):
        return None
    fmt = _fmt_for(cols[lo], [r[lo] for r in rows] + [r[hi] for r in rows])
    fmt = "number" if fmt == "integer" and any(float(r[hi]) != int(r[hi]) for r in rows) else fmt
    fv = lambda v: format_value(v, fmt)  # noqa: E731
    total = sum(r[cnt] for r in rows)
    if not total:
        return None
    subject = re.sub(r"^(từ|tu)\s+", "", labels.get(cols[lo]) or "", flags=re.I).strip() or "Giá trị"
    unit = re.sub(r"^(số lượng|số|so luong|so)\s+", "", (labels.get(cols[cnt]) or _col_words(cols[cnt])).lower()) or "dòng"
    names = [f"{fv(r[lo])}–{fv(r[hi])}" for r in rows]
    peak = max(range(len(rows)), key=lambda i: rows[i][cnt])
    acc, half, ninety = 0, None, None
    for i, r in enumerate(rows):
        acc += r[cnt]
        if half is None and acc >= total / 2:
            half = i
        if ninety is None and acc >= total * 0.9:
            ninety = i
    share = lambda n: f"{n / total * 100:.0f}%"  # noqa: E731
    parts = [f"{subject[:1].upper() + subject[1:]} từ {fv(rows[0][lo])} đến {fv(rows[-1][hi])}",
             f"nhiều nhất trong khoảng {names[peak]} ({format_value(rows[peak][cnt], 'integer')} {unit}, {share(rows[peak][cnt])})"]
    if half is not None:
        parts.append(f"một nửa số {unit} không quá {fv(rows[half][hi])}")
    if ninety is not None and ninety != half:
        parts.append(f"90% không quá {fv(rows[ninety][hi])}")
    text = "; ".join(parts) + "."
    nums = [fv(rows[0][lo]), fv(rows[-1][hi]), names[peak], format_value(rows[peak][cnt], "integer"), share(rows[peak][cnt])]
    if half is not None:
        nums.append(fv(rows[half][hi]))
    if ninety is not None:
        nums.append(fv(rows[ninety][hi]))
    from lvda.agent.answer import _NUM

    numbers = [n for s in nums for n in _NUM.findall(s)] + ["90"]  # khai báo đúng dạng số đã viết cho Numeric Guard
    count_label = labels.get(cols[cnt]) or _col_words(cols[cnt])
    shaped = {"columns": ["value_range", cols[cnt]], "rows": [[names[i], r[cnt]] for i, r in enumerate(rows)],
              "truncated": result.get("truncated", False)}
    answer = {"text": text, "headline": None, "numbers": numbers,
              "columns": [{"key": "value_range", "label": f"Khoảng {subject.lower()}", "kind": "dimension", "format": None, "unit": None},
                          {"key": cols[cnt], "label": count_label[:1].upper() + count_label[1:], "kind": "measure",
                           "format": "integer", "unit": None}],
              "chart_data": {"histogram": {"title": f"Phân bố {subject.lower()}", "labels": names, "values": [r[cnt] for r in rows],
                                           "x_label": subject, "y_label": count_label, "peak": peak}}}
    return {"result": shaped, "answer": answer}


def _named_rows(rows: list[list[Any]], cols: list[str], question: str) -> list[list[Any]]:
    """Các dòng có tên nhóm (cột đầu, dạng chữ) xuất hiện nguyên trong câu hỏi, so không dấu. Tối đa 2 dòng; nhiều hơn thì
    câu hỏi không nhắm nhóm cụ thể nào."""
    q = f" {_plain(question)} "
    hits = []
    for r in rows:
        name = r[0]
        if not isinstance(name, str) or len(name.strip()) < 2:
            continue
        n = _plain(name).strip()
        if n and re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", q):
            hits.append(r)
    return hits if 0 < len(hits) <= 2 else []


AVG_COL = re.compile(r"(avg|mean|median|average|trung_binh|tb_|_tb$|score|rating|price|gia_)", re.I)
QUARTER_COL = re.compile(r"(^|_)(quarter|quy|qtr)(_|$)", re.I)
CUM_COL = re.compile(r"(cumulative|cum_|_cum|running|luy_ke|tich_luy|accumulated)", re.I)
TIME_COL = re.compile(r"(^|_)(month|year|quarter|week|date|day|thang|nam|quy|ngay|period)(_|$)", re.I)


def _names(vals: list[str], more: int) -> str:
    s = ", ".join(vals[:-1]) + f" và {vals[-1]}" if len(vals) > 1 else vals[0]
    return s + (f" cùng {more} nhóm khác" if more else "")


def _dim_label(c: str, labels: dict[str, str]) -> str:
    return re.sub(r"^(tên|ten)\s+(?=\S)", "", (labels.get(c) or _col_words(c)).lower())


def _val(v: Any) -> str:
    return str(int(v)) if isinstance(v, float) and v.is_integer() else _label(v)  # “2025-01-01” → “1/2025”


def _pct(a: float, b: float) -> str | None:
    if not a:
        return None
    p = (b - a) / abs(a) * 100
    # dưới 10% giữ một chữ số thập phân (“−0,3%”), làm tròn thành “+0%” thì đọc như không đổi
    s = f"{abs(p):.1f}".replace(".", ",") if abs(p) < 10 else f"{round(abs(p))}"
    return f"{'+' if p >= 0 else '−'}{s}%"


def _two_dim_text(rows: list[list[Any]], cols: list[str], labels: dict[str, str], measure: str, dims: list[int],
                  fmt: str) -> dict[str, Any]:
    """Kết quả chia theo HAI chiều (miền × năm, miền × loại chi phí): không gọi số dòng là “N miền”.
    - Một chiều là thời gian có 2 kỳ: so từng nhóm giữa hai kỳ (“Miền Nam 1,2 tr → 1,4 tr (+12%)”) và tổng hai kỳ.
    - Một chiều là thời gian nhiều kỳ: số nhóm, số kỳ, ô cao nhất.
    - Hai chiều loại: số nhóm mỗi chiều, nhóm chính có tổng cao nhất, ô cao nhất."""
    fv = lambda v: format_value(v, fmt)  # noqa: E731
    i, j = dims
    if TIME_COL.search(str(cols[i])) and not TIME_COL.search(str(cols[j])):
        i, j = j, i  # chiều chính là nhóm, chiều phụ là thời gian
    grid: dict[tuple[str, str], float] = {}
    for r in rows:
        if isinstance(r[-1], (int, float)):
            k = (_val(r[i]), _val(r[j]))
            grid[k] = grid.get(k, 0) + r[-1]  # còn dòng trùng nhóm thì cộng dồn, không lấy một dòng bất kỳ
    a_vals = list(dict.fromkeys(k[0] for k in grid))
    b_vals = sorted(dict.fromkeys(k[1] for k in grid)) if TIME_COL.search(str(cols[j])) else list(dict.fromkeys(k[1] for k in grid))
    da, db_ = _dim_label(cols[i], labels), _dim_label(cols[j], labels)
    m_cap = measure[:1].upper() + measure[1:]
    additive = fmt == "integer" or (fmt == "number" and not RATE_COL.search(str(cols[-1])) and not AVG_COL.search(str(cols[-1])))
    text_nums: list[str] = []
    if TIME_COL.search(str(cols[j])) and len(b_vals) == 2:
        p1, p2 = b_vals
        ranked = sorted(a_vals, key=lambda a: -(grid.get((a, p2)) or 0))
        parts = []
        for a in ranked[:4]:
            v1, v2 = grid.get((a, p1)), grid.get((a, p2))
            if v1 is None or v2 is None:
                continue
            pc = _pct(v1, v2)
            parts.append(f"{a} {fv(v1)} → {fv(v2)}" + (f" ({pc})" if pc else ""))
            text_nums += [pc[1:-1]] if pc else []
        lead = f"{m_cap} của {len(a_vals)} {da}, {p1} so với {p2}: " + "; ".join(parts)
        if len(a_vals) > 4:
            lead += f"; còn {len(a_vals) - 4} {da} khác"
            text_nums.append(str(len(a_vals) - 4))
        if additive:
            t1 = sum(v for (a, b), v in grid.items() if b == p1)
            t2 = sum(v for (a, b), v in grid.items() if b == p2)
            pc = _pct(t1, t2)
            lead += f". Tổng {fv(t1)} → {fv(t2)}" + (f" ({pc})" if pc else "")
            text_nums += [*re.findall(r"\d[\d.,]*\d|\d", fv(t1)), *re.findall(r"\d[\d.,]*\d|\d", fv(t2))] + ([pc[1:-1]] if pc else [])
        return {"text": lead + ".", "headline": None, "numbers": [str(len(a_vals)), *text_nums]}
    (ta, tb), top = max(grid.items(), key=lambda kv: kv[1])
    if TIME_COL.search(str(cols[j])):
        text = f"{m_cap} của {len(a_vals)} {da} qua {len(b_vals)} {db_}"
        if additive:
            # cả kỳ nhóm nào dẫn đầu (tổng), rồi mới tới ô cao nhất
            sums = {a: sum(v for (x, _), v in grid.items() if x == a) for a in a_vals}
            best = max(sums, key=lambda a: sums[a])
            text += f"; cả kỳ {best} dẫn đầu với {fv(sums[best])}"
            text_nums += re.findall(r"\d[\d.,]*\d|\d", fv(sums[best]))
        text += f"; ô cao nhất là {ta} {db_} {tb} ({fv(top)})."
        return {"text": text, "headline": None, "numbers": [str(len(a_vals)), str(len(b_vals)), *text_nums]}
    text = f"{m_cap} của {len(a_vals)} {da} chia theo {len(b_vals)} {db_}"
    if additive:
        sums = {a: sum(v for (x, _), v in grid.items() if x == a) for a in a_vals}
        best = max(sums, key=lambda a: sums[a])
        text += f". {best} cao nhất, tổng {fv(sums[best])}"
        text_nums += re.findall(r"\d[\d.,]*\d|\d", fv(sums[best]))
    text += f"; ô cao nhất là {ta}, {tb} ({fv(top)})."
    return {"text": text, "headline": None, "numbers": [str(len(a_vals)), str(len(b_vals)), *text_nums]}


def _corr_text(rows: list[list[Any]], cols: list[str], labels: dict[str, str], d: int, meas: list[int]) -> dict[str, Any]:
    """Một chiều chia, hai số đo KHÁC đơn vị (diện tích và doanh thu của từng cửa hàng): câu hỏi về quan hệ giữa hai số đo.
    Nói hệ số tương quan Pearson và mức độ, không nêu nhóm cao nhất (không trả lời câu hỏi)."""
    i, j = meas
    pts = [(float(r[i]), float(r[j])) for r in rows if isinstance(r[i], (int, float)) and isinstance(r[j], (int, float))]
    la, lb = (labels.get(cols[i]) or _col_words(cols[i])), (labels.get(cols[j]) or _col_words(cols[j]))
    dim = _dim_label(cols[d], labels)
    n = len(pts)
    mx, my = sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n
    sxy = sum((x - mx) * (y - my) for x, y in pts)
    sxx, syy = sum((x - mx) ** 2 for x, _ in pts), sum((y - my) ** 2 for _, y in pts)
    if not sxx or not syy:
        return {"text": f"{la} và {lb.lower()} của {n} {dim}: một trong hai số đo không đổi nên không đo được quan hệ.",
                "headline": None, "numbers": [str(n)]}
    r = sxy / (sxx * syy) ** 0.5
    a = abs(r)
    level = ("gần như không có quan hệ" if a < 0.2 else "quan hệ yếu" if a < 0.4 else "quan hệ vừa" if a < 0.7
             else "quan hệ chặt")
    way = "" if a < 0.2 else (", cùng chiều" if r > 0 else ", ngược chiều")
    rs = f"{r:.2f}".replace(".", ",").replace("-", "−")
    return {"text": f"Giữa {la[:1].lower() + la[1:]} và {lb[:1].lower() + lb[1:]} của {n} {dim}: {level}{way} (hệ số tương quan "
                    f"{rs}).", "headline": None, "numbers": [str(n), rs.lstrip("−")]}


def _pair_text(rows: list[list[Any]], cols: list[str], labels: dict[str, str], d: int, meas: list[int],
               fmt: str) -> dict[str, Any]:
    """Một chiều chia, hai cột số đo cùng đơn vị (“doanh thu 2024”, “doanh thu 2025”): so từng nhóm giữa hai cột."""
    fv = lambda v: format_value(v, fmt)  # noqa: E731
    i, j = meas
    la, lb = (labels.get(cols[i]) or _col_words(cols[i])), (labels.get(cols[j]) or _col_words(cols[j]))
    dim = _dim_label(cols[d], labels)
    ok = [r for r in rows if isinstance(r[i], (int, float)) and isinstance(r[j], (int, float))]
    parts, nums = [], [str(len(ok))]
    for r in sorted(ok, key=lambda r: -r[j])[:4]:
        pc = _pct(r[i], r[j])
        parts.append(f"{_val(r[d])} {fv(r[i])} → {fv(r[j])}" + (f" ({pc})" if pc else ""))
        nums += [pc[1:-1]] if pc else []
    text = f"{la} → {lb[:1].lower() + lb[1:]} của {len(ok)} {dim}: " + "; ".join(parts)
    if len(ok) > 4:
        text += f"; còn {len(ok) - 4} {dim} khác"
        nums.append(str(len(ok) - 4))
    if not (RATE_COL.search(cols[j]) or AVG_COL.search(cols[j])):
        t1, t2 = sum(r[i] for r in ok), sum(r[j] for r in ok)
        pc = _pct(t1, t2)
        text += f". Tổng {fv(t1)} → {fv(t2)}" + (f" ({pc})" if pc else "")
        nums += [*re.findall(r"\d[\d.,]*\d|\d", fv(t1)), *re.findall(r"\d[\d.,]*\d|\d", fv(t2))] + ([pc[1:-1]] if pc else [])
    return {"text": text + ".", "headline": None, "numbers": nums}


def _series_text(rows: list[list[Any]], cols: list[str], labels: dict[str, str], d: int, meas: list[int]) -> dict[str, Any]:
    """Nhiều số đo theo thời gian (“tình hình …”: số đơn và doanh thu theo tháng): kỳ gần nhất, thay đổi so với kỳ liền trước,
    và tổng cả khoảng cho số đo cộng được. Không nói hệ số tương quan: câu hỏi không hỏi quan hệ giữa hai số đo."""
    ok = sorted([r for r in rows if all(isinstance(r[j], (int, float)) for j in meas)], key=lambda r: str(r[d]))
    if not ok:
        return {"text": f"Có {len(rows)} kỳ, xem ở bảng.", "headline": None, "numbers": [str(len(rows))]}
    last, prev = ok[-1], (ok[-2] if len(ok) > 1 else None)
    nums = [str(len(ok)), *re.findall(r"\d+", _label(last[d])), *re.findall(r"\d+", _label(ok[0][d]))]
    if prev is not None:
        nums += re.findall(r"\d+", _label(prev[d]))
    now, total = [], []
    for j in meas:
        vals = [r[j] for r in ok]
        fv = (lambda f: (lambda v: format_value(v, f)))(_fmt_for(cols[j], vals))
        lab = labels.get(cols[j]) or _col_words(cols[j])
        lab = lab[:1].lower() + lab[1:]
        pc = _pct(prev[j], last[j]) if prev is not None else None
        now.append(f"{lab} {fv(last[j])}" + (f" ({pc} so với {_label(prev[d])})" if pc else ""))
        nums += [*re.findall(r"\d[\d.,]*\d|\d", fv(last[j]))] + ([pc[1:-1]] if pc else [])
        if not (RATE_COL.search(cols[j]) or AVG_COL.search(cols[j])):
            t = sum(vals)
            total.append(f"{lab} {fv(t)}")
            nums += re.findall(r"\d[\d.,]*\d|\d", fv(t))
    text = f"{_label(last[d])}: " + "; ".join(now) + "."
    if total and len(ok) > 1:
        text += f" Cả {len(ok)} kỳ từ {_label(ok[0][d])} đến {_label(last[d])}: " + "; ".join(total) + "."
    return {"text": text[:1].upper() + text[1:], "headline": None, "numbers": nums}


def _grouped_text(rows: list[list[Any]], cols: list[str], labels: dict[str, str], measure: str,
                  truncated: bool = False, relation: bool = False) -> dict[str, Any]:
    """Kết quả chia nhóm: MỘT câu nói ý chính, không lặp lại cái bảng/biểu đồ đã cho thấy. Gồm số nhóm (và tổng nếu cộng được),
    nhóm cao nhất, và mức chênh giữa các nhóm (đều hay dồn vào vài nhóm). Mọi số là số trong kết quả hoặc tính thẳng từ đó
    (tổng, số nhóm, tỷ trọng), khai báo trong "numbers" cho Numeric Guard."""
    vals = [r[-1] for r in rows if isinstance(r[-1], (int, float))]
    fmt = _fmt_for(cols[-1], vals)
    fv = lambda v: format_value(v, fmt)  # noqa: E731
    dims = [j for j in range(len(cols) - 1)
            if TIME_COL.search(str(cols[j])) or any(not isinstance(r[j], (int, float)) for r in rows if r[j] is not None)]
    if len(dims) == 2:
        return _two_dim_text(rows, cols, labels, measure, dims, fmt)
    meas = [j for j in range(len(cols)) if j not in dims]
    # cùng một số đo ở hai kỳ (“revenue_2024”, “revenue_2025”): tên cột trùng nhau khi bỏ phần năm/số. Hai số đo khác hẳn nhau
    # (diện tích, doanh thu) thì hỏi về quan hệ, dù cùng là số nguyên
    stem = lambda c: re.sub(r"(19|20)\d\d|\d+|_?(prev|cur|curr|last|this|before|after|truoc|nay)_?", "", str(c).lower()).strip("_")  # noqa: E731
    if len(dims) == 1 and len(meas) == 2 and stem(cols[meas[0]]) == stem(cols[meas[1]]):
        return _pair_text(rows, cols, labels, dims[0], meas, fmt)
    if len(dims) == 1 and len(meas) >= 2 and TIME_COL.search(str(cols[dims[0]])) and not relation:
        return _series_text(rows, cols, labels, dims[0], meas)
    if len(dims) == 1 and len(meas) == 2 and len(rows) >= 8:
        return _corr_text(rows, cols, labels, dims[0], meas)

    def name(r: list[Any]) -> str:
        # nhãn = các cột chữ (tên); chỉ có mã số thì ghi kèm tên cột; mã băm dài thì rút gọn
        txt = [_short(c, _label(x)) for c, x in zip(cols[:-1], r[:-1], strict=True) if not isinstance(x, (int, float))]
        return ", ".join(txt) or ", ".join(f"{labels.get(c) or c} {x}" for c, x in zip(cols[:-1], r[:-1], strict=True))

    dim = re.sub(r"^(tên|ten)\s+(?=\S)", "", (labels.get(cols[0]) or _col_words(cols[0])).lower())
    m_cap = measure[:1].upper() + measure[1:]
    n, numbers = len(rows), [str(len(rows))]
    hi, lo = max(vals), min(vals)
    if n == 1:
        # một nhóm (SQL trả nhóm đứng đầu bằng LIMIT 1): nói thẳng nhóm đó và số của nó, không “qua 1 tháng: cao nhất X, thấp
        # nhất X”. Không đoán cao hay thấp nhất: chiều xếp nằm ở câu hỏi, câu trả lời chỉ nêu điều kết quả cho thấy
        return {"text": f"{dim[:1].upper() + dim[1:]} {name(rows[0])}: {measure} {fv(rows[0][-1])}.", "headline": fv(rows[0][-1]),
                "numbers": numbers}
    if TIME_COL.search(str(cols[0])) and CUM_COL.search(str(cols[-1])):
        # cột lũy kế: số có nghĩa là giá trị tới kỳ cuối, cộng các dòng lũy kế lại là vô nghĩa
        last = max(rows, key=lambda r: str(r[0]))
        text = f"{m_cap} tới {_label(last[0])}: {fv(last[-1])}"
        per = [r[-2] for r in rows if len(cols) >= 3 and isinstance(r[-2], (int, float))]
        if per:
            pf = _fmt_for(cols[-2], per)
            text += f"; mỗi {dim} từ {format_value(min(per), pf)} đến {format_value(max(per), pf)}"
        return {"text": text + ".", "headline": None, "numbers": numbers}
    if TIME_COL.search(str(cols[0])) and len(cols) == 2:
        # chuỗi theo thời gian: nói đỉnh và đáy, không nói tổng
        top_r = next(r for r in rows if r[-1] == hi)
        low_r = next(r for r in rows if r[-1] == lo)
        return {"text": f"{m_cap} qua {n} {dim}: cao nhất {name(top_r)} ({fv(hi)}), thấp nhất {name(low_r)} ({fv(lo)}).",
                "headline": None, "numbers": numbers}
    tops = [name(r) for r in rows if r[-1] == hi]
    additive = fmt == "integer" and not RATE_COL.search(str(cols[-1])) and not AVG_COL.search(str(cols[-1])) and lo >= 0
    total = sum(vals)
    if len(tops) == n and n > 1:
        # mọi nhóm bằng nhau: danh sách có thể bị cắt giữa một nhóm đồng hạng, nói “cao nhất” là sai
        return {"text": f"Cả {n} {dim} đồng hạng, cùng {fv(hi)}" + (", có thể còn nhóm khác cùng mức này." if truncated else "."),
                "headline": None, "numbers": numbers}
    lead = f"{m_cap}: tổng {fv(total)}, ở {n} {dim}" if additive and not truncated else f"{m_cap} của {n} {dim}"
    if additive and not truncated:
        numbers += [str(total), *re.findall(r"\d[\d.,]*\d|\d", fv(total))]
    shown = tops[:3]
    best = f"cao nhất là {_names(shown, len(tops) - len(shown))} ({fv(hi)}{' mỗi nhóm' if len(tops) > 1 else ''})"
    if n >= 3 and lo > 0 and hi / lo <= 2:
        tail = f"Các {dim} khá đều, từ {fv(lo)} đến {fv(hi)}; {best}."
    elif additive and not truncated and total > 0 and hi / total >= 0.4 and len(tops) == 1:
        share = round(hi / total * 100)
        numbers.append(str(share))
        tail = f"{best[:1].upper() + best[1:]}, chiếm {share}% tổng."
    else:
        tail = f"{best[:1].upper() + best[1:]}."
    return {"text": f"{lead}. {tail}", "headline": None, "numbers": numbers}


def numeric_guard(text: str, result: dict[str, Any], question: str, allowed: list[str]) -> list[str]:
    return guard_numbers(text, result, question, allowed)
