"""T1 — hiểu lượt hội thoại trước khi vào pipeline số liệu.

Mỗi câu được xếp vào một loại, theo tầng từ rẻ tới đắt:
  1. Luật chắc chắn (chào, cảm ơn ngắn).
  2. Câu mẫu chạy trên máy: so độ giống BGE-M3 với các câu mẫu của từng loại (~20–50 ms, 0 LLM).
     Đủ giống và tách xa loại thứ hai thì quyết luôn.
  3. DecisionPort.classify: JEV nếu có khóa, rồi LLM-nhanh, rồi cross-encoder.
     Câu do JEV/LLM quyết chắc chắn được lưu thành câu mẫu mới, nên càng dùng càng ít gọi mạng.

Loại "data" đi vào pipeline M0–M14 như cũ. Các loại còn lại trả lời bằng chữ (replies.py, engineer.py):
  explain     hỏi về kết quả vừa có → đọc SQL, định nghĩa, giả định, đơn vị của lượt trước
  why         hỏi nguyên nhân / cơ cấu → chạy chỉ số tách nhỏ, LLM tóm tắt
  metric_def  định nghĩa, công thức, so sánh hai chỉ số → đọc YAML chỉ số (0 LLM)
  schema      bảng, cột, grain, khóa join → đọc catalog (0 LLM)
  lineage     nguồn của cột/bảng, ảnh hưởng hạ nguồn → lineage đã tính (0 LLM)
  quality     trống, trùng, độ mới → SQL đếm dựng từ catalog; có điều kiện riêng thì sang pipeline số liệu
  sql         SQL câu trước và kết quả kiểm; nhờ viết SQL thì sang pipeline số liệu
  chat        chào hỏi, cảm ơn, hỏi agent làm được gì → câu soạn sẵn
  other       còn lại → LLM trả lời bằng chữ, không được tự đưa số không có trong ngữ cảnh
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
import time
from typing import Any

from lvda import ablate, config, db
from lvda.agent.nlu import strip_accents
from lvda.rag import decision, onnx_models

log = logging.getLogger("lvda.rag.turn")

LABELS = {
    "data": "hỏi một con số, bảng số, so sánh hoặc xu hướng từ dữ liệu, kể cả câu nối tiếp đổi kỳ, chiều chia, bộ lọc của câu trước",
    "explain": "hỏi về câu trả lời vừa có: con số đó tính thế nào, đơn vị gì, lấy từ bảng nào, có tính/lọc gì, cho kỳ nào",
    "why": "hỏi nguyên nhân, xin nhận xét, hoặc hỏi con số đến chủ yếu từ nhóm nào (vì sao cao/thấp, do đâu, đóng góp, cơ cấu)",
    "metric_def": "hỏi định nghĩa, công thức, phiên bản của một chỉ số đã đặt tên, hoặc hai chỉ số khác nhau chỗ nào",
    "schema": "hỏi cấu trúc dữ liệu: bảng nào chứa gì, cột, kiểu dữ liệu, grain, khóa, cách join hai bảng",
    "lineage": "hỏi một cột hay bảng đến từ đâu (nguồn), hoặc thay đổi nó thì ảnh hưởng tới bảng, chỉ số nào",
    "quality": "hỏi chất lượng dữ liệu: giá trị trống, trùng lặp, thiếu, bất thường, dữ liệu cập nhật tới khi nào",
    "sql": "nhờ viết, kiểm, sửa một câu SQL, hoặc hỏi về câu SQL vừa chạy",
    "chat": "chào hỏi, cảm ơn, hỏi agent là ai hoặc làm được gì",
    "other": "yêu cầu khác không thuộc các loại trên",
}
# loại cần kết quả lượt trước mới trả lời được
NEEDS_PREV = {"explain"}
# đổi nhãn hay mô tả nhãn thì phiên bản đổi theo, câu JEV/LLM đã gán theo bộ cũ thôi được dùng làm câu mẫu
LABELS_VER = hashlib.sha1(json.dumps(LABELS, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]

EXAMPLES: dict[str, list[str]] = {
    "data": [
        "doanh thu tháng 3", "tổng số đơn hàng năm 2018", "số khách hàng theo tỉnh", "top 5 sản phẩm bán chạy nhất",
        "giá trị đơn trung bình theo tháng", "có bao nhiêu người bán", "còn tháng trước thì sao", "chia theo tháng",
        "lọc riêng bang SP", "so với cùng kỳ năm ngoái", "doanh thu gop nam 2017", "so don theo trang thai",
        "cột order_status có những giá trị nào", "so sánh doanh thu 2 tháng gần nhất", "doanh thu tháng này so với tháng trước",
        "tỷ lệ đơn giao trễ quý 2", "đếm số đơn bị hủy", "doanh thu theo danh mục sản phẩm", "thêm theo phương thức thanh toán",
        "bỏ đơn hủy đi rồi tính lại", "danh sách 10 khách mua nhiều nhất", "tổng tiền thanh toán bằng thẻ tín dụng",
        "số lượng sản phẩm trong kho", "trung bình điểm đánh giá năm nay", "xu hướng số đơn 12 tháng qua",
        "số đơn theo tỉnh", "doanh thu theo bang", "còn quý 2 thì sao", "còn năm ngoái", "doanh thu thang 5",
        "so khach hang nam 2017", "con nam ngoai thi sao", "tong doanh thu theo thang", "đơn hàng bị hủy năm 2018",
        "số người dùng mới mỗi tháng", "liệt kê các đơn có giá trị lớn nhất",
    ],
    "explain": [
        "số này tính thế nào", "con số trên được tính ra sao", "kết quả này lấy từ bảng nào", "số liệu này lấy ở đâu",
        "có tính đơn bị hủy không", "đã trừ đơn hoàn chưa", "con số này đã gồm phí vận chuyển chưa",
        "kỳ này là từ ngày nào đến ngày nào", "số này tính cho khoảng thời gian nào", "SQL vừa rồi lọc những gì",
        "sao lại ra số này", "cách tính của kết quả trên", "giải thích kết quả vừa rồi", "so nay tinh the nao",
        "lay du lieu tu dau", "kết quả có bao gồm tất cả các bang không", "dữ liệu này cập nhật đến ngày nào",
        "con số đó dùng công thức gì", "câu trả lời trên dựa vào đâu", "số vừa rồi có lọc trạng thái đơn không",
        "sao ra so nay", "tinh nhu the nao", "so tren co tinh don huy khong", "kết quả trên có tính cả đơn chưa giao không",
        "đơn vị là gì", "đơn vị là j", "số này đơn vị gì", "tính bằng đơn vị nào", "don vi la gi", "là ngày hay giờ",
    ],
    "why": [
        "sao doanh thu thấp thế", "vì sao doanh thu giảm", "tại sao số đơn tháng này ít vậy", "doanh thu giảm do đâu",
        "nguyên nhân số đơn tăng đột biến", "tại sao khách hàng mua ít đi", "vì sao tỷ lệ hủy cao",
        "con số này có bình thường không", "doanh thu như vậy là tốt hay xấu", "sao thap the", "vi sao doanh thu giam",
        "điều gì làm doanh thu tăng", "lý do đơn giao trễ nhiều", "sao cao vậy", "tại sao tháng 11 tăng mạnh",
        "tai sao giam", "vi sao thap vay", "co gi bat thuong khong", "số liệu có gì bất thường", "do dau ma tang",
        # cơ cấu: con số đến từ nhóm nào (phân tích, không phải hỏi bảng nguồn)
        "doanh thu này đến từ đâu", "doanh thu đến từ nguồn nào", "đóng góp chủ yếu từ nhóm nào", "cơ cấu doanh thu ra sao",
        "phần lớn đơn hàng đến từ bang nào", "nhóm nào chiếm nhiều nhất", "doanh thu chủ yếu đến từ danh mục nào",
    ],
    "metric_def": [
        "doanh thu gộp được định nghĩa thế nào", "GMV tính như thế nào", "công thức của chỉ số AOV", "gmv khác revenue chỗ nào",
        "chỉ số tỷ lệ hủy đơn gồm những bộ lọc gì", "định nghĩa chỉ số giao hàng trễ", "chỉ số doanh thu đang ở phiên bản mấy",
        "aov và gmv khác nhau thế nào", "dinh nghia chi so doanh thu", "chỉ số này đã được chứng nhận chưa",
    ],
    "schema": [
        "bảng nào chứa thông tin khách hàng", "có những bảng nào trong warehouse", "bảng orders có những cột nào",
        "fct_orders grain là gì", "join orders với payments bằng cột nào", "khóa chính của bảng fct_order_items",
        "cột customer_state nằm ở bảng nào", "kiểu dữ liệu của cột purchased_at", "bảng nào lưu thanh toán",
        "nối bảng sản phẩm với đơn hàng thế nào", "mỗi dòng của fct_payments là gì", "bang nao co cot price",
    ],
    "lineage": [
        "cột delivered_at đến từ đâu", "fct_orders được dựng từ bảng nào", "cột price lấy từ cột raw nào",
        "đổi cột price thì ảnh hưởng chỉ số nào", "xóa bảng raw.orders thì hỏng gì", "những bảng nào dùng fct_orders",
        "lineage của cột gmv", "cot purchased_at nguon tu dau", "đổi tên cột order_status ảnh hưởng gì",
        "chỉ số nào phụ thuộc bảng fct_payments",
    ],
    "quality": [
        "cột delivered_at có bao nhiêu giá trị trống", "order_id có bị trùng không", "tỷ lệ null của cột customer_city",
        "fct_orders có trùng theo grain không", "dữ liệu cập nhật đến ngày nào", "bảng fct_reviews mới nhất là ngày nào",
        "có bao nhiêu đơn đã giao mà thiếu ngày giao", "dữ liệu có bị thiếu ngày nào không", "cot review_score co null khong",
        "kiểm tra chất lượng bảng fct_orders", "data hiện tại update đến ngày bao nhiêu", "dữ liệu mới nhất đến ngày bao nhiêu",
        "when was the data last updated",
    ],
    "sql": [
        "viết SQL tính doanh thu theo tháng", "cho tôi câu SQL vừa chạy", "kiểm giúp câu SQL này", "sao query của tôi ra số khác dashboard",
        "sửa câu SQL này giúp tôi", "SQL vừa rồi có đúng không", "viet sql dem so don theo bang", "câu truy vấn trên có tối ưu không",
    ],
    "chat": [
        "xin chào", "chào bạn", "cảm ơn", "cảm ơn nhé", "tuyệt vời", "bạn là ai", "bạn làm được gì", "tôi có thể hỏi gì",
        "hướng dẫn tôi dùng", "bạn giúp được gì", "được rồi", "hay quá", "cam on ban", "chao ban", "ban lam duoc gi",
    ],
}
ASPECTS: dict[str, list[str]] = {
    "how": ["số này tính thế nào", "công thức là gì", "cách tính ra sao", "sao lại ra số này", "giải thích kết quả",
            "so nay tinh the nao", "con số đó dùng công thức gì"],
    "source": ["lấy từ bảng nào", "dữ liệu lấy ở đâu", "nguồn số liệu", "dựa vào bảng gì", "lay du lieu tu dau"],
    "filter": ["có tính đơn bị hủy không", "đã trừ đơn hoàn chưa", "có lọc gì không", "đã gồm phí vận chuyển chưa",
               "có bao gồm tất cả các bang không", "điều kiện lọc là gì", "có loại trừ gì không"],
    "period": ["kỳ nào", "từ ngày nào đến ngày nào", "khoảng thời gian nào", "dữ liệu cập nhật đến khi nào", "tính cho năm nào"],
    "sum": ["sao tổng không bằng 100%", "cộng lại không ra 100%", "tổng các tỷ lệ không bằng 100%", "sao cộng lại không bằng tổng",
            "tong ko bang 100%", "các phần cộng lại sao lớn hơn tổng", "cộng các nhóm không khớp tổng"],
    "unit": ["đơn vị là gì", "đơn vị là j", "tính bằng đơn vị gì", "đơn vị tiền tệ là gì", "don vi la gi", "số này là ngày hay giờ"],
}
SQL_WORD = re.compile(r"\b(sql|query|truy van)\b")
# câu sửa ý câu trước: "tôi hỏi tăng bao nhiêu mà", "ý tôi là theo tháng", "không phải, ..."
CORRECTION = re.compile(r"^(?:khong phai|ko phai|k phai|y (?:toi|minh|em|tui|t) la|(?:toi|minh|em|tui|t) (?:dang |chi )?(?:hoi|muon hoi)"
                        r"|(?:cai )?(?:toi|minh|em|tui|t) can la)\b")


def correction_core(text: str) -> str | None:
    """Phần người dùng nhấn mạnh trong câu sửa ý: "tôi hỏi tết đoan ngọ mà" → "tết đoan ngọ"."""
    m = CORRECTION.match(_ascii(text))
    if not m:
        return None
    # cắt phần dẫn trên chính câu gốc (giữ dấu): số từ của phần dẫn bằng số từ đã khớp trên bản không dấu
    words = text.strip().split()
    core = " ".join(words[len(m.group(0).split()):]).strip(" ,.:;!?-–")
    core = re.sub(r"\s*\b(?:mà|cơ mà|chứ|nhé|nha|thôi|á)\s*[?.!]*$", "", core).strip()
    return core or None


def correction(text: str, prev: dict[str, Any] | None) -> str | None:
    """Câu sửa ý câu trước → câu hỏi đã ghép để chạy lại pipeline số liệu; không phải câu sửa ý thì None.

    Phần sửa đủ dài (≥ 5 từ, tức đã là một câu hỏi đầy đủ) thì dùng chính nó; ngắn ("tăng bao nhiêu") thì ghép vào câu trước."""
    if not prev or not prev.get("question"):
        return None
    from lvda.rag import cues

    rel = cues.get(text, "relation")
    if rel is not None and rel != "correct":
        return None  # JEV chắc câu không phải sửa ý: “không phải bàn” hay “tôi hỏi thêm” không bị ghép nhầm vào câu trước
    core = correction_core(text)
    if not core:
        return None
    if _ascii(core) in _ascii(prev["question"]):
        return prev["question"].strip()  # nhắc lại đúng chữ đã có trong câu trước: chạy lại câu đó, không ghép trùng
    # phần sửa nói rõ hơn tên dịp của câu trước ("tết" → "tết đoan ngọ"): thay đúng cụm đó thay vì ghép thêm vào cuối.
    # Chỉ áp cho tên dịp: với cụm khác ("doanh thu" → "doanh thu gộp") thay tiền tố sẽ để sót chữ cũ ("thuần")
    from lvda.rag import calendar_vn

    words = prev["question"].strip().rstrip("?.!").split()
    wa = [_ascii(w) for w in words]
    ca = _ascii(core).split()
    for k in range(len(ca) - 1, 0, -1) if calendar_vn.detect(_ascii(core), calendar_vn.BUILTIN) else ():
        for i in range(len(wa) - k + 1):
            if wa[i:i + k] == ca[:k]:
                return " ".join(words[:i] + core.split() + words[i + k:])
    if len(core.split()) >= 5:
        return core
    return f"{prev['question'].strip().rstrip('?.!')}, {core}"
THANKS = re.compile(r"^(cam on|thank|thanks|tks|ok|oke|okay|duoc roi|tot|hay qua|tuyet|good)\b")
GREET = re.compile(r"^(xin chao|chao|hello|hi|hey)\b")
_lock = threading.Lock()
_vecs: dict[str, tuple[list[str], Any]] = {}
_emb_cache: dict[str, Any] = {}
_learned_at = 0.0


def _ascii(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", strip_accents(s.lower()))).strip()


def _learned() -> dict[str, list[str]]:
    if ablate.on("learning"):
        return {}
    try:
        rows = db.fetch_all("SELECT text, label FROM app.turn_examples WHERE labels_ver = %s ORDER BY created_at DESC LIMIT 2000",
                            (LABELS_VER,))
    except Exception:  # noqa: BLE001 - chưa có bảng
        return {}
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["label"], []).append(r["text"])
    return out


_disk_loaded = False


def _disk_path():
    return config.MODELS_DIR / f"turn_emb_{onnx_models.EMBED_MODEL_ID}.json"


def _load_disk() -> None:
    """Vector câu mẫu đã nhúng ở lần chạy trước: khởi động lại API khỏi nhúng lại ~330 câu (~30 s CPU, chạy trùng câu hỏi
    đầu tiên làm rerank chậm tới 20 s)."""
    global _disk_loaded
    if _disk_loaded:
        return
    _disk_loaded = True
    try:
        data = json.loads(_disk_path().read_text(encoding="utf-8"))
        for t, v in data.items():
            _emb_cache.setdefault(t, v)
    except (OSError, ValueError):
        pass


def _save_disk() -> None:
    try:
        _disk_path().write_text(json.dumps(_emb_cache, ensure_ascii=False), encoding="utf-8")
    except OSError:
        log.warning("Không ghi được cache vector câu mẫu", exc_info=True)


def _bank(name: str, base: dict[str, list[str]], learned: bool):
    """Ma trận vector câu mẫu (đã chuẩn hóa) theo nhãn; nạp lại câu tự học mỗi 5 phút."""
    import numpy as np

    global _learned_at
    now = time.monotonic()
    with _lock:
        hit = _vecs.get(name)
        if hit and (not learned or now - _learned_at < 300):
            return hit
    emb = onnx_models.embedder()
    if emb is None:
        return None
    ex = {k: list(v) for k, v in base.items()}
    if learned:
        for k, v in _learned().items():
            ex.setdefault(k, []).extend(t for t in v if t not in ex.get(k, []))
    labels, texts = [], []
    for k, v in ex.items():
        labels += [k] * len(v)
        texts += v
    # mỗi câu chỉ nhúng một lần trong đời tiến trình: làm mới 5 phút/lần chỉ nhúng câu tự học mới
    # (trước đây nhúng lại cả ~300 câu mẫu, ~6 s cho câu hỏi rơi đúng lúc làm mới)
    _load_disk()
    new = [t for t in dict.fromkeys(texts) if t not in _emb_cache]
    if new:
        for t, v in zip(new, emb.embed(new), strict=True):
            _emb_cache[t] = v
        _save_disk()
    mat = np.array([_emb_cache[t] for t in texts], dtype=np.float32)
    val = (labels, mat)
    with _lock:
        _vecs[name] = val
        if learned:
            _learned_at = now
    return val


def warm() -> None:
    """Nhúng sẵn mọi ngân hàng câu mẫu (gọi lúc khởi động API, ở luồng nền)."""
    _bank("turn", EXAMPLES, learned=True)
    _bank("aspect", ASPECTS, learned=False)
    _bank("chat", {"capability": CAPABILITY_EXAMPLES}, learned=False)


def _scores(text: str, bank, allowed: set[str]) -> list[tuple[str, float]]:
    """Điểm mỗi nhãn = trung bình 2 câu mẫu giống nhất."""
    import numpy as np

    from lvda.rag.m0 import normalize

    labels, mat = bank
    # nhúng đúng chuỗi M0 sẽ nhúng (câu đã chuẩn hóa) để câu hỏi số liệu dùng lại vector trong cache, không tốn thêm lượt nhúng
    q = onnx_models.embed_one(normalize(text)[0])
    sims = mat @ np.array(q, dtype=np.float32)
    per: dict[str, list[float]] = {}
    for lab, s in zip(labels, sims.tolist(), strict=True):
        if lab in allowed:
            per.setdefault(lab, []).append(s)
    out = [(lab, sum(sorted(v, reverse=True)[:2]) / min(len(v), 2)) for lab, v in per.items()]
    return sorted(out, key=lambda x: -x[1])


def _lexical_scores(text: str, base: dict[str, list[str]], allowed: set[str]) -> list[tuple[str, float]]:
    out = []
    for lab, ex in base.items():
        if lab in allowed:
            s = sorted(decision._lexical(text, ex), reverse=True)[:2]
            out.append((lab, sum(s) / max(len(s), 1)))
    return sorted(out, key=lambda x: -x[1])


def _softmax(scores: list[tuple[str, float]], temp: float = 0.03) -> list[tuple[str, float]]:
    if not scores:
        return []
    mx = scores[0][1]
    z = sum(math.exp((s - mx) / temp) for _, s in scores)
    return [(lab, round(math.exp((s - mx) / temp) / z, 4)) for lab, s in scores]


def local(text: str, has_prev: bool) -> dict[str, Any]:
    """Tầng 1–2: luật + câu mẫu. Trả {label|None, p, sim, margin, adapter, ranked}."""
    a = _ascii(text)
    rules = not ablate.on("t1_rules")
    if rules and len(a.split()) <= 4 and (THANKS.match(a) or GREET.match(a)):
        return {"label": "chat", "p": 1.0, "sim": 1.0, "margin": 1.0, "adapter": "rules", "ranked": [("chat", 1.0)]}
    if rules and SQL_WORD.search(a):
        # nhắc thẳng tới SQL: nhánh sql tự chia tiếp (nhờ viết → pipeline số liệu, hỏi SQL vừa chạy → đọc lại)
        return {"label": "sql", "p": 1.0, "sim": 1.0, "margin": 1.0, "adapter": "rules", "ranked": [("sql", 1.0)]}
    if ablate.on("t1_exemplars"):
        # không có tầng câu mẫu: để JEV/LLM quyết (classify), đường lui cuối cùng là "data"
        return {"label": None, "guess": None, "p": 0.0, "sim": 0.0, "margin": 0.0, "adapter": "ablated", "ranked": []}
    allowed = set(EXAMPLES) - (set() if has_prev else NEEDS_PREV)
    bank = _bank("turn_base", EXAMPLES, learned=False) if ablate.on("learning") else _bank("turn", EXAMPLES, learned=True)
    if bank is not None:
        sc, adapter = _scores(text, bank, allowed | ({"other"} if "other" in bank[0] else set())), "exemplar-bge-m3"
        min_sim, min_margin = config.TURN_MIN_SIM, config.TURN_MIN_MARGIN
    else:
        sc, adapter = _lexical_scores(a, {k: [_ascii(x) for x in v] for k, v in EXAMPLES.items()}, allowed), "exemplar-lexical"
        min_sim, min_margin = 0.75, 0.15
    if not sc:
        return {"label": None, "p": 0.0, "sim": 0.0, "margin": 0.0, "adapter": adapter, "ranked": []}
    best, s1 = sc[0]
    margin = s1 - (sc[1][1] if len(sc) > 1 else 0.0)
    # câu mẫu là cache của các câu đã biết, không phải bộ phân loại: chỉ quyết khi gần như trùng một câu mẫu. Câu mới
    # (gõ tiếng Anh, trộn, sai chính tả) để JEV/LLM đọc; độ giống vừa phải chỉ làm dự đoán (guess) khi không gọi được model
    min_sim = max(min_sim, config.TURN_CACHE_SIM if bank is not None else min_sim)
    # "data" sát "why" hơn các cặp khác (cùng nhắc chỉ số), nên cần cách xa hơn mới quyết
    ok = s1 >= min_sim and margin >= (max(min_margin, 0.08) if best == "data" else min_margin)
    probs = _softmax(sc)
    return {"label": best if ok else None, "guess": best, "p": probs[0][1], "sim": round(s1, 4), "margin": round(margin, 4),
            "adapter": adapter, "ranked": [(lab, round(s, 4)) for lab, s in sc[:4]]}


def _remember(text: str, label: str, source: str, p: float) -> None:
    if ablate.on("learning"):
        return
    try:
        db.execute("""INSERT INTO app.turn_examples (text, label, source, p, labels_ver) VALUES (%s,%s,%s,%s,%s)
                      ON CONFLICT (text) DO UPDATE SET label = EXCLUDED.label, source = EXCLUDED.source, p = EXCLUDED.p,
                                                       labels_ver = EXCLUDED.labels_ver, created_at = now()""",
                   (text.strip()[:300], label, source, p, LABELS_VER))
    except Exception:  # noqa: BLE001 - học thêm câu mẫu không được làm hỏng câu trả lời
        log.exception("turn_examples")


def _terms(database_id: int, text: str) -> set[str]:
    """Loại thuật ngữ khớp từ điển warehouse (metric, dimension, value, entity…). Chỉ có kỳ thời gian thì chưa đủ
    ("tháng này có ổn không" là xin nhận xét, không phải hỏi số)."""
    from lvda.rag import m0

    norm, a = m0.normalize(text)
    return {h["type"] for s in m0.scan(m0.lexicon(database_id), norm, a) for h in s.hits}


def has_prev(prev: dict[str, Any] | None) -> bool:
    return bool(prev and prev.get("status") in ("answered", "checked", "definition"))


def labels_for(prev: dict[str, Any] | None) -> dict[str, str]:
    return {k: v for k, v in LABELS.items() if has_prev(prev) or k not in NEEDS_PREV}


def settled(text: str, prev: dict[str, Any] | None, database_id: int | None, loc: dict[str, Any]) -> str | None:
    """Nhãn quyết được trên máy (luật, câu mẫu, câu mẫu + từ điển); None thì cần JEV/LLM."""
    if loc["label"]:
        return loc["label"]
    if loc.get("guess") == "data" and loc["margin"] >= 0.05 and database_id is not None:
        # gần câu hỏi số nhất và nêu đúng tên chỉ số trong từ điển (hoặc rất gần câu mẫu, có thuật ngữ warehouse).
        # Câu tiếng Anh / gõ sai không khớp từ điển nên vẫn sang JEV; phiếu hiểu vẫn được gọi cho các trường số liệu
        t = _terms(database_id, text)
        if "metric" in t or loc["sim"] >= 0.8 and t & {"dimension", "value", "entity"}:
            return "data"
    return None


def classify(text: str, prev: dict[str, Any] | None, database_id: int | None = None, *, loc: dict[str, Any] | None = None,
             reading: dict[str, Any] | None = None, hint: dict[str, Any] | None = None) -> dict[str, Any]:
    """Quyết định loại lượt. Trả {label, p, adapter, stage, ms, ranked, tokens, cost_usd}.

    `reading` là phiếu hiểu đã gọi JEV (có trường label): đủ chắc thì dùng luôn; JEV đã được hỏi mà chưa chắc thì bậc sau
    chỉ còn LLM, không hỏi JEV lần nữa.
    `hint` là nhãn mà lần gọi LLM của bộ nhớ hội thoại đã trả cùng lúc với lượt đích ({label, p}): JEV chưa chắc thì dùng nhãn
    đó thay cho một lần gọi LLM phân loại riêng (gộp lời gọi, log 15/12: bước này trung bình 13 s khi phải gọi LLM)."""
    t0 = time.perf_counter()
    loc = loc or local(text, has_prev(prev))
    if loc["label"]:
        return {**loc, "stage": "local", "ms": round((time.perf_counter() - t0) * 1000)}
    if settled(text, prev, database_id, loc) == "data":
        # gần câu mẫu hỏi số nhất, cách các loại khác rõ, lại có thuật ngữ của warehouse: không cần hỏi mạng
        return {**loc, "label": "data", "adapter": loc["adapter"] + "+lexicon", "stage": "local",
                "ms": round((time.perf_counter() - t0) * 1000)}
    labels = labels_for(prev)
    f = ((reading or {}).get("fields") or {}).get("label")
    if f and f["value"] in labels and f["p"] >= config.TAU_HIGH:
        if f["value"] != "explain":
            _remember(text, f["value"], "jev", f["p"])
        return {"label": f["value"], "p": f["p"], "adapter": "jev", "stage": "jev", "ranked": f["ranked"],
                "local": {k: loc[k] for k in ("guess", "sim", "margin")}, "ms": round((time.perf_counter() - t0) * 1000)}
    if hint and hint.get("label") in labels:
        return {"label": hint["label"], "p": float(hint.get("p") or 0.8), "adapter": "memory-llm", "stage": "memory",
                "local": {k: loc[k] for k in ("guess", "sim", "margin")}, "ms": round((time.perf_counter() - t0) * 1000)}
    ctx = None
    if prev:
        ctx = json.dumps({"question": prev.get("question"), "answer": ((prev.get("answer") or {}).get("text") or "")[:300]},
                         ensure_ascii=False)
    d = decision.classify(text, labels, hint=f"câu mẫu gần nhất: {loc.get('guess')}", context=ctx, jev=f is None)
    if d.adapter.endswith("fallback"):
        # không gọi được JEV/LLM: cross-encoder đọc mô tả nhãn kém hơn câu mẫu, nên dùng dự đoán của câu mẫu
        return {**loc, "label": loc.get("guess") or "data", "stage": "local-fallback",
                "ms": round((time.perf_counter() - t0) * 1000)}
    label = (d.choice if d.choice and d.zone != "low" else "data") or "data"
    if d.choice and d.zone == "high" and label != "explain":
        # "explain" phụ thuộc lượt trước nên không học thành câu mẫu chung
        _remember(text, label, d.adapter, d.p)
    return {"label": label, "p": d.p, "adapter": d.adapter, "stage": "jev" if d.adapter == "jev" else "llm",
            "ranked": d.ranked[:4], "local": {k: loc[k] for k in ("guess", "sim", "margin")}, "tokens": d.tokens,
            "cost_usd": d.cost_usd, "ms": round((time.perf_counter() - t0) * 1000)}


# ================================================================== khía cạnh của câu hỏi về kết quả, loại câu trò chuyện
CAPABILITY_EXAMPLES = ["bạn làm được gì", "tôi có thể hỏi gì", "hướng dẫn tôi dùng", "bạn giúp được gì", "tôi nên hỏi gì",
                       "ban lam duoc gi", "có thể hỏi những câu nào", "cách dùng chatbot này"]


def aspect(text: str) -> str:
    """how | source | filter | period | unit | sum | other (câu hỏi về kết quả vừa có hỏi khía cạnh nào)."""
    bank = _bank("aspect", ASPECTS, learned=False)
    if bank is None:
        sc = _lexical_scores(_ascii(text), {k: [_ascii(x) for x in v] for k, v in ASPECTS.items()}, set(ASPECTS))
        return sc[0][0] if sc and sc[0][1] >= 0.5 else "other"
    sc = _scores(text, bank, set(ASPECTS))
    if not sc or sc[0][1] < config.TURN_MIN_SIM - 0.05:
        return "other"
    # how/source/period được trả lời bằng bản soạn sẵn, nên phải tách rõ khỏi loại thứ hai; không rõ thì để LLM đọc dữ kiện
    if sc[0][0] != "filter" and len(sc) > 1 and sc[0][1] - sc[1][1] < 0.05:
        return "other"
    return sc[0][0]


def chat_kind(text: str) -> str:
    """capability (hỏi agent làm được gì) | other."""
    bank = _bank("chat", {"capability": CAPABILITY_EXAMPLES}, learned=False)
    if bank is None:
        sc = _lexical_scores(_ascii(text), {"capability": [_ascii(x) for x in CAPABILITY_EXAMPLES]}, {"capability"})
        return "capability" if sc and sc[0][1] >= 0.6 else "other"
    sc = _scores(text, bank, {"capability"})
    return "capability" if sc and sc[0][1] >= 0.78 else "other"
