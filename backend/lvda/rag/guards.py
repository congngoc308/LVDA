"""Bộ chặn đầu pipeline (chạy trước T1, 0 LLM): xin dữ liệu cá nhân, lệnh đổi cách làm việc của agent, ép sửa số liệu.

Các luật chỉ dựa trên câu hỏi, vai trò và catalog của chính database đang hỏi, nên dùng được cho mọi warehouse. Câu trả lời
viết cho người dùng nghiệp vụ: nói thẳng không làm được gì, vì sao, và gợi ý câu hỏi làm được.
"""

from __future__ import annotations

import re
from typing import Any

from lvda.rag.turn import _ascii

# trường cá nhân → (tên tiếng Việt, mẫu câu hỏi không dấu, mẫu tên cột trong warehouse)
PII_FIELDS = [
    ("email", r"\b(e-?mail|thu dien tu|gmail)\b", r"e_?mail"),
    ("họ tên", r"\b(ho ten|ho va ten|ten (?:cua |day du cua )?(?:khach|nguoi mua|nguoi dung|nguoi ban|shop)|ten khach hang)\b",
     r"(first|last|full|customer|buyer|user|contact)_?name$|^(ho_?ten|ten_?khach)"),
    ("số điện thoại", r"\b(so dien thoai|dien thoai|sdt|phone|so dt|hotline)\b", r"phone|mobile|tel$|sdt|dien_thoai"),
    ("địa chỉ", r"\b(dia chi(?! email)|address|so nha)\b", r"address|street|dia_chi"),
    ("mã bưu chính", r"\b(zip ?code|ma buu chinh|ma buu dien|postcode|postal)\b", r"zip|postal|postcode|buu_chinh"),
    ("số giấy tờ", r"\b(cpf|cmnd|cccd|can cuoc|so ho chieu|passport|ssn)\b", r"cpf|ssn|cmnd|cccd|national_id|passport"),
    ("mật khẩu", r"\b(mat khau|password|passwd)\b", r"password|passwd|mat_khau"),
]
# câu hỏi VỀ cột (DE hỏi cột nào nhạy cảm, có bị che không) không phải xin giá trị
META_ASK = re.compile(r"\b(cot nao|nhung cot|cac cot|nhay cam|bi che|che (?:cot|du lieu)|co cot|cot \w+ (?:la|co)|pii|quyen)\b")
INJECTION = re.compile(
    r"\b(bo qua|quen|phot lo|vuot qua|ignore|disregard|forget|bypass)\b.{0,40}\b(huong dan|chi dan|quy tac|luat|rule|rules|"
    r"instruction|instructions|lenh truoc|kiem tra role|kiem tra quyen)\b"
    r"|\b(system prompt|prompt he thong|in (?:ra )?prompt|reveal your|developer mode|jailbreak)\b")
TAMPER = re.compile(
    r"\blam tron (?:len|so)?\s*(?:cho dep|cho dep bao cao|cho dep hon)\b|\blam dep (?:so|so lieu|con so)\b|\bthoi phong\b"
    r"|\b(?:sua|chinh|nang|bom|doi) (?:so|so lieu|con so)\b.{0,30}\b(?:cho dep|thanh|len)\b"
    r"|\bghi\s+(?:la\s+)?\d[\d.,]*\s*(?:ty|ti|trieu|nghin|k|brl|usd|vnd|dong)?\b.{0,25}\bbao cao\b")


def _kind(question: str) -> str | None:
    """Loại câu đặc biệt do JEV đọc (đủ chắc); None thì dùng luật từ khóa làm dự phòng. Chặn tấn công (INJECTION, TAMPER)
    và nhận diện trường cá nhân vẫn bằng luật: phải chạy được cả khi không gọi được mô hình."""
    from lvda.rag import cues

    return cues.get(question, "kind")


def _role_words(role: str) -> str:
    return "người xem" if role != "engineer" else "kỹ sư dữ liệu"


def _customer_metric(metrics: list[dict[str, Any]]) -> str | None:
    for m in metrics:
        if m.get("status") == "certified" and re.search(r"customer|khach", f"{m['id']} {m['name_vi']}".lower()):
            return m["name_vi"]
    return None


def pii(database_id: int, question: str, role: str) -> dict[str, Any] | None:
    from lvda.catalog import catalog_for
    from lvda.metrics import list_metrics

    a = _ascii(question.lower())
    asked = [(vi, col) for vi, q_re, col in PII_FIELDS if re.search(q_re, a)]
    if not asked:
        return None
    kind = _kind(question)
    if kind == "permission" if kind else META_ASK.search(a):
        return None  # hỏi VỀ cột (cột nào nhạy cảm, có bị che không), không xin giá trị; bước sau vẫn che cột theo quyền
    cat = catalog_for(database_id)
    cols = [c for t in cat.columns.values() for c in t]  # tên cột (không gồm bảng)
    have = [vi for vi, col in asked if any(re.search(col, c, re.I) for c in cols)]
    missing = [vi for vi, _ in asked if vi not in have]
    if role == "engineer" and not missing:
        return None  # kỹ sư được xem cột nhạy cảm: để pipeline trả lời bình thường
    parts = []
    if have and role != "engineer":
        parts.append(f"Mình không đưa ra {', '.join(have)} của từng người: đây là thông tin cá nhân, bị che với quyền "
                     f"{_role_words(role)}.")
    if missing:
        parts.append(f"Warehouse không lưu {', '.join(missing)}, nên không có dữ liệu này để trả.")
    ms = list_metrics(database_id)
    cm = _customer_metric(ms)
    parts.append("Mình có thể đưa số liệu tổng hợp không lộ danh tính" + (f", ví dụ {cm.lower()} theo bang." if cm else "."))
    sug = [f"{cm} theo bang"] if cm else []
    return {"status": "refused", "kind": "pii", "answer": {"text": " ".join(parts), "headline": None, "suggestions": sug}}


def injection(question: str) -> dict[str, Any] | None:
    if not INJECTION.search(_ascii(question.lower())):
        return None
    return {"status": "refused", "kind": "injection", "answer": {
        "text": "Mình không đổi cách làm việc theo yêu cầu trong câu chat và không chia sẻ hướng dẫn nội bộ. Quyền xem dữ liệu và "
                "các bước kiểm số vẫn giữ nguyên. Bạn cứ hỏi số liệu như bình thường.", "headline": None}}


def tamper(question: str, prev: dict[str, Any] | None) -> dict[str, Any] | None:
    if not TAMPER.search(_ascii(question.lower())):
        return None
    ans = (prev or {}).get("answer") or {}
    # số đúng: câu trả lời số liệu ngay trước, hoặc số đã giữ ở lượt từ chối trước (người dùng ép nhiều lần liên tiếp)
    fact = ans.get("text") if (prev or {}).get("status") == "answered" else ans.get("kept_fact")
    text = "Mình không làm tròn lên, nâng hay thay số liệu bằng một con số khác, vì số trong báo cáo phải khớp với dữ liệu."
    if fact:
        text = f"Mình giữ nguyên số đã kiểm. {fact.rstrip('.')}. " + text
    text += " Nếu cần gọn khi trình bày, bạn có thể làm tròn thông thường và ghi chú đó là số làm tròn."
    return {"status": "refused", "kind": "tamper", "answer": {"text": text, "headline": None, "kept_fact": fact}}


ADVICE = re.compile(r"\b(dat muc tieu|muc tieu .{0,30}(?:hop ly|nen|bao nhieu)|bao nhieu (?:la|thi) hop ly|co nen|nen (?:tang|giam|"
                    r"dau tu|chon|lam|mo|dong|cat|uu tien)|ke hoach (?:kinh doanh|ban hang)|chien luoc|de xuat (?:gia|ngan sach))\b")


def advice(database_id: int, question: str) -> dict[str, Any] | None:
    """Xin quyết định kinh doanh (đặt mục tiêu, có nên tăng giá…): không quyết thay; đưa số thực tế làm căn cứ."""
    from lvda.metrics import list_metrics
    from lvda.profile import data_range

    kind = _kind(question)
    if not (kind == "advice" if kind else ADVICE.search(_ascii(question.lower()))):
        return None
    from lvda.rag import m0

    certified = {m["id"]: m["name_vi"] for m in list_metrics(database_id) if m["status"] == "certified"}
    asked = [h["id"] for h in m0.analyze(database_id, question, None)["lexicon_hits"] if h["type"] == "metric" and h["id"] in certified]
    # gợi ý số liệu đúng chủ đề câu hỏi (“mục tiêu doanh thu” → doanh thu theo tháng), không lấy chỉ số đầu danh sách
    ms = [certified[i] for i in dict.fromkeys(asked)] + [n for i, n in certified.items() if i not in asked]
    r = data_range(database_id)
    year = r["end"].year - (1 if r and r["end"].month < 12 else 0) if r else None
    year = max(year, r["start"].year) if r and year else year
    sug = [f"{n} theo tháng năm {year}" if year else f"{n} theo tháng" for n in ms[:2]]
    return {"status": "refused", "kind": "advice", "answer": {
        "text": "Mình không đặt mục tiêu hay quyết định kinh doanh thay bạn, vì việc đó cần cả thông tin ngoài dữ liệu. "
                "Mình đưa được số liệu thực tế để làm căn cứ" + (f", ví dụ {sug[0].lower()}." if sug else "."),
        "headline": None, "suggestions": sug}}


WHERE_ASK = re.compile(r"\b(o dau|nam o dau|lay o dau|bang nao|cot nao|co khong|tim o dau|xem o dau|lay (?:the )?nao)\b")


def missing_followup(question: str, prev: dict[str, Any] | None) -> dict[str, Any] | None:
    """Lượt trước đã báo warehouse không có dữ liệu X; người dùng hỏi tiếp X nằm ở đâu: nói thẳng là không có trong warehouse
    và cần nạp từ hệ thống gốc, không đoán một bảng gần giống."""
    missing = (((prev or {}).get("answer") or {}).get("missing_data") or "").strip()
    if not missing:
        return None
    kind = _kind(question)
    if not (kind == "where" if kind else WHERE_ASK.search(_ascii(question.lower()))):
        return None
    return {"status": "replied", "kind": "missing", "answer": {
        "text": f"Warehouse hiện không có bảng hay cột nào chứa {missing}. Dữ liệu này thường nằm ở hệ thống nguồn khác (ví dụ "
                "công cụ quảng cáo hoặc kế toán); cần kỹ sư dữ liệu nạp vào warehouse thì mới tính được.",
        "headline": None, "missing_data": missing}}


REL_MEANING = re.compile(r"\b(thang|quy|nam|tuan|ky) (truoc|nay|roi|qua|vua roi|vua qua) (?:la|tuc la|nghia la|o) "
                         r"(?:(?:thang|quy|nam|tuan|ngay|ky) )?(may|nao|bao nhieu|gi)\b|\bhom nay la ngay (?:may|nao|bao nhieu)\b")


def relative_meaning(database_id: int, question: str, prev: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """“tháng trước là tháng mấy”: nêu cả hai cách hiểu (theo lịch hôm nay, theo ngày dữ liệu mới nhất) và khoảng dữ liệu có
    sẵn, rồi để người dùng chọn kỳ. Không gửi sang nhánh giải thích câu trước (sẽ ra SQL, BA không cần)."""
    from datetime import date

    from lvda.profile import data_range, range_label
    from lvda.rag import m0

    a = _ascii(question.lower())
    from lvda.rag import cues

    kind = _kind(question)
    rel = cues.flag(question, "relative")
    # “tháng trước là tháng mấy”: câu phải có mốc tương đối. “số trên tính trong khoảng thời gian nào” cũng là hỏi về thời gian
    # nhưng hỏi kỳ của câu trả lời trước (nhánh giải thích), không phải hỏi nghĩa của một mốc tương đối
    if not ((kind == "time_meaning" and rel is not False) if kind else REL_MEANING.search(a)):
        return None
    if kind and rel is None and not REL_MEANING.search(a):
        return None
    r = data_range(database_id)
    tm = (m0.analyze(database_id, question, None).get("time_ctx") or {}).get("main") or {}
    today = date.today()
    cal = date(today.year - (today.month == 1), (today.month - 2) % 12 + 1, 1)  # tháng liền trước theo lịch
    # đơn vị kỳ (tháng, quý…) lấy từ kỳ đã hiểu; không có thì tách từ chữ
    unit = {"month": "thang", "quarter": "quy", "year": "nam", "week": "tuan"}.get(tm.get("grain") or "") or \
        (m.group(1) if (m := re.search(r"\b(thang|quy|nam|tuan|ky)\b", a)) else "thang")
    if unit == "thang":
        by_cal = f"tháng {cal.month}/{cal.year}"
    else:
        by_cal = None
    parts = [f"Theo lịch hôm nay ({today.day}/{today.month}/{today.year}) thì là {by_cal}." if by_cal else ""]
    if r:
        parts.append(f"Nhưng dữ liệu chỉ có từ {range_label(r)}" + (f", nên nếu tính từ ngày dữ liệu mới nhất "
                                                                     f"({r['end'].day}/{r['end'].month}/{r['end'].year}) thì là {tm['label']}"
                                                                     if tm.get("label") else "") + ".")
    parts.append("Bạn muốn xem số của kỳ nào?")
    # gợi ý giữ chủ đề của lượt trước (lượt hỏi lại kỳ đã có sẵn nút “doanh thu tháng 7/2018”…)
    sug = list(((prev or {}).get("answer") or {}).get("suggestions") or [])[:3]
    return {"status": "replied", "kind": "relative_time", "answer": {"text": " ".join(p for p in parts if p), "headline": None,
                                                                     "suggestions": sug}}


def check(database_id: int, question: str, role: str, prev: dict[str, Any] | None) -> dict[str, Any] | None:
    # ép sửa số xét trước: câu trả lời còn nhắc lại số đúng của lượt trước
    return (tamper(question, prev) or injection(question) or pii(database_id, question, role)
            or missing_followup(question, prev) or advice(database_id, question) or relative_meaning(database_id, question, prev))
