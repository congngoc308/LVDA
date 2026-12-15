"""Bộ nhớ hội thoại: câu mới đang nói về lượt nào trong quá khứ, và thu gọn ngữ cảnh khi cuộc hội thoại dài.

Mỗi lượt đã trả lời được lưu thành một THẺ có cấu trúc (chỉ số, kỳ, chiều, bộ lọc, con số chính, các thực thể xuất hiện trong
kết quả). Câu mới được gắn với một lượt đích qua ba bước:

1. Lọc ứng viên bằng code (không LLM): thực thể trong câu trùng thực thể của lượt nào (“boleto”, “SP”, “11/2017”), câu nhắc loại
   gì (“tháng đó” cần lượt có thời gian, “số đó” cần lượt có con số), câu nói thẳng số lượt (“câu đầu”, “lượt 3”), độ giống nghĩa
   (embedding) và độ gần.
2. Một lần gọi LLM nhỏ chọn lượt đích trong các ứng viên và quan hệ với lượt đó (hỏi tiếp, hỏi về kết quả, hỏi vì sao, phản
   bác số, sửa cách hiểu, so sánh, hay câu mới). Code kiểm lại: lượt đích phải nằm trong ứng viên.
3. Chắc thì làm, câu trả lời ghi rõ “trả lời cho lượt N”; không chắc thì hỏi lại bằng nút chọn lượt.

Đây là CHỖ DUY NHẤT viết lại câu nối tiếp khi có LLM: câu tự đủ nghĩa (standalone) đi xuống M0 và M0 dùng nguyên câu đó, không
ghép slot hay gọi LLM viết lại lần nữa. Luật ghép slot của M0 chỉ còn là dự phòng khi bước này không gọi LLM (lối tắt, mất LLM).

Trạng thái hội thoại (lvda.conversations.get_state): các ràng buộc người dùng muốn áp cho các câu sau (“từ giờ chỉ xét bang SP”).
Bước này đọc ràng buộc đang áp, thêm hoặc bỏ theo câu mới, và viết chúng vào câu tự đủ nghĩa, kể cả khi câu mới là câu mới hẳn.

Câu tự đủ nghĩa (có chỉ số và kỳ, không có từ nối) là câu mới, không gọi LLM, trừ khi đang có ràng buộc hoặc câu nói tới phạm
vi các câu sau. Cuộc hội thoại chưa có lượt nào cũng vậy.

Thu gọn: thẻ có cấu trúc ngắn và chính xác nên luôn giữ, bảng kết quả không vào prompt. Khi phần lời của các lượt cũ vượt ngân
sách, một luồng nền tóm các lượt cũ thành một đoạn (mục tiêu người dùng, kết luận chính); prompt dùng 6 lượt gần nhất đầy đủ,
các lượt cũ hơn một dòng mỗi lượt cộng đoạn tóm tắt. Ràng buộc không nằm trong tóm tắt mà trong trạng thái hội thoại.
"""

from __future__ import annotations

import json
import math
import re
import threading
from typing import Any, Literal

from pydantic import BaseModel, Field

from lvda import conversations, db
from lvda.rag.turn import _ascii

RECENT = 6  # số lượt gần nhất đưa đầy đủ vào prompt
BUDGET_CHARS = 5000  # phần lời của các lượt cũ vượt mức này thì tóm tắt
MAX_CANDIDATES = 4
ASK_BACK_BELOW = 0.5  # LLM tự chấm độ chắc dưới mức này và có từ hai ứng viên: hỏi lại

FOLLOW = re.compile(r"^(con|vay|the|the con|vay con|nhung|ma|sao|tai sao|vi sao|neu|con neu|so voi|thay vi|chi(?! phi)|bo|them|doi|"
                    r"sai|khong dung|dung khong|khop|theo|tinh theo|xep theo|o|cua)\b|\b(do|nay|tren|vua roi|ay|kia|truoc do|"
                    r"thi sao|the nao|ra sao|tai sao|vi sao|sao lai|khong dung|sai roi|nham|lech|khop|giua hai|hai cach|hai bang|"
                    r"hai lan|ca hai|hai chi so|so voi (?:cau|luot|truoc))\b")
TURN_REF = re.compile(r"\b(?:cau|luot|cau hoi)\s+(?:(dau tien|dau)|(cuoi|vua roi|truoc|tren)|(?:thu|so)?\s*(\d{1,2}))\b")
CUES = {
    "time": re.compile(r"\b(thang|quy|nam|ky|tuan|ngay) (do|nay|tren|ay|vua roi|kia)\b"),
    "group": re.compile(r"\b(bang|danh muc|nhom|loai|nguoi ban|khach|tinh|kenh|san pham) (do|nay|tren|ay|vua roi|kia)\b"),
    "number": re.compile(r"\b(so|con so|ket qua|so lieu|cai) (do|nay|tren|ay|vua roi|kia)\b|\b(sai|khop|lech|chenh|dung khong|"
                         r"nham)\b"),
}
# câu nói tới phạm vi của các câu sau (“từ giờ”, “các câu sau”, “mặc định”, “bỏ lọc”): có thể thêm hay bỏ ràng buộc, phải qua LLM
STICKY = re.compile(r"\b(tu gio|tu nay|tu day|tu bay gio|cac cau sau|ve sau|tiep theo deu|luon luon|mac dinh|tat ca cac cau|"
                    r"bo loc|bo dieu kien|bo rang buoc|khong loc nua|xet tat ca|tinh tat ca)\b")
RELATIONS = ("new","refine", "about_result", "why", "challenge", "correct", "compare", "meta", "chat")
RELATION_VI = {"refine": "hỏi tiếp", "about_result": "hỏi về kết quả", "why": "hỏi vì sao", "challenge": "đối chiếu con số",
               "correct": "sửa cách hiểu", "compare": "so sánh", "meta": "hỏi lại câu trả lời trước", "chat": "trao đổi"}

_vec_cache: dict[str, list[float]] = {}


# ------------------------------------------------------------------ thẻ lượt
def _row_entities(result: dict[str, Any] | None) -> list[str]:
    out: list[str] = []
    for r in ((result or {}).get("rows") or [])[:40]:
        for v in r[:2]:
            if isinstance(v, str) and 1 < len(v) <= 40:
                out.append(v[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", v) else v)
    return out


def card_of(row: dict[str, Any]) -> dict[str, Any]:
    """Thẻ của một lượt: những gì câu sau có thể nhắc tới."""
    from lvda.agent.answer import _label

    it = row.get("interpretation") or {}
    a = row.get("answer") or {}
    t = it.get("time") or {}
    filters = [f"{str(f.get('column', '')).rsplit('.', 1)[-1]}={f.get('value')}" for f in it.get("filters") or [] if isinstance(f, dict)]
    ents = [*(str(f.get("value")) for f in it.get("filters") or [] if isinstance(f, dict)), *_row_entities(row.get("result"))]
    if t.get("label"):
        ents.append(t["label"])
    head = a.get("headline") or re.split(r"(?<=[.!?])\s", (a.get("text") or "").strip())[0]
    res = row.get("result") or {}
    return {
        "no": row.get("turn_no"), "id": row["id"], "question": row["question"], "status": row.get("status"),
        "understood": it.get("understood_as") or (it.get("rewritten_question") if it.get("rewritten_question") != row["question"] else None),
        "sql": _sql_brief(row.get("final_sql")), "answer_text": (a.get("text") or "")[:240],
        "missing": a.get("missing_data"), "head": _head(res),
        "kind": (it.get("turn") or {}).get("label") or it.get("kind") or row.get("intent"),
        "metric_id": row.get("metric_id") or it.get("metric_id"), "metric": it.get("metric_name"),
        "time": t.get("label"), "dimension": it.get("dimension_label") or it.get("dimension"), "filters": filters,
        "headline": (head or "")[:160], "rows": len(res.get("rows") or []),
        "has_number": bool(a.get("headline") or res.get("rows")), "verdict": row.get("final_verdict"),
        "entities": list(dict.fromkeys(_label(e) if re.match(r"^\d{4}-\d{2}-\d{2}$", str(e)) else str(e) for e in ents))[:40],
    }


def _sql_brief(sql: str | None) -> str | None:
    """SQL rút gọn cho prompt: bảng, điều kiện, nhóm (bỏ khoảng trắng thừa), tối đa 400 ký tự."""
    if not sql:
        return None
    return re.sub(r"\s+", " ", sql).strip()[:400]


def _head(res: dict[str, Any]) -> dict[str, Any] | None:
    rows = res.get("rows") or []
    if not rows:
        return None
    return {"cột": res.get("columns"), "dòng đầu": rows[:3], "số dòng": len(rows)}


def cards(database_id: int, cid: str) -> list[dict[str, Any]]:
    rows = db.fetch_all("""SELECT id, turn_no, question, status, intent, metric_id, interpretation, answer, result, final_verdict,
                                  final_sql FROM app.qa_runs WHERE conversation_id = %s AND database_id = %s ORDER BY created_at""", (cid, database_id))
    out = []
    for i, r in enumerate(rows):
        r["turn_no"] = r.get("turn_no") or i + 1
        out.append(card_of(r))
    return out


def _line(c: dict[str, Any]) -> str:
    """Một dòng cho lượt cũ: “#3 Tỉ lệ giao trễ theo bang (năm 2018) → 10,7%”."""
    scope = ", ".join(x for x in [c.get("metric"), c.get("time"), f"theo {c['dimension']}" if c.get("dimension") else None,
                                  *c.get("filters", [])] if x)
    return f"#{c['no']} {c['question']}" + (f" [{scope}]" if scope else "") + (f" → {c['headline']}" if c.get("headline") else "")


# ------------------------------------------------------------------ bước 1: ứng viên
def _cos(a: list[float] | None, b: list[float] | None) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _vec(key: str, text: str) -> list[float] | None:
    from lvda.rag import onnx_models

    if key not in _vec_cache:
        v = onnx_models.embed_one(text)
        if v is None:
            return None
        _vec_cache[key] = list(v)
        if len(_vec_cache) > 2000:
            _vec_cache.pop(next(iter(_vec_cache)))
    return _vec_cache[key]


def explicit_turn(qa: str, n: int) -> int | None:
    m = TURN_REF.search(qa)
    if not m:
        return None
    if m.group(1):
        return 1
    if m.group(2):
        return n
    k = int(m.group(3))
    return k if 1 <= k <= n else None


def candidates(database_id: int, question: str, cs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Chấm điểm mọi lượt cũ, trả tối đa MAX_CANDIDATES lượt kèm lý do."""
    from lvda.rag import m0

    qa = _ascii(question.lower())
    hits = m0.analyze(database_id, question, None)["lexicon_hits"]
    q_metrics = {h["id"] for h in hits if h["type"] == "metric"}
    qv = _vec(f"q:{qa}", question)
    n = len(cs)
    ref = explicit_turn(qa, n)
    scored = []
    for i, c in enumerate(cs):
        why, s = [], 0.0
        if ref and c["no"] == ref:
            s += 10
            why.append("câu nêu thẳng số lượt")
        ents = [e for e in c["entities"] if len(e) >= 2 and re.search(rf"(?<![a-z0-9]){re.escape(_ascii(e.lower()))}(?![a-z0-9])", qa)]
        if ents:
            s += 3 * min(len(ents), 2)
            why.append("trùng " + ", ".join(ents[:3]))
        if c.get("metric_id") and c["metric_id"] in q_metrics:
            s += 2
            why.append("cùng chỉ số")
        if CUES["time"].search(qa) and (c.get("time") or c.get("dimension") in ("month", "Tháng")):
            s += 1.5
            why.append("nhắc thời gian")
        if CUES["group"].search(qa) and (c.get("dimension") or c["rows"] > 1):
            s += 1.5
            why.append("nhắc nhóm trong bảng")
        if CUES["number"].search(qa) and c.get("has_number"):
            s += 1
            why.append("nhắc con số")
        sim = _cos(qv, _vec(f"c:{c['id']}", f"{c['question']} {c.get('headline') or ''}"))
        s += 3 * max(sim - 0.3, 0)
        s += 2.0 * (0.6 ** (n - 1 - i))  # lượt càng gần càng dễ được nhắc tới
        scored.append({**c, "score": round(s, 2), "why": why, "sim": round(sim, 3)})
    scored.sort(key=lambda c: -c["score"])
    return scored[:MAX_CANDIDATES]


MEASURE_WORDS = re.compile(r"\b(doanh thu|doanh so|chi phi|loi nhuan|so don|so luong|so khach|so cua hang|gia tri|ty le|ti le|"
                           r"tong tien|so tien|luot khach|so nhan vien|diem|thoi gian giao)\b")
SPLIT_WORDS = re.compile(r"\b(cua tung|tung|chia theo|theo tung|moi|phan bo|co cau)\b")


def _jev_relation(question: str) -> str | None:
    """Quan hệ với lượt trước do JEV đọc (đủ chắc), None khi không có JEV hoặc chưa chắc: khi đó dùng luật từ nối."""
    from lvda.rag import cues

    r = cues.get(question, "relation")
    return r if r in RELATIONS else None


def cued(question: str) -> bool:
    """Câu dựa vào lượt trước (nối tiếp, chỉ trỏ). JEV trước; luật từ nối chỉ là dự phòng."""
    r = _jev_relation(question)
    if r is not None:
        return r not in ("new", "chat")
    qa = _ascii(question.lower())
    return bool(FOLLOW.search(qa) or any(c.search(qa) for c in CUES.values()))


def self_contained(database_id: int, question: str) -> bool:
    """Câu tự đủ nghĩa: có chỉ số và kỳ, không có từ nối hay từ chỉ trỏ (“đó”, “này”, “thì sao”)."""
    from lvda.rag import m0

    qa = _ascii(question.lower())
    if TURN_REF.search(qa):
        return False
    r = _jev_relation(question)
    if r is not None:
        # JEV đọc cả câu lẫn lượt trước: “câu mới” chắc chắn thì khỏi gọi LLM chọn lượt, câu nối tiếp thì sang bước chọn lượt
        return r == "new"
    if FOLLOW.search(qa) or any(c.search(qa) for c in CUES.values()):
        return False
    a = m0.analyze(database_id, question, None)
    measure = any(h["type"] == "metric" for h in a["lexicon_hits"]) or bool(MEASURE_WORDS.search(qa))
    if measure and bool((a.get("time_ctx") or {}).get("main")):
        return True
    # “chi phí của từng miền chia theo loại chi phí”: có số đo và có cách chia, không từ nối → câu mới, không kế thừa kỳ hay
    # bộ lọc của lượt trước (database chưa có chỉ số chuẩn thì không có lexicon hit nào, nên xét cả từ chỉ số đo thông dụng)
    return measure and bool(SPLIT_WORDS.search(qa)) and len(qa.split()) >= 5


# ------------------------------------------------------------------ bước 2: LLM chọn lượt đích
class _Ref(BaseModel):
    target: int | None = Field(None, description="lượt chính được nhắc tới; null nếu là câu mới")
    others: list[int] = Field(default_factory=list, description="các lượt khác cũng được nhắc tới (so sánh, chất vấn)")
    relation: Literal["new", "refine", "about_result", "why", "challenge", "correct", "compare", "meta", "chat"]
    confidence: float = Field(ge=0, le=1)
    standalone: str = Field("", description="câu hỏi viết lại đầy đủ ý, chạy được một mình; rỗng nếu không cần chạy số mới")
    constraints_add: list[str] = Field(default_factory=list, description="ràng buộc người dùng muốn áp cho các câu SAU")
    constraints_drop: list[str] = Field(default_factory=list, description="ràng buộc đang áp mà người dùng bỏ (chép đúng chữ)")
    reason: str = ""


PROMPT = """Bạn xác định câu mới của người dùng trong một cuộc hội thoại phân tích số liệu đang nói về LƯỢT NÀO trước đó.
Quan hệ:
- new: câu hỏi mới, tự đủ nghĩa, không dựa vào lượt nào.
- refine: hỏi tiếp trên lượt đích, đổi hay thêm một phần (đổi chỉ số, kỳ, chiều chia, bộ lọc: “theo số đơn thì sao”, “còn SP?”).
- about_result: hỏi về chính kết quả của lượt đích (lọc, tra một nhóm, tăng mạnh nhất, “số này tính thế nào”).
- why: hỏi vì sao kết quả của lượt đích như vậy.
- challenge: đưa một con số khác để đối chiếu, hoặc nghi số của lượt đích sai.
- correct: sửa cách hiểu của lượt đích (“ý tôi là đơn đã giao”, “không phải năm 2017”).
- compare: so lượt đích với một lượt khác.
- meta: chất vấn chính các câu trả lời trước của bot (“sao lúc trước bạn bảo không có dữ liệu mà giờ lại có”, “hai câu trả lời
  mâu thuẫn”). target là lượt bot trả lời sai/nghi sai, others là lượt còn lại được nhắc tới.
- chat: trò chuyện, cảm ơn, hỏi về bot.
Câu có đủ số đo và cách chia riêng (“chi phí của từng miền chia theo loại chi phí”), không có từ nối hay từ chỉ trỏ, là new:
không gán kỳ, bộ lọc của lượt trước vào câu đó.
Chọn target trong danh sách ứng viên (số lượt). Ưu tiên lượt có thực thể được nhắc (bang, tháng, danh mục…) hơn lượt gần nhất.
confidence là độ chắc đã hiệu chỉnh: chỉ ≥ 0,8 khi rõ ràng; hai lượt đều hợp lý thì ≤ 0,5.
standalone: viết lại câu mới thành MỘT câu hỏi số liệu tiếng Việt đầy đủ ý, hiểu được khi đứng một mình: giữ đối tượng, chỉ số,
kỳ, bộ lọc của lượt đích (lấy từ câu đã hiểu, SQL và kết quả của lượt đó), chỉ đổi phần câu mới đổi. Ví dụ lượt đích “tỷ lệ X
tháng 1/2026”, câu mới “thế các kỳ còn lại thì sao” → “tỷ lệ X theo từng tháng”; câu mới “so với tháng trước và tháng trước nữa”
→ “tỷ lệ X tháng 1/2026, 12/2025 và 11/2025”; câu mới “trong đó gồm những mục nào” → “<số của lượt đích> chia theo từng mục”.
Lượt đích bị từ chối hoặc trả lời sai thì vẫn viết lại theo đúng ý người dùng (không chép lỗi của lượt đó). Để trống khi câu
mới hỏi về cách tính, nguồn, định nghĩa của câu trả lời trước (không cần chạy số mới), khi relation là chat hoặc meta, và khi
relation là new mà không có ràng buộc nào đang áp.
Ràng buộc đang áp (nếu có) là phạm vi người dùng đã chốt cho các câu sau. Viết mọi ràng buộc còn áp vào standalone, kể cả khi
relation là new (“doanh thu năm 2018” khi đang áp “chỉ xét bang SP” → “doanh thu năm 2018 ở bang SP”), trừ khi câu mới tự nói
phạm vi khác cho riêng câu đó.
constraints_add: chỉ khi người dùng nói rõ muốn áp cho các câu SAU (“từ giờ chỉ xét SP”, “các câu sau tính đơn đã giao”), viết
ngắn như “chỉ xét bang SP”. Bộ lọc chỉ cho riêng câu này (“doanh thu SP năm 2018”) KHÔNG phải ràng buộc.
constraints_drop: ràng buộc đang áp mà người dùng bỏ (“bỏ lọc SP”, “xét tất cả các bang”), chép đúng chữ trong danh sách."""


def _context_text(cs: list[dict[str, Any]], summary: dict[str, Any] | None, constraints: list[dict[str, Any]]) -> str:
    recent, old = cs[-RECENT:], cs[:-RECENT]
    parts = []
    if summary and summary.get("text"):
        parts.append(f"Tóm tắt các lượt đầu (tới lượt {summary.get('upto')}): {summary['text']}")
    parts.append("Ràng buộc đang áp: " + ("; ".join(c["text"] for c in constraints) if constraints else "không có"))
    if old:
        parts.append("Các lượt cũ:\n" + "\n".join(_line(c) for c in old))
    parts.append("Các lượt gần nhất:\n" + "\n".join(_line(c) for c in recent))
    return "\n".join(parts)


def _ask_llm(question: str, cs: list[dict[str, Any]], cands: list[dict[str, Any]], summary: dict[str, Any] | None,
             constraints: list[dict[str, Any]]):
    from lvda.rag.gateway import get_gateway, wrap_data

    slim = [{k: v for k, v in {
        "lượt": c["no"], "câu hỏi": c["question"], "đã hiểu là": c.get("understood"), "trạng thái": c.get("status"),
        "chỉ số": c.get("metric"), "kỳ": c.get("time"), "chiều": c.get("dimension"), "bộ lọc": c.get("filters") or None,
        "trả lời": c.get("answer_text") or c.get("headline"), "thiếu dữ liệu": c.get("missing"), "SQL": c.get("sql"),
        "kết quả": c.get("head"), "gợi ý": c["why"]}.items() if v not in (None, "", [])} for c in cands]
    user = (f"{PROMPT}\n\nNgữ cảnh hội thoại:\n{wrap_data(_context_text(cs, summary, constraints))}\n\nỨng viên:\n"
            f"{wrap_data(slim)}\n\nCâu mới: {wrap_data(question)}")
    return get_gateway().chat_json("fast", "resolve_reference", user, _Ref, max_tokens=440)


# ------------------------------------------------------------------ điểm vào
def resolve(database_id: int, cid: str | None, question: str) -> dict[str, Any]:
    """{relation, run_id, turn, confidence, source, choices?}. relation “new” thì không nối ngữ cảnh."""
    new = {"relation": "new", "run_id": None, "turn": None, "confidence": 1.0, "source": "rule"}
    if not cid:
        return new
    cs = [c for c in cards(database_id, cid) if c["status"] not in ("error",)]
    if not cs:
        return _first_turn(cid, question) or new
    active = conversations.get_state(cid)["constraints"]
    qa = _ascii(question.lower())
    ref = explicit_turn(qa, len(cs))
    # đang có ràng buộc, hoặc câu nói tới phạm vi các câu sau: phải qua LLM để viết ràng buộc vào câu, hay thêm/bỏ ràng buộc
    scoped = bool(active) or bool(STICKY.search(qa))
    if ref is None and not scoped and self_contained(database_id, question):
        return {**new, "source": "self_contained"}
    cands = candidates(database_id, question, cs)
    top = cands[0]
    follows = cued(question)
    if ref is None and not scoped and len(cs) == 1 and follows and top.get("metric_id"):
        # mới có một lượt và câu rõ là câu nối tiếp (“theo số đơn thì sao”): chỉ có một lượt để nối, khỏi gọi LLM
        return {"relation": _guess_relation(question), "run_id": top["id"], "turn": top["no"], "confidence": 0.9,
                "source": "single", "question": top["question"]}
    if ref is not None:
        c = next(c for c in cs if c["no"] == ref)
        cands = [c, *[x for x in cands if x["no"] != ref]][:MAX_CANDIDATES]
        top = c  # không gọi được LLM thì vẫn nối đúng lượt người dùng nêu
        if c.get("metric_id") and not scoped:
            return {"relation": "refine", "run_id": c["id"], "turn": c["no"], "confidence": 1.0, "source": "explicit",
                    "question": c["question"]}
    try:
        from lvda.rag.gateway import GatewayUnavailable

        r = _ask_llm(question, cs, cands, conversations.get_summary(cid), active)
    except GatewayUnavailable as e:
        import logging

        logging.getLogger("lvda").warning("resolve_reference: không có LLM (%s), dùng điểm", e)
        r = None
    except Exception:  # noqa: BLE001 - lỗi định dạng của mô hình: dùng ứng viên điểm cao nhất như khi không có LLM
        import logging

        logging.getLogger("lvda").exception("resolve_reference lỗi, dùng điểm")
        r = None
    if r is None:
        # không có LLM: câu nối tiếp (JEV, dự phòng là từ nối) thì nối với ứng viên điểm cao nhất, không thì coi là câu mới
        if follows:
            return {"relation": _guess_relation(question), "run_id": top["id"], "turn": top["no"], "confidence": 0.6,
                    "source": "score", "question": top["question"]}
        return {**new, "source": "score"}
    d = r.data
    if d.constraints_add or d.constraints_drop:
        known = {c["text"] for c in active}
        drop = [x for x in d.constraints_drop if x in known]  # chỉ bỏ ràng buộc có thật, chép đúng chữ
        active = conversations.update_constraints(cid, d.constraints_add[:3], drop, (cs[-1]["no"] or len(cs)) + 1)
    cons = [c["text"] for c in active]
    standalone = d.standalone.strip()[:300] if d.standalone and d.relation not in ("meta", "chat") else ""
    by_no = {c["no"]: c for c in cands} | ({c["no"]: c for c in cs if c["no"] == ref} if ref else {})
    if ref is not None and d.target != ref:
        d.target = ref  # câu nêu thẳng số lượt: lượt đó là lượt chính, LLM chỉ viết lại câu
    if d.relation in ("new", "chat") or d.target is None:
        if d.relation == "new" and follows:
            # LLM nói câu mới nhưng câu không tự đủ nghĩa và có từ nối (“giữa hai cách xếp”, “bang đó”): trả lời như câu mới sẽ
            # thiếu chủ thể. Nối với ứng viên điểm cao nhất, ghi độ chắc thấp để giao diện có nút “Hỏi như câu mới”
            return {"relation": _guess_relation(question), "run_id": top["id"], "turn": top["no"], "confidence": 0.5,
                    "source": "llm+cue", "question": top["question"], "constraints": cons}
        # câu mới hẳn mà đang có ràng buộc: chạy câu đã viết ràng buộc vào (standalone), như một câu tự đủ nghĩa
        return {**new, "relation": d.relation if d.relation == "chat" else "new", "confidence": d.confidence, "source": "llm",
                "standalone": standalone if d.relation == "new" and cons else "", "constraints": cons}
    tgt = by_no.get(d.target)
    if tgt is None:  # LLM chọn lượt ngoài danh sách ứng viên: không tin, dùng ứng viên điểm cao nhất
        tgt, conf = top, min(d.confidence, 0.5)
    else:
        conf = d.confidence
    out = {"relation": d.relation, "run_id": tgt["id"], "turn": tgt["no"], "confidence": round(conf, 2), "source": "llm",
           "question": tgt["question"], "reason": d.reason[:200], "target_metric": tgt.get("metric_id"),
           "standalone": standalone, "constraints": cons,
           "others": [{"turn": c["no"], "run_id": c["id"], "question": c["question"]}
                      for c in (next((x for x in cs if x["no"] == n), None) for n in d.others) if c and c["no"] != tgt["no"]][:3]}
    close = [c for c in cands if c["no"] != tgt["no"] and c["score"] >= tgt["score"] - 1.5]
    if conf < ASK_BACK_BELOW and close and d.relation != "meta":
        out["choices"] = [{"turn": c["no"], "run_id": c["id"], "question": c["question"]} for c in [tgt, *close][:3]]
    return out


def _first_turn(cid: str, question: str) -> dict[str, Any] | None:
    """Lượt đầu nói phạm vi cho các câu sau (“từ giờ chỉ xét bang SP. Doanh thu 2018?”): ghi ràng buộc và chạy câu đã viết
    ràng buộc vào. Câu đầu thường (không nói phạm vi) thì không gọi LLM."""
    if not STICKY.search(_ascii(question.lower())):
        return None
    try:
        r = _ask_llm(question, [], [], None, [])
    except Exception:  # noqa: BLE001 - không gọi được LLM: chạy như câu mới, không ghi ràng buộc
        import logging

        logging.getLogger("lvda").warning("resolve_reference lượt đầu: không ghi được ràng buộc", exc_info=True)
        return None
    d = r.data
    cons = [c["text"] for c in conversations.update_constraints(cid, d.constraints_add[:3], [], 1)] if d.constraints_add else []
    if not cons:
        return None
    return {"relation": "new", "run_id": None, "turn": None, "confidence": 1.0, "source": "llm", "constraints": cons,
            "standalone": d.standalone.strip()[:300] if d.relation == "new" and d.standalone else ""}


def _guess_relation(question: str) -> str:
    """Quan hệ khi không hỏi LLM chọn lượt: JEV đọc (nếu đủ chắc và là câu nối tiếp), dự phòng là luật từ khóa."""
    r = _jev_relation(question)
    if r is not None and r not in ("new", "chat", "meta"):
        return r
    qa = _ascii(question.lower())
    if re.search(r"\b(vi sao|tai sao|sao lai|nguyen nhan|do dau)\b", qa):
        return "why"
    if re.search(r"\b(sai|khop|lech|chenh|ghi|bao cao|dashboard)\b", qa):
        return "challenge"
    if re.search(r"\b(hai cach|giua hai|so voi (?:cau|luot))\b", qa):
        return "compare"
    return "refine"


def ask_back(question: str, ref: dict[str, Any]) -> dict[str, Any]:
    """Câu trả lời hỏi lại khi không chắc câu mới nói về lượt nào."""
    return {"text": "Mình chưa chắc câu này nói về lượt nào. Bạn chọn giúp:", "headline": None,
            "choices": [{"label": f"Lượt {c['turn']}: {c['question']}", "run_id": c["run_id"], "question": question}
                        for c in ref.get("choices") or []]
            + [{"label": "Hỏi như câu mới", "run_id": "none", "question": question}]}


def reference_note(ref: dict[str, Any]) -> dict[str, Any] | None:
    """Ghi vào interpretation để giao diện hiện “Trả lời cho lượt N” và các ràng buộc đang áp (bấm ✕ để bỏ)."""
    if not ref:
        return None
    cons = {"constraints": ref["constraints"]} if ref.get("constraints") else {}
    if ref.get("relation") in (None, "new", "chat") or not ref.get("run_id"):
        return {"relation": ref.get("relation") or "new", "run_id": None, "turn": None, **cons} if cons else None
    return {k: ref.get(k) for k in ("relation", "run_id", "turn", "confidence", "source", "question", "others")} | \
        {"relation_vi": RELATION_VI.get(ref["relation"], "hỏi tiếp")} | cons


# ------------------------------------------------------------------ thu gọn
class _Summary(BaseModel):
    text: str


SUMMARY_PROMPT = """Tóm tắt phần đầu một cuộc hội thoại phân tích số liệu để dùng làm ngữ cảnh cho các câu sau. Tối đa 120 từ,
tiếng Việt: người dùng đang tìm hiểu điều gì, các kết luận chính (giữ nguyên con số và số lượt, ví dụ “lượt 3: MT trễ cao nhất
10,7%”). Không thêm thông tin ngoài các lượt."""


def maybe_compact(database_id: int, cid: str) -> None:
    """Chạy nền sau mỗi lượt: phần lời của các lượt cũ vượt ngân sách thì tóm tắt (giữ thẻ có cấu trúc nguyên vẹn)."""
    def work() -> None:
        try:
            cs = cards(database_id, cid)
            old = cs[:-RECENT]
            if not old:
                return
            summ = conversations.get_summary(cid) or {}
            if (summ.get("upto") or 0) >= old[-1]["no"]:
                return
            if sum(len(_line(c)) for c in old) < BUDGET_CHARS and len(old) < 12:
                return
            from lvda import llm_keys
            from lvda.rag.gateway import get_gateway, wrap_data

            llm_keys.current_db.set(database_id)
            prev = f"Tóm tắt trước: {summ['text']}\n" if summ.get("text") else ""
            body = "\n".join(_line(c) for c in old if (c["no"] or 0) > (summ.get("upto") or 0))
            r = get_gateway().chat_json("fast", "compact_conversation", f"{SUMMARY_PROMPT}\n{prev}Các lượt:\n{wrap_data(body)}",
                                        _Summary, max_tokens=400)
            conversations.set_summary(cid, {"text": r.data.text.strip(), "upto": old[-1]["no"]})
        except Exception:  # noqa: BLE001 - tóm tắt hỏng thì lần sau làm lại; câu trả lời không phụ thuộc vào nó
            import logging

            logging.getLogger("lvda").exception("compact conversation %s", cid)

    threading.Thread(target=work, daemon=True).start()


def memory_of(run_row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Bộ nhớ lượt (chỉ số, kỳ, chiều, bộ lọc, top…) lưu kèm lượt đích: câu nối với lượt 2 thì kế thừa của lượt 2, không phải
    của lượt cuối."""
    it = (run_row or {}).get("interpretation") or {}
    m = it.get("memory")
    return json.loads(json.dumps(m, default=str)) if m else None


# ------------------------------------------------------------------ câu chất vấn câu trả lời trước của bot
class _Meta(BaseModel):
    explanation: str = Field(description="tối đa 3 câu, trả lời thẳng thắc mắc, chỉ dựa trên dữ kiện của các lượt")
    wrong_turn: int | None = Field(None, description="lượt bot trả lời sai, nếu có")
    rerun_question: str = Field("", description="câu hỏi số liệu đầy đủ ý để trả lời lại cho đúng; rỗng nếu không cần")


META_PROMPT = """Người dùng đang thắc mắc về chính các câu trả lời trước của chatbot phân tích số liệu (ví dụ hai lượt mâu thuẫn).
Đối chiếu các lượt được nhắc (câu hỏi, câu trả lời, SQL đã chạy, kết quả, lý do từ chối) rồi viết:
- explanation: trả lời thẳng, thừa nhận nếu một lượt trả lời sai (nói rõ lượt mấy và vì sao: ví dụ đã kết luận thiếu dữ liệu trong
  khi lượt sau tìm thấy bảng có dữ liệu; hoặc dùng bảng mới có dữ liệu tới ngày X cho kỳ sau ngày đó). Không đổ lỗi cho người dùng,
  không bịa nguyên nhân ngoài dữ kiện, không nêu con số nào không có trong dữ kiện. Tiếng Việt, tối đa 3 câu.
- wrong_turn: số lượt trả lời sai (nếu có).
- rerun_question: câu hỏi của lượt sai viết lại đầy đủ ý để chạy lại cho đúng (giữ đúng ý người dùng ở lượt đó); nếu có dữ kiện về
  bảng/cột đúng thì đưa vào câu (ví dụ “… theo cột order_total của bảng sales_fct_order”). Rỗng nếu không cần chạy lại."""


def meta_answer(database_id: int, cid: str, question: str, ref: dict[str, Any]) -> dict[str, Any] | None:
    """Giải thích các lượt bị chất vấn và câu hỏi nên chạy lại. None khi không gọi được LLM."""
    import json as _json

    from lvda.rag.gateway import GatewayUnavailable, get_gateway, wrap_data
    from lvda.rag.replies import _unsupported

    ids = {ref.get("run_id"), *[o["run_id"] for o in ref.get("others") or []]}
    cs = [c for c in cards(database_id, cid) if c["id"] in ids]
    if not cs:
        return None
    facts = [{k: v for k, v in {"lượt": c["no"], "câu hỏi": c["question"], "đã hiểu là": c.get("understood"), "trạng thái": c["status"],
                                 "trả lời": c.get("answer_text") or c.get("headline"), "thiếu dữ liệu": c.get("missing"),
                                 "SQL": c.get("sql"), "kết quả": c.get("head")}.items() if v not in (None, "")} for c in cs]
    try:
        r = get_gateway().chat_json("fast", "meta_answer", f"{META_PROMPT}\n\nCác lượt: {wrap_data(facts)}\nThắc mắc: {wrap_data(question)}",
                                    _Meta, max_tokens=400)
    except GatewayUnavailable:
        return None
    d = r.data
    exp = d.explanation.strip()
    if not exp or _unsupported(exp, _json.dumps(facts, ensure_ascii=False, default=str), question):
        exp = "Mình đối chiếu lại các lượt bạn nhắc: câu trả lời trước chưa đúng, mình trả lời lại bên dưới."
    by_no = {c["no"]: c for c in cs}
    wrong = by_no.get(d.wrong_turn) if d.wrong_turn else None
    return {"explanation": exp, "rerun_question": d.rerun_question.strip()[:300], "wrong_turn": d.wrong_turn,
            "wrong_run_id": wrong["id"] if wrong else None}
