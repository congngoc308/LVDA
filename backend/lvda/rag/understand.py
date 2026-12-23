"""U — phiếu hiểu câu hỏi: MỘT lần gọi JEV, nhiều câu hỏi có kiểu, các bước sau đọc chung.

JEV (TypeSafe) trả lời câu hỏi đóng (choice: chọn 1 trong ≤255 lựa chọn, noul: có/không) kèm xác suất, nhiều câu
trong một request, mỗi câu độc lập trên cùng `state`. JEV không trích giá trị tự do, nên kỳ cụ thể (tháng 11, tháng 12)
vẫn do luật M0 tính; JEV chỉ quyết *dạng* thời gian ("từng kỳ trong N kỳ gần nhất" hay "gộp N ngày").

Trường của phiếu (chỉ hỏi trường cần cho loại câu đang xét):
  label      loại lượt (khi luật + câu mẫu T1 chưa chắc)
  shape      một số / so sánh kỳ / xu hướng / xếp hạng / chia nhóm / liệt kê
  time       không có / một kỳ / từng kỳ trong N kỳ gần nhất / gộp N kỳ / từ đầu kỳ
  metric     id chỉ số trong sổ chỉ số, hoặc __none__
  entity     thứ được xếp hạng/chia nhóm: sản phẩm / khách / người bán / khu vực / không
  measure    xếp theo số lượng / tiền / số lần (để phát hiện câu mơ hồ)
  names      có xin đích danh người không (noul)
  table, column, direction, check   cho câu engineer (schema / lineage / quality)

Trường nào có p < ngưỡng thì coi như không có: bước sau tự dò bằng luật như trước. Không có khóa JEV → phiếu None,
toàn bộ hệ thống chạy như cũ.
"""

from __future__ import annotations

import contextvars
import json
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date
from typing import Any

from lvda import ablate, config
from lvda.rag import decision

SHAPES = {
    "single": "hỏi một con số tổng (cho một kỳ hoặc toàn bộ)",
    "compare": "so sánh hai hay nhiều kỳ với nhau (tháng này với tháng trước, 2 tháng gần nhất, năm nay với năm ngoái)",
    "trend": "xem diễn biến theo từng kỳ (theo tháng, xu hướng 12 tháng qua)",
    "rank": "xếp hạng: top, nhiều nhất, ít nhất, ai/cái gì/nơi nào đứng đầu",
    "breakdown": "chia con số theo nhóm (theo bang, theo danh mục) mà không xếp hạng",
    "list": "liệt kê các dòng chi tiết",
}
SHAPE_HINT = {
    "single": "Trả một con số tổng (một dòng), không nhóm",
    "trend": "Trả một dòng cho mỗi kỳ, sắp theo thời gian",
    "rank": "Xếp hạng giảm dần và giới hạn số dòng",
    "compare": "Trả mỗi kỳ một dòng (hoặc một cột) để so sánh",
}
TIME = {
    "none": "không nhắc tới thời gian",
    "one_period": "một kỳ cụ thể (tháng 3, năm 2018, tháng trước, quý này)",
    "each_of_last_n": "N kỳ gần nhất, người hỏi muốn biết từng kỳ ra sao: tăng hay giảm, kỳ này so với kỳ kia, diễn biến "
                      "thế nào (so sánh 2 tháng gần nhất, 3 quý gần đây mỗi quý)",
    "window_total": "gộp N ngày/tuần/tháng gần nhất thành MỘT khoảng, người hỏi chỉ cần đúng một con số tổng của cả "
                    "khoảng (tổng doanh thu 30 ngày qua)",
    "to_date": "từ đầu tháng/quý/năm đến nay",
}
# khóa trùng với TARGETS trong generate.py (Q01 và M11.4 dùng mẫu cột của từng đối tượng)
ENTITIES = {
    "product": "sản phẩm, mặt hàng, danh mục: thứ được mua/bán (hỏi mua gì, bán chạy, sản phẩm nào)",
    "customer": "khách hàng, người mua (hỏi khách nào, ai mua)",
    "seller": "người bán, cửa hàng, nhà cung cấp",
    "region": "khu vực địa lý: bang, tỉnh, thành phố, vùng",
    "none": "không xếp hạng hay chia nhóm theo đối tượng nào ở trên",
}
MEASURE = {
    "quantity": "số lượng món hàng, sản phẩm bán ra/mua vào (cộng cột số lượng)",
    "money": "giá trị tiền (doanh số, chi tiêu, doanh thu)",
    "count": "số đơn, số giao dịch, số lần, số người",
    "rows": "số dòng, số bản ghi trong một bảng dữ liệu (câu hỏi kỹ thuật về dữ liệu)",
    "other": "số đo khác (tỷ lệ, trung bình, điểm, số ngày…)",
}
MEASURE_VI = {"quantity": "theo số lượng hàng", "money": "theo giá trị tiền", "count": "theo số đơn",
              "rows": "theo số dòng dữ liệu"}
MEASURE_RE = r"\btheo (so luong( hang)?|gia tri tien|so don|so dong du lieu)\b"  # câu đã nói rõ cách đo (bấm nút hỏi lại)
DIRECTION = {
    "upstream": "hỏi nguồn gốc: cột/bảng này được dựng, lấy từ đâu",
    "downstream": "hỏi tác động: đổi, xóa nó thì ảnh hưởng gì, những gì đang dùng nó",
}
CHECK = {
    "nulls": "giá trị trống, null, thiếu",
    "dups": "trùng lặp, có duy nhất không",
    "fresh": "dữ liệu mới tới ngày nào, cập nhật khi nào",
    "other": "kiểm tra khác",
}
DIMENSION_OPTIONS = {
    "month": "theo thời gian: từng tháng, tháng nào, xu hướng",
    "customer_state": "theo bang, khu vực, miền, nơi của khách hàng (nơi mua)",
    "seller_state": "theo bang, khu vực của người bán",
    "category": "theo danh mục, ngành hàng sản phẩm",
    "payment_type": "theo loại, phương thức thanh toán",
}
ENGINEER = {"schema", "lineage", "quality"}
NONE = "__none__"


def _state(text: str, prev: dict[str, Any] | None) -> str | dict:
    if not prev:
        return text
    return {"câu hỏi": text, "lượt trước": {"question": prev.get("question"),
                                           "answer": ((prev.get("answer") or {}).get("text") or "")[:300]}}


def _q(kind: str, instructions: str, criteria: dict[str, str] | None = None) -> dict[str, Any]:
    q: dict[str, Any] = {"type": kind, "instructions": instructions}
    if criteria is not None:
        q["criteria"] = criteria
    return q


def _metric_options(database_id: int) -> dict[str, str]:
    from lvda.metrics import list_metrics
    from lvda.rag.m2_m3 import skill_tier1

    ms = [m for m in list_metrics(database_id) if m.get("status") != "deprecated"][:254]
    return {m["id"]: skill_tier1(m) for m in ms}


def _candidates(database_id: int, text: str, perm: dict[str, Any]) -> tuple[dict[str, str | None], dict[str, str]]:
    """Bảng/cột ứng viên cho câu engineer: tra chỉ mục metadata (M5), JEV chọn trong đó. Mô tả kèm để JEV hiểu
    "bảng đơn hàng" là fct_orders."""
    from lvda.rag import m0, onnx_models, retrieve

    norm, a = m0.normalize(text)
    qvec = onnx_models.embed_one(norm)
    res: list[dict[str, Any]] = []
    for kind in ("table", "column"):
        for mode in ("keyword", "vector"):
            res += retrieve.search_index(database_id, kind, mode, a, qvec, perm, None, k=10)
    fused = retrieve.fuse(res)
    tables: dict[str, str | None] = {t["key"]: (t.get("body") or t["key"])[:160] for t in fused.get("table", [])[:10]}
    # M5 xếp theo chữ nên "bảng khách hàng" có thể chỉ đưa lên crm_stg_*/crm_hist_*: thêm bảng lõi (dim/fct/mart) gần câu
    # hỏi nhất theo vector. Trước đây đưa mọi bảng lõi (tới 250 tên, ~14.000 token, JEV mất ~10 s); giờ tối đa 40 bảng
    core = set(_core_tables(database_id, perm))
    near = retrieve.search_index(database_id, "table", "vector", a, qvec, perm, None, k=80) if qvec is not None else []
    for t in [r["key"] for r in near if r["key"] in core] + sorted(core):
        if len(tables) >= MAX_TABLE_OPTIONS:
            break
        tables.setdefault(t, None)  # chỉ tên (JEV đọc tên khi không có mô tả): ~8 token mỗi bảng thay vì ~40
    cols = {c["key"]: (c.get("body") or c["key"])[:160] for c in fused.get("column", [])[:16]}
    return tables, cols


MAX_TABLE_OPTIONS = 40
AUX = {"stg", "raw", "hist", "agg", "tmp", "bak", "backup", "staging", "snapshot", "log"}


def _core_tables(database_id: int, perm: dict[str, Any]) -> list[str]:
    """Bảng chính (dim/fct/mart): bỏ raw, ngừng dùng và bảng trung gian (stg, hist, agg, …)."""
    from lvda.catalog import catalog_for

    cat = catalog_for(database_id)
    out = []
    for t in sorted(cat.columns):
        schema_, short = t.split(".", 1) if "." in t else ("", t)
        if schema_ == "raw" or t in cat.deprecated or set(short.lower().split("_")) & AUX:
            continue
        out.append(t)
    return out


def plan_questions(database_id: int, text: str, *, need_label: bool, kind: str | None, labels: dict[str, str],
                   perm: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Chọn câu hỏi cho JEV theo loại đã biết (kind) hoặc dự đoán; need_label thì hỏi cả loại."""
    qs: dict[str, dict[str, Any]] = {}
    if need_label:
        qs["label"] = _q("choice", "Câu hỏi này thuộc loại nào?", labels)
    if kind == "data" or need_label:
        qs["shape"] = _q("choice", "Câu hỏi số liệu này muốn kết quả dạng nào?", SHAPES)
        qs["time"] = _q("choice", "Câu hỏi nói về thời gian theo cách nào?", TIME)
        qs["entity"] = _q("choice", "Câu hỏi xếp hạng hoặc chia nhóm theo đối tượng nào?", ENTITIES)
        qs["measure"] = _q("choice", "Câu hỏi muốn đếm hoặc tính cái gì? (\"số hàng đã bán\" thường là số lượng hàng; "
                                     "\"bán bao nhiêu\" có thể là số lượng hoặc tiền)", MEASURE)
        qs["names"] = _q("noul", "Câu hỏi có xin đích danh người (họ tên, email, số điện thoại, địa chỉ) không?",
                         {"true": "có xin tên hoặc thông tin liên hệ của người", "false": "không xin, chỉ hỏi số liệu hay đối tượng"})
        metrics = _metric_options(database_id)
        if metrics:
            qs["metric"] = _q("choice", "Câu hỏi hỏi chỉ số nào trong sổ chỉ số? Không chỉ số nào khớp đúng ý thì chọn không có.",
                              metrics | {NONE: "không chỉ số nào trong danh sách khớp đúng ý câu hỏi"})
            from lvda.catalog import is_catalog_only

            if not is_catalog_only(database_id):
                # chiều chia của chỉ số chuẩn (bộ biên dịch chiều chỉ có trên warehouse mẫu): JEV chọn thay cho từ điển cụm chữ
                qs["dimension"] = _q("choice", "Câu hỏi muốn chia hay xếp hạng con số theo chiều nào? Không chia theo chiều nào "
                                               "thì chọn không có.", DIMENSION_OPTIONS | {NONE: "không chia theo chiều nào"})
    tables: dict[str, str | None] = {}
    cols: dict[str, str] = {}
    if kind == "data" or kind in ENGINEER or need_label:
        tables, cols = _candidates(database_id, text, perm)
    if (kind == "data" or need_label) and tables:
        qs["source"] = _q("choice", "Để trả lời câu hỏi số liệu này, cần lấy dữ liệu chủ yếu từ bảng nào? Ưu tiên bảng chi tiết "
                                    "chính (fct) có đủ cột cần tính; chỉ chọn bảng tổng hợp (agg) khi câu hỏi đúng là số tổng hợp "
                                    "theo kỳ của bảng đó. Câu hỏi chung về tình hình hoạt động, không nêu số đo cụ thể, thì chọn bảng "
                                    "giao dịch chính mà các số đo cốt lõi của hoạt động đó được tính từ. Chỉ chọn không có khi "
                                    "không bảng nào liên quan.",
                          tables | {NONE: "không xác định được bảng"})
    from lvda.rag import concepts

    if kind == "data" or kind in ENGINEER or need_label:
        doms = concepts.domain_options(database_id)
        if len(doms) > 1:
            # mảng nghiệp vụ khai báo trong catalog: câu cấu trúc “thương mại điện tử gồm những gì” trả lời theo mảng
            qs["domain"] = _q("choice", "Câu hỏi nói về mảng nghiệp vụ nào của doanh nghiệp? Không gắn với mảng nào thì chọn "
                                        "không có.", doms | {NONE: "không gắn với mảng nghiệp vụ nào"})
    if (kind == "data" or need_label) and tables:
        from lvda.rag import m0, onnx_models

        norm, a = m0.normalize(text)
        vals = concepts.value_options(database_id, list(tables)[:10], onnx_models.embed_one(norm), a, perm)
        if vals:
            # khái niệm nghiệp vụ ứng với giá trị của một cột phân loại (“thương mại điện tử” → kênh Website, Ứng dụng, Sàn
            # TMĐT): câu số liệu lọc theo các giá trị đó
            qs["concept"] = _q("choice", "Câu hỏi có giới hạn vào một nhóm cụ thể trong danh sách không (một kênh bán, một trạng "
                                         "thái, một loại…)? Khái niệm gồm nhiều mục trong danh sách thì chọn mục gần nghĩa nhất. "
                                         "Câu hỏi không giới hạn nhóm nào thì chọn không có.",
                               vals | {NONE: "không giới hạn vào nhóm nào"})
    if kind in ENGINEER or (need_label and kind is None):
        # chưa biết loại câu (T1 không đoán được) thì hỏi luôn các trường engineer; T1 đoán là câu số liệu thì bỏ (danh sách
        # bảng/cột lặp lại làm phiếu dài gấp đôi) — nếu JEV lại xếp vào engineer thì T1 đọc thêm một lần
        if tables:
            qs["table"] = _q("choice", "Câu hỏi đang nói tới bảng nào, theo tên hoặc theo nội dung (\"bảng khách hàng\" là bảng "
                                       "danh mục khách hàng)? Nhiều bảng cùng chủ đề thì chọn bảng chính (dim, fct) thay vì bảng "
                                       "trung gian. Câu hỏi chung về cả warehouse, không nhắc tới bảng nào, thì chọn không có.",
                             tables | {NONE: "không nói tới bảng nào"})
        if cols:
            qs["column"] = _q("choice", "Câu hỏi đang nói tới cột nào, theo tên hoặc theo nghĩa (\"ngày đặt hàng\" là cột thời "
                                        "điểm đặt đơn)? Không nói tới cột cụ thể thì chọn không có.",
                              cols | {NONE: "không nói tới cột cụ thể nào"})
        if kind == "lineage" or need_label:
            qs["direction"] = _q("choice", "Câu hỏi về lineage theo hướng nào?", DIRECTION)
        if kind == "quality" or need_label:
            qs["check"] = _q("choice", "Câu hỏi muốn kiểm tra chất lượng gì?", CHECK)
    return qs


def read(database_id: int, text: str, prev: dict[str, Any] | None, *, need_label: bool, kind: str | None,
         labels: dict[str, str], perm: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Gọi JEV một lần. Trả phiếu {fields: {tên: {value, p, ranked}}, ms, tokens, cost_usd, asked} hoặc None."""
    if not decision.jev_available() or ablate.jev_off("reading"):
        return None
    from lvda.rag.m0 import normalize

    qs = plan_questions(database_id, text, need_label=need_label, kind=kind, labels=labels, perm=perm or {})
    if not qs:
        return None
    r = decision.jev_ask(_state(normalize(text)[0], prev), qs)
    if r is None:
        return None
    return {"fields": r["answers"], "ms": r["ms"], "tokens": r["tokens"], "cost_usd": r["cost_usd"], "asked": sorted(qs)}


# ------------------------------------------------------------------ đọc đoán trước (song song với bộ nhớ hội thoại)
_spec: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("lvda_understand_spec", default=None)
_spec_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="read-spec")


def _spec_key(text: str) -> str:
    return " ".join((text or "").split()).lower()


def prefetch(database_id: int, text: str, prev: dict[str, Any] | None, perm: dict[str, Any]) -> None:
    """Bắn phiếu hiểu ngay đầu lượt, ở luồng nền, chạy song song với bộ nhớ hội thoại (Day13: bước dài không phụ thuộc nhau thì
    chạy song song). Hỏi đủ mọi trường (need_label, chưa biết loại) để T1 dùng lại được cho bất kỳ loại câu nào; phần chuẩn
    bị tốn nhất (tìm bảng, cột, giá trị ứng viên) vì vậy không còn nằm trên đường găng."""
    if not decision.jev_available() or ablate.jev_off("reading"):
        return
    from lvda.rag.turn import labels_for

    fut = _spec_pool.submit(contextvars.copy_context().run, read, database_id, text, prev, need_label=True, kind=None,
                            labels=labels_for(prev), perm=perm)
    _spec.set({"key": _spec_key(text), "prev": (prev or {}).get("question"), "perm": dict(perm), "fut": fut})


def take(text: str, prev: dict[str, Any] | None, perm: dict[str, Any]) -> Future[dict[str, Any] | None] | None:
    """Lần đọc đoán trước dùng được cho câu này: cùng câu, cùng quyền xem, và phiếu có kèm lượt trước khi graph có lượt trước
    (graph không nối lượt nào thì phiếu đọc kèm lượt gần nhất vẫn dùng được: nhãn cần lượt trước bị T1 lọc theo bộ nhãn)."""
    s = _spec.get()
    if not s or s["key"] != _spec_key(text) or s["perm"] != dict(perm) or ablate.jev_off("reading"):
        return None
    if prev and not s["prev"]:
        # phiếu đọc không kèm lượt trước thì thiếu các nhãn hỏi về lượt trước. Kèm một lượt trước KHÁC lượt graph nối (bộ nhớ
        # chọn lượt 3, phiếu đọc kèm lượt 4) vẫn dùng: cùng bộ nhãn, các trường số liệu đọc từ chính câu hỏi, và loại lượt đã
        # có gợi ý của bộ nhớ hội thoại (turn_hint). Trước đây trường hợp này đọc lại, mất thêm 1,2–2 s (trace 17/12)
        return None
    fut: Future[dict[str, Any] | None] = s["fut"]
    return fut


def val(reading: dict[str, Any] | None, name: str, min_p: float | None = None) -> Any:
    """Giá trị của một trường khi đủ chắc; không thì None (bước sau tự dò như cũ)."""
    f = ((reading or {}).get("fields") or {}).get(name)
    if not f or f["p"] < (config.TAU_HIGH if min_p is None else min_p):
        return None
    return None if f["value"] == NONE else f["value"]


def pick(reading: dict[str, Any] | None, name: str) -> Any:
    """Chọn bảng/cột: danh sách dài và nhiều mục gần nhau (crm_dim_customer, crm_hist_customer…) nên xác suất bị chia;
    nhận lựa chọn đứng đầu rõ ràng (≥ 0,45 và hơn mục thứ hai ≥ 0,2) dù chưa tới ngưỡng chung."""
    v = val(reading, name)
    if v is not None:
        return v
    f = ((reading or {}).get("fields") or {}).get(name)
    if not f or f["value"] == NONE:
        return None
    r = f["ranked"]
    second = r[1][1] if len(r) > 1 else 0.0
    return f["value"] if f["p"] >= 0.45 and f["p"] - second >= 0.2 else None


def top(reading: dict[str, Any] | None, name: str, min_p: float) -> Any:
    """Lựa chọn đứng đầu khi p ≥ min_p, không đòi cách biệt: dùng cho việc rủi ro thấp như nạp thêm một bảng vào schema."""
    f = ((reading or {}).get("fields") or {}).get(name)
    return f["value"] if f and f["value"] != NONE and f["p"] >= min_p else None


def ranked_names(reading: dict[str, Any] | None, name: str, n: int = 3, min_p: float = 0.05) -> list[str]:
    """Các lựa chọn JEV xếp cao (bỏ "không có"), để gợi ý khi phải hỏi lại."""
    f = ((reading or {}).get("fields") or {}).get(name)
    return [k for k, p in (f or {}).get("ranked", []) if k != NONE and p >= min_p][:n]


def is_none(reading: dict[str, Any] | None, name: str) -> bool:
    """JEV chắc chắn là "không có" (ví dụ không chỉ số nào khớp)."""
    f = ((reading or {}).get("fields") or {}).get(name)
    return bool(f and f["value"] == NONE and f["p"] >= config.TAU_HIGH)


def ambiguous_measure(reading: dict[str, Any] | None) -> list[str] | None:
    """Câu số liệu mà hai cách đo gần ngang nhau ("hay mua": số lượng hay tiền; "số hàng": số lượng hàng hay số dòng)
    → 2 lựa chọn để hỏi lại. Hai cách đo cho ra con số khác hẳn nhau nên hỏi lại đáng hơn đoán."""
    if val(reading, "shape", 0.6) is None:
        return None
    f = ((reading or {}).get("fields") or {}).get("measure")
    if not f:
        return None
    top = [(k, p) for k, p in f["ranked"] if k in MEASURE_VI][:2]
    if len(top) == 2 and top[1][1] >= 0.3 and top[0][1] - top[1][1] < 0.25:
        return [k for k, _ in top]
    return None


def summary(reading: dict[str, Any] | None) -> dict[str, Any]:
    """Bản gọn cho trace: tên → [giá trị, p]."""
    return {k: [v["value"], v["p"]] for k, v in ((reading or {}).get("fields") or {}).items()}


# ------------------------------------------------------------------ áp phiếu vào kỳ thời gian (M0)
def reshape_time(tctx: dict[str, Any], reading: dict[str, Any] | None, anchor: date) -> dict[str, Any] | None:
    """“so sánh doanh thu 2 tháng gần nhất”: luật M0 đọc thành cửa sổ trượt 61 ngày. Phiếu nói là từng kỳ riêng → đổi
    thành kỳ lịch: N = 2 → kỳ gần nhất so với kỳ liền trước; N > 2 → khoảng N kỳ lịch, chia theo kỳ. Trả time_ctx mới
    hoặc None khi không đổi."""
    from lvda.rag.m0 import _period, _span

    main = tctx.get("main")
    if not main or main.get("window") != "rolling" or main["grain"] not in ("week", "month"):
        return None
    if not _per_period(reading):
        return None
    shape = ((reading or {}).get("fields") or {}).get("shape", {}).get("value")
    s, e = date.fromisoformat(main["start"]), date.fromisoformat(main["end"])
    g = main["grain"]
    n = max(1, round((e - s).days / (7 if g == "week" else 30.4)))
    if n == 2 or shape == "compare" and n >= 2:
        cur = _span(g, *_period(g, anchor, 0)) | {"rel": {"kind": "each_pair", "grain": g, "offset": 0}}
        prv = _span(g, *_period(g, anchor, -1)) | {"compare_kind": "pop", "rel": {"kind": "each_pair", "grain": g, "offset": -1}}
        return {**tctx, "main": cur, "compare": prv, "reshaped": "each_of_last_n"}
    start, _ = _period(g, anchor, -(n - 1))
    _, end = _period(g, anchor, 0)
    sp = _span("range", start, end) | {"split": g, "rel": {"kind": "last_n", "grain": g, "n": n}}
    sp["label"] = f"{n} {'tháng' if g == 'month' else 'tuần'} gần nhất, từng {'tháng' if g == 'month' else 'tuần'}"
    return {**tctx, "main": sp, "reshaped": "trend"}


def _per_period(reading: dict[str, Any] | None) -> bool:
    """Phiếu nói xét từng kỳ. Chỉ giữ cửa sổ gộp khi phiếu chắc là hỏi một con số tổng (thời gian “gộp” đủ chắc) hoặc
    không có dấu hiệu từng kỳ nào. “doanh thu 2 tháng gần đây như nào” có thể ra thời gian “gộp” 0,71 mà dạng câu là
    “so sánh”: hai trường vênh nhau và chưa chắc thì xét từng kỳ (tháng này so với tháng trước), vì một con số gộp không
    trả lời được câu hỏi diễn biến, còn số từng kỳ vẫn đọc được."""
    fields = (reading or {}).get("fields") or {}
    t, s = fields.get("time"), fields.get("shape")
    if not t:
        return False
    if t["value"] == "each_of_last_n":
        return True
    if t["value"] == "window_total" and t["p"] >= config.TAU_HIGH:
        return False
    return bool(s) and s["value"] in ("compare", "trend")


def focus_text(reading: dict[str, Any] | None) -> str:
    """Dòng gợi ý cho prompt M10: thứ cần nhóm theo, số đo, có trả tên người không."""
    from lvda.rag.generate import TARGET_BY_KEY

    parts = []
    shape = val(reading, "shape", 0.7)
    if shape in SHAPE_HINT:
        parts.append(SHAPE_HINT[shape])
    ent = val(reading, "entity", 0.6)
    if ent in TARGET_BY_KEY:
        parts.append(f"Nhóm/xếp hạng theo: {TARGET_BY_KEY[ent][0]}")
    m = val(reading, "measure", 0.6)
    if m in MEASURE_VI:
        parts.append(f"Cần tính: {MEASURE[m]}")
    src = pick(reading, "source")
    if src:
        parts.append(f"Bảng nguồn chính: {src}")
    if val(reading, "names") is False or val(reading, "names") is None and reading:
        parts.append("Không trả họ tên, email, số điện thoại; dùng mã")
    return "; ".join(parts)


def dumps(reading: dict[str, Any] | None) -> str:
    return json.dumps(summary(reading), ensure_ascii=False)
