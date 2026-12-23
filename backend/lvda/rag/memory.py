"""Bộ nhớ hội thoại: câu mới đang nói về lượt nào trong quá khứ, phiếu phân tích đang mở, và thu gọn ngữ cảnh khi dài.

Theo slide Day04/Day07: memory = dữ liệu có cấu trúc + chính sách + truy xuất; ghi ra ngoài context (Write), chọn đúng phần cần
cho lượt này (Select), nén có chủ đích (Compress); không quyết cách hiểu bằng luật bắt chữ trên câu người dùng.

1. Dữ liệu
   - THẺ lượt (card_of): chỉ số, kỳ, chiều, bộ lọc, con số chính, thực thể trong kết quả, đọc lại từ app.qa_runs (MỘT lần đọc
     mỗi lượt, bảng kết quả chỉ lấy 40 dòng đầu).
   - PHIẾU PHÂN TÍCH của cuộc hội thoại (analysis_of / save_analysis): trạng thái có cấu trúc của phân tích đang mở (số đo,
     bảng nguồn, kỳ và gốc của kỳ, chiều chia, bộ lọc, giả định đã chọn, dạng kết quả), mỗi trường ghi lượt nguồn. Lưu trong
     app.conversations.state, cập nhật sau mỗi lượt trả lời có số.
   - Ràng buộc áp cho các câu sau (“từ giờ chỉ xét SP”) trong trạng thái hội thoại.
2. Chính sách (cổng quyết định, không bắt chữ)
   - Cuộc hội thoại chưa có lượt nào: câu mới; chỉ gọi LLM khi JEV đọc câu là đặt phạm vi cho các câu sau.
   - JEV đọc chắc là câu mới, không ràng buộc nào đang áp và câu không đặt phạm vi: câu mới, không gọi LLM.
   - Còn lại: MỘT lần gọi LLM có cấu trúc trả cùng lúc lượt đích, quan hệ, câu tự đủ nghĩa, loại lượt (để T1 khỏi gọi LLM
     phân loại lần nữa) và kỳ: giữ kỳ của lượt đích hay câu tự nói kỳ (để M0 không phải đoán lại từ câu đã viết lại).
   - Gate trên đầu ra của LLM: lượt đích phải tồn tại, loại lượt phải nằm trong bộ nhãn, ràng buộc bỏ phải có thật; không qua
     thì hạ độ chắc và hỏi lại bằng nút chọn lượt.
3. Truy xuất ứng viên: thực thể trong câu trùng giá trị có trong kết quả của lượt nào (đối chiếu với dữ liệu), chỉ số trong
   từ điển của warehouse, độ giống nghĩa (embedding), độ gần. Không dùng luật từ nối, từ chỉ trỏ hay “câu số N”.

Đây là CHỖ DUY NHẤT viết lại câu nối tiếp khi có LLM: câu tự đủ nghĩa (standalone) đi xuống M0 và M0 dùng nguyên câu đó.
Luật ghép slot của M0 chỉ còn là dự phòng khi bước này không gọi được LLM.

Thu gọn: thẻ có cấu trúc và phiếu phân tích luôn giữ, bảng kết quả không vào prompt. Phần lời của các lượt cũ vượt ngân sách
thì một luồng nền tóm thành một đoạn giữ đủ năm thứ: quyết định đã chốt, ràng buộc, nguồn và mốc dữ liệu, câu còn bỏ ngỏ, lần
sửa ý mới nhất (Day04: compaction là lossy, phải nói rõ giữ gì).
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
RELATIONS = ("new", "refine", "about_result", "why", "challenge", "correct", "compare", "meta", "chat")
RELATION_VI = {"refine": "hỏi tiếp", "about_result": "hỏi về kết quả", "why": "hỏi vì sao", "challenge": "đối chiếu con số",
               "correct": "sửa cách hiểu", "compare": "so sánh", "meta": "hỏi lại câu trả lời trước", "chat": "trao đổi"}
FOLLOWING = {"refine", "about_result", "why", "challenge", "correct", "compare", "meta"}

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
    n_rows = res.get("n") if isinstance(res.get("n"), int) else len(res.get("rows") or [])
    return {
        "no": row.get("turn_no"), "id": row["id"], "question": row["question"], "status": row.get("status"),
        "understood": it.get("understood_as") or (it.get("rewritten_question") if it.get("rewritten_question") != row["question"] else None),
        # 300 ký tự như cues._brief: lượt trước pipeline đưa JEV và lượt graph đưa phải trùng nhau thì lần gọi nền mới dùng lại được
        "sql": _sql_brief(row.get("final_sql")), "answer_text": (a.get("text") or "")[:300],
        "missing": a.get("missing_data"), "head": _head(res, n_rows),
        "kind": (it.get("turn") or {}).get("label") or it.get("kind") or row.get("intent"),
        "metric_id": row.get("metric_id") or it.get("metric_id"), "metric": it.get("metric_name"),
        "time": t.get("label"), "dimension": it.get("dimension_label") or it.get("dimension"), "filters": filters,
        "headline": (head or "")[:160], "rows": n_rows, "assumptions": [str(x)[:140] for x in (a.get("assumptions") or [])[:3]],
        "has_number": bool(a.get("headline") or res.get("rows")), "verdict": row.get("final_verdict"),
        "entities": list(dict.fromkeys(_label(e) if re.match(r"^\d{4}-\d{2}-\d{2}$", str(e)) else str(e) for e in ents))[:40],
    }


def _sql_brief(sql: str | None) -> str | None:
    """SQL rút gọn cho prompt: bảng, điều kiện, nhóm (bỏ khoảng trắng thừa), tối đa 400 ký tự."""
    if not sql:
        return None
    return re.sub(r"\s+", " ", sql).strip()[:400]


def _head(res: dict[str, Any], n_rows: int | None = None) -> dict[str, Any] | None:
    rows = res.get("rows") or []
    if not rows:
        return None
    return {"cột": res.get("columns"), "dòng đầu": rows[:3], "số dòng": n_rows if n_rows is not None else len(rows)}


def cards(database_id: int, cid: str) -> list[dict[str, Any]]:
    """Thẻ mọi lượt của cuộc hội thoại, một lần đọc DB. Bảng kết quả chỉ lấy cột và 40 dòng đầu (đủ cho thực thể và dòng đầu)
    cùng số dòng, không kéo cả bảng kết quả của mọi lượt cũ về mỗi lần hỏi."""
    rows = db.fetch_all(
        """SELECT id, turn_no, question, status, intent, metric_id, interpretation, answer, final_verdict, final_sql,
                  CASE WHEN result IS NULL THEN NULL ELSE jsonb_build_object(
                      'columns', result->'columns',
                      'rows', CASE WHEN jsonb_typeof(result->'rows') = 'array'
                                   THEN jsonb_path_query_array(result, '$.rows[0 to 39]') ELSE '[]'::jsonb END,
                      'n', CASE WHEN jsonb_typeof(result->'rows') = 'array' THEN jsonb_array_length(result->'rows') ELSE 0 END)
                  END AS result
           FROM app.qa_runs WHERE conversation_id = %s AND database_id = %s ORDER BY created_at""", (cid, database_id))
    out = []
    for i, r in enumerate(rows):
        r["turn_no"] = r.get("turn_no") or i + 1
        out.append(card_of(r))
    return out


def last_brief(cs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Lượt đã trả lời gần nhất, dạng JEV đọc làm “lượt trước” (thay cho một lần đọc DB riêng)."""
    for c in reversed(cs):
        if c.get("status") != "error":
            return {"question": c["question"], "answer": {"text": c.get("answer_text") or c.get("headline") or ""}}
    return None


def _line(c: dict[str, Any]) -> str:
    """Một dòng cho lượt cũ: “#3 Tỉ lệ giao trễ theo bang (năm 2018) → 10,7%”."""
    scope = ", ".join(x for x in [c.get("metric"), c.get("time"), f"theo {c['dimension']}" if c.get("dimension") else None,
                                  *c.get("filters", [])] if x)
    return f"#{c['no']} {c['question']}" + (f" [{scope}]" if scope else "") + (f" → {c['headline']}" if c.get("headline") else "")


# ------------------------------------------------------------------ phiếu phân tích
def _tables_of(sql: str | None) -> list[str]:
    if not sql:
        return []
    try:
        import sqlglot
        from sqlglot import exp

        names = []
        for tree in sqlglot.parse(sql, read="postgres"):
            if tree is None:
                continue
            ctes = {c.alias_or_name for c in tree.find_all(exp.CTE)}
            for t in tree.find_all(exp.Table):
                if t.name and t.name not in ctes:
                    names.append(f"{t.db}.{t.name}" if t.db else t.name)
        return list(dict.fromkeys(names))[:6]
    except Exception:  # noqa: BLE001 - SQL không phân tích được: phiếu không ghi bảng nguồn
        return []


def analysis_of(run: dict[str, Any], turn_no: int | None) -> dict[str, Any] | None:
    """Phiếu phân tích dựng từ một lượt đã trả lời có số; None khi lượt không mở phân tích nào (trò chuyện, từ chối…)."""
    if run.get("status") not in ("answered", "definition"):
        return None
    it = run.get("interpretation") or {}
    ans = run.get("answer") or {}
    res = run.get("result") or {}
    t = it.get("time") or None
    flags = it.get("flags") or []
    return {
        "turn": turn_no, "run_id": run.get("id"), "question": run.get("question"),
        "understood": it.get("understood_as") or it.get("rewritten_question"),
        "metric": it.get("metric_name") or it.get("metric_id"),
        "tables": _tables_of(run.get("final_sql")),
        "time": ({"label": t.get("label"), "start": t.get("start"), "end": t.get("end"),
                  "origin": "kế thừa lượt trước" if "time_from_basis" in flags else "người dùng nêu"} if isinstance(t, dict) else None),
        "dimension": it.get("dimension_label") or it.get("dimension"),
        "filters": [f"{str(f.get('column', '')).rsplit('.', 1)[-1]}={f.get('value')}" for f in it.get("filters") or []
                    if isinstance(f, dict)],
        "assumptions": [str(x)[:160] for x in (ans.get("assumptions") or [])[:5]],
        "result": {"columns": (res.get("columns") or [])[:8], "rows": len(res.get("rows") or [])} if res else None,
        "verdict": run.get("final_verdict"),
    }


def save_analysis(cid: str | None, run: dict[str, Any]) -> None:
    """Ghi phiếu phân tích sau một lượt (Write ngoài context). Lượt không có số thì giữ phiếu cũ."""
    if not cid:
        return
    a = analysis_of(run, run.get("turn_no"))
    if a is None:
        return
    try:
        conversations.set_analysis(cid, json.loads(json.dumps(a, default=str)))
    except Exception:  # noqa: BLE001 - phiếu chỉ là ngữ cảnh thêm, không được làm hỏng câu trả lời
        import logging

        logging.getLogger("lvda").exception("save_analysis %s", cid)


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


def candidates(database_id: int, question: str, cs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Chấm điểm mọi lượt cũ, trả tối đa MAX_CANDIDATES lượt kèm lý do. Tín hiệu đều đối chiếu với dữ liệu hay nghĩa:
    giá trị có trong kết quả của lượt đó, chỉ số trong từ điển warehouse, độ giống nghĩa, độ gần."""
    from lvda.rag import m0

    qa = _ascii(question.lower())
    hits = m0.analyze(database_id, question, None)["lexicon_hits"]
    q_metrics = {h["id"] for h in hits if h["type"] == "metric"}
    qv = _vec(f"q:{qa}", question)
    n = len(cs)
    scored = []
    for i, c in enumerate(cs):
        why, s = [], 0.0
        ents = [e for e in c["entities"] if len(e) >= 2 and re.search(rf"(?<![a-z0-9]){re.escape(_ascii(e.lower()))}(?![a-z0-9])", qa)]
        if ents:
            s += 3 * min(len(ents), 2)
            why.append("trùng " + ", ".join(ents[:3]))
        if c.get("metric_id") and c["metric_id"] in q_metrics:
            s += 2
            why.append("cùng chỉ số")
        sim = _cos(qv, _vec(f"c:{c['id']}", f"{c['question']} {c.get('headline') or ''}"))
        s += 3 * max(sim - 0.3, 0)
        s += 2.0 * (0.6 ** (n - 1 - i))  # lượt càng gần càng dễ được nhắc tới
        scored.append({**c, "score": round(s, 2), "why": why, "sim": round(sim, 3)})
    scored.sort(key=lambda c: -c["score"])
    return scored[:MAX_CANDIDATES]


def _jev_relation(question: str) -> str | None:
    """Quan hệ với lượt trước do JEV đọc (đủ chắc); None khi không có JEV hoặc chưa chắc: khi đó hỏi LLM."""
    from lvda.rag import cues

    r = cues.get(question, "relation")
    return r if r in RELATIONS else None


def _jev_scope(question: str) -> bool | None:
    """Câu có đặt phạm vi cho các câu sau không (JEV). True/False khi chắc; None khi JEV chưa chắc; False khi không có JEV."""
    from lvda.rag import cues, decision

    f = cues.flag(question, "scope")
    if f is not None:
        return f
    return None if decision.jev_available() and cues.read(question) else False


# ------------------------------------------------------------------ bước 2: LLM chọn lượt đích (một lần gọi cho cả lượt)
class _Ref(BaseModel):
    target: int | None = Field(None, description="lượt chính được nhắc tới; null nếu là câu mới")
    others: list[int] = Field(default_factory=list, description="các lượt khác cũng được nhắc tới (so sánh, chất vấn)")
    relation: Literal["new", "refine", "about_result", "why", "challenge", "correct", "compare", "meta", "chat"]
    confidence: float = Field(ge=0, le=1)
    standalone: str = Field("", description="câu hỏi viết lại đầy đủ ý, chạy được một mình; rỗng nếu không cần chạy số mới")
    turn_label: str = Field("", description="loại của câu mới, một nhãn trong danh sách loại lượt")
    time: Literal["keep", "change", "none"] = Field("none", description="kỳ của câu mới so với lượt đích")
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
  mâu thuẫn”), hoặc nói không hiểu câu trả lời vừa rồi (“bạn đang nói gì vậy”, “ý bạn là sao”, “câu trả lời này là gì”):
  đó không phải trò chuyện. target là lượt bot trả lời sai/nghi sai hoặc lượt người dùng không hiểu, others là lượt còn lại
  được nhắc tới.
- chat: trò chuyện, cảm ơn, hỏi bot làm được gì (không nhắc tới câu trả lời nào trước đó).
Câu có đủ số đo và cách chia riêng (“chi phí của từng miền chia theo loại chi phí”), không dựa vào lượt nào, là new: không gán
kỳ, bộ lọc của lượt trước vào câu đó.
target: số lượt trong cuộc hội thoại (ứng viên có điểm gợi ý, nhưng người dùng nói “câu đầu”, “lượt 3” thì chọn đúng lượt đó dù
không có trong ứng viên). Ưu tiên lượt có thực thể được nhắc (bang, tháng, danh mục…) hơn lượt gần nhất.
confidence là độ chắc đã hiệu chỉnh: chỉ ≥ 0,8 khi rõ ràng; hai lượt đều hợp lý thì ≤ 0,5.
standalone: viết lại câu mới thành MỘT câu hỏi số liệu tiếng Việt đầy đủ ý, hiểu được khi đứng một mình: giữ đối tượng, chỉ số,
kỳ, bộ lọc của lượt đích (lấy từ phiếu phân tích, câu đã hiểu, SQL và kết quả của lượt đó), chỉ đổi phần câu mới đổi. Ví dụ lượt
đích “tỷ lệ X tháng 1/2026”, câu mới “thế các kỳ còn lại thì sao” → “tỷ lệ X theo từng tháng”; câu mới “so với tháng trước và
tháng trước nữa” → “tỷ lệ X tháng 1/2026, 12/2025 và 11/2025”; câu mới “trong đó gồm những mục nào” → “<số của lượt đích> chia
theo từng mục”. Con số trong kết quả (số dòng, số tháng có dữ liệu) KHÔNG phải kỳ: đừng biến “33 tháng” trong kết quả thành “33
tháng qua”. Lượt đích bị từ chối hoặc trả lời sai thì vẫn viết lại theo đúng ý người dùng (không chép lỗi của lượt đó). Để trống
khi câu mới hỏi về cách tính, nguồn, định nghĩa của câu trả lời trước (không cần chạy số mới), khi relation là chat hoặc meta, và
khi relation là new mà không có ràng buộc nào đang áp.
turn_label: loại của câu mới, chọn đúng một nhãn trong danh sách loại lượt.
time: keep khi câu mới không tự nói kỳ nào (giữ đúng kỳ của lượt đích, kể cả khi lượt đích không giới hạn kỳ); change khi câu
mới tự nêu một kỳ khác hay bỏ giới hạn kỳ (“mọi thời điểm”); none khi không chạy số mới hoặc relation là new.
Ràng buộc đang áp (nếu có) là phạm vi người dùng đã chốt cho các câu sau. Viết mọi ràng buộc còn áp vào standalone, kể cả khi
relation là new (“doanh thu năm 2018” khi đang áp “chỉ xét bang SP” → “doanh thu năm 2018 ở bang SP”), trừ khi câu mới tự nói
phạm vi khác cho riêng câu đó.
constraints_add: chỉ khi người dùng nói rõ muốn áp cho các câu SAU (“từ giờ chỉ xét SP”, “các câu sau tính đơn đã giao”), viết
ngắn như “chỉ xét bang SP”. Bộ lọc chỉ cho riêng câu này (“doanh thu SP năm 2018”) KHÔNG phải ràng buộc.
constraints_drop: ràng buộc đang áp mà người dùng bỏ (“bỏ lọc SP”, “xét tất cả các bang”), chép đúng chữ trong danh sách."""


def _context_text(cs: list[dict[str, Any]], summary: dict[str, Any] | None, constraints: list[dict[str, Any]] | None = None,
                  analysis: dict[str, Any] | None = None) -> str:
    recent, old = cs[-RECENT:], cs[:-RECENT]
    parts = []
    if summary and summary.get("text"):
        parts.append(f"Tóm tắt các lượt đầu (tới lượt {summary.get('upto')}): {summary['text']}")
    if constraints is None:
        constraints = [{"text": c} for c in (summary or {}).get("constraints") or []]
    parts.append("Ràng buộc đang áp: " + ("; ".join(c["text"] for c in constraints) if constraints else "không có"))
    if analysis:
        brief = {k: v for k, v in analysis.items() if v not in (None, "", [], {}) and k != "run_id"}
        parts.append(f"Phiếu phân tích đang mở (từ lượt {analysis.get('turn')}): {json.dumps(brief, ensure_ascii=False, default=str)}")
    if old:
        parts.append("Các lượt cũ:\n" + "\n".join(_line(c) for c in old))
    parts.append("Các lượt gần nhất:\n" + "\n".join(_line(c) for c in recent))
    return "\n".join(parts)


def _ask_llm(question: str, cs: list[dict[str, Any]], cands: list[dict[str, Any]], summary: dict[str, Any] | None,
             constraints: list[dict[str, Any]], analysis: dict[str, Any] | None = None):
    from lvda.rag.gateway import get_gateway, wrap_data
    from lvda.rag.turn import LABELS, labels_for

    labels = dict(LABELS) if cs else labels_for(None)  # có lượt trước thì đủ bộ nhãn (kể cả hỏi về câu trả lời vừa có)
    slim = [{k: v for k, v in {
        "lượt": c["no"], "câu hỏi": c["question"], "đã hiểu là": c.get("understood"), "trạng thái": c.get("status"),
        "chỉ số": c.get("metric"), "kỳ": c.get("time"), "chiều": c.get("dimension"), "bộ lọc": c.get("filters") or None,
        "trả lời": c.get("answer_text") or c.get("headline"), "thiếu dữ liệu": c.get("missing"), "SQL": c.get("sql"),
        "kết quả": c.get("head"), "gợi ý": c["why"]}.items() if v not in (None, "", [])} for c in cands]
    user = (f"{PROMPT}\n\nLoại lượt: {wrap_data(labels)}\n\nNgữ cảnh hội thoại:\n"
            f"{wrap_data(_context_text(cs, summary, constraints, analysis))}\n\nỨng viên:\n{wrap_data(slim)}\n\n"
            f"Câu mới: {wrap_data(question)}")
    return get_gateway().chat_json("fast", "resolve_reference", user, _Ref, max_tokens=500)


# ------------------------------------------------------------------ điểm vào
def resolve(database_id: int, cid: str | None, question: str, cs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """{relation, run_id, turn, confidence, source, choices?, turn_label?, time_change?}. relation “new” thì không nối ngữ cảnh.
    cs: thẻ các lượt đã đọc sẵn (pipeline đọc một lần cho cả lượt)."""
    from lvda import obs

    with obs.span("memory.resolve", "memory") as sp:
        out = _resolve(database_id, cid, question, cs)
        sp.update(source=out.get("source"), relation=out.get("relation"))
        return out


def _resolve(database_id: int, cid: str | None, question: str, cs: list[dict[str, Any]] | None) -> dict[str, Any]:
    new = {"relation": "new", "run_id": None, "turn": None, "confidence": 1.0, "source": "rule"}
    if not cid:
        return new
    cs = [c for c in (cs if cs is not None else cards(database_id, cid)) if c["status"] not in ("error",)]
    if not cs:
        return _first_turn(cid, question) or new
    state = conversations.get_state(cid)
    active, analysis = state["constraints"], state.get("analysis")
    jr = _jev_relation(question)
    scope = _jev_scope(question)
    if jr == "new" and not active and scope is False:
        # JEV đọc cả câu lẫn lượt trước và chắc là câu mới, không có phạm vi nào đang áp hay được đặt: khỏi gọi LLM
        return {**new, "source": "jev"}
    follows = jr in FOLLOWING
    cands = candidates(database_id, question, cs)
    top = cands[0]
    if len(cs) == 1 and follows and jr != "meta" and top.get("metric_id") and not active and scope is False:
        # mới có một lượt và JEV chắc là câu nối tiếp (“theo số đơn thì sao”): chỉ có một lượt để nối, khỏi gọi LLM
        return {"relation": jr, "run_id": top["id"], "turn": top["no"], "confidence": 0.9, "source": "single",
                "question": top["question"]}
    second = cands[1]["score"] if len(cands) > 1 else -1e9
    if jr in ("why", "challenge", "meta") and not active and scope is False and top["score"] - second >= 1.0:
        # hỏi vì sao, nghi số, chất vấn câu trả lời của bot: không cần câu viết lại (pipeline bỏ standalone của các quan hệ
        # này, nhánh giải thích đọc SQL và kết quả của lượt đích), chỉ cần lượt đích. JEV chắc quan hệ và một lượt vượt rõ
        # các lượt khác thì lấy lượt đó, khỏi một lần gọi LLM 2–4 s (trace 17/12: ba lượt meta đều gọi)
        out = {"relation": jr, "run_id": top["id"], "turn": top["no"], "confidence": 0.8, "source": "jev",
               "question": top["question"]}
        if jr == "meta":
            out["others"] = [{"turn": c["no"], "run_id": c["id"], "question": c["question"]} for c in cands[1:3]]
        return out
    from lvda import ablate

    try:
        from lvda.rag.gateway import GatewayUnavailable

        # ablation memory_llm: không gọi LLM, đi đúng đường “không có LLM” (ứng viên điểm cao nhất khi JEV chắc là câu nối tiếp)
        r = None if ablate.on("memory_llm") else _ask_llm(question, cs, cands, conversations.get_summary(cid), active, analysis)
    except GatewayUnavailable as e:
        import logging

        logging.getLogger("lvda").warning("resolve_reference: không có LLM (%s), dùng điểm", e)
        r = None
    except Exception:  # noqa: BLE001 - lỗi định dạng của mô hình: dùng ứng viên điểm cao nhất như khi không có LLM
        import logging

        logging.getLogger("lvda").exception("resolve_reference lỗi, dùng điểm")
        r = None
    if r is None:
        # không có LLM: JEV chắc là câu nối tiếp thì nối với ứng viên điểm cao nhất, không thì coi là câu mới
        if follows:
            return {"relation": jr, "run_id": top["id"], "turn": top["no"], "confidence": 0.6, "source": "score",
                    "question": top["question"]}
        return {**new, "source": "score"}
    d = r.data
    if d.constraints_add or d.constraints_drop:
        known = {c["text"] for c in active}
        drop = [x for x in d.constraints_drop if x in known]  # gate: chỉ bỏ ràng buộc có thật, chép đúng chữ
        active = conversations.update_constraints(cid, d.constraints_add[:3], drop, (cs[-1]["no"] or len(cs)) + 1)
    cons = [c["text"] for c in active]
    standalone = d.standalone.strip()[:300] if d.standalone and d.relation not in ("meta", "chat") else ""
    from lvda.rag.turn import LABELS

    label = d.turn_label.strip() if d.turn_label.strip() in LABELS else None  # gate: nhãn phải có thật
    hint = {"turn_label": {"label": label, "p": round(d.confidence, 2)}} if label else {}
    by_no = {c["no"]: c for c in cs}
    scored = {c["no"]: c for c in cands}
    if d.relation in ("new", "chat") or d.target is None:
        if d.relation == "new" and follows:
            # LLM nói câu mới nhưng JEV chắc câu dựa vào lượt trước: trả lời như câu mới sẽ thiếu chủ thể. Nối với ứng viên điểm
            # cao nhất, ghi độ chắc thấp để giao diện có nút “Hỏi như câu mới”
            return {"relation": jr, "run_id": top["id"], "turn": top["no"], "confidence": 0.5, "source": "llm+jev",
                    "question": top["question"], "constraints": cons}
        # câu mới hẳn mà đang có ràng buộc: chạy câu đã viết ràng buộc vào (standalone), như một câu tự đủ nghĩa
        return {**new, "relation": d.relation if d.relation == "chat" else "new", "confidence": d.confidence, "source": "llm",
                "standalone": standalone if d.relation == "new" and cons else "", "constraints": cons, **hint}
    tgt = by_no.get(d.target)
    if tgt is None:  # gate: lượt không tồn tại thì không tin, dùng ứng viên điểm cao nhất và hỏi lại nếu cần
        tgt, conf = top, min(d.confidence, 0.5)
    else:
        conf = d.confidence
    out = {"relation": d.relation, "run_id": tgt["id"], "turn": tgt["no"], "confidence": round(conf, 2), "source": "llm",
           "question": tgt["question"], "reason": d.reason[:200], "target_metric": tgt.get("metric_id"),
           "standalone": standalone, "constraints": cons, "time_change": d.time if d.time != "none" else None, **hint,
           "others": [{"turn": c["no"], "run_id": c["id"], "question": c["question"]}
                      for c in (by_no.get(n) for n in d.others) if c and c["no"] != tgt["no"]][:3]}
    t_score = (scored.get(tgt["no"]) or {}).get("score", top["score"] - 1.5)
    close = [c for c in cands if c["no"] != tgt["no"] and c["score"] >= t_score - 1.5]
    if conf < ASK_BACK_BELOW and close and d.relation != "meta":
        out["choices"] = [{"turn": c["no"], "run_id": c["id"], "question": c["question"]} for c in [tgt, *close][:3]]
    return out


def _first_turn(cid: str, question: str) -> dict[str, Any] | None:
    """Lượt đầu nói phạm vi cho các câu sau (“từ giờ chỉ xét bang SP. Doanh thu 2018?”): ghi ràng buộc và chạy câu đã viết
    ràng buộc vào. Chỉ gọi LLM khi JEV chắc câu đặt phạm vi; câu đầu thường không gọi LLM."""
    from lvda import ablate

    if ablate.on("memory_llm") or not _jev_scope(question):
        # chỉ gọi LLM khi JEV chắc câu đặt phạm vi: JEV chưa chắc mà vẫn gọi thì gần như mọi câu đầu tốn một lần LLM
        # (log 17/12: 4,6–13 s cho “doanh thu 2 tháng gần đây”, lúc Gemini 503 còn chạy qua ba model)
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


SUMMARY_PROMPT = """Tóm tắt phần đầu một cuộc hội thoại phân tích số liệu để dùng làm ngữ cảnh cho các câu sau. Tối đa 150 từ,
tiếng Việt. Bản tóm tắt làm mất thông tin, nên BẮT BUỘC giữ đủ năm thứ (thiếu thứ nào thì ghi “không có”):
1. Quyết định đã chốt: cách tính, giả định đã chọn (ví dụ “tỉnh lấy theo địa chỉ khách, không theo cửa hàng”, “chỉ tính đơn đã giao”).
2. Ràng buộc người dùng đặt cho các câu sau.
3. Nguồn và mốc dữ liệu: bảng đã dùng, dữ liệu tới ngày nào, kỳ đã hỏi.
4. Câu còn bỏ ngỏ: điều người dùng hỏi mà chưa được trả lời (bị từ chối, thiếu dữ liệu, đang chờ chọn).
5. Lần sửa ý mới nhất: người dùng đổi ý gì so với trước (“không phải năm 2017 mà 2018”).
Rồi các kết luận chính, giữ nguyên con số và số lượt (ví dụ “lượt 3: MT trễ cao nhất 10,7%”). Không thêm thông tin ngoài các lượt."""


def _compact_line(c: dict[str, Any]) -> str:
    """Dòng đưa đi tóm tắt: như _line, thêm trạng thái, giả định và phần thiếu dữ liệu để bản tóm tắt giữ được quyết định đã
    chốt và câu còn bỏ ngỏ."""
    extra = []
    if c.get("status") not in ("answered", None):
        extra.append(f"trạng thái: {c['status']}")
    if c.get("assumptions"):
        extra.append("giả định: " + "; ".join(c["assumptions"]))
    if c.get("missing"):
        extra.append(f"thiếu dữ liệu: {c['missing']}")
    return _line(c) + (f" ({' | '.join(extra)})" if extra else "")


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
            body = "\n".join(_compact_line(c) for c in old if (c["no"] or 0) > (summ.get("upto") or 0))
            cons = conversations.get_state(cid)["constraints"]
            if cons:
                body += "\nRàng buộc đang áp: " + "; ".join(c["text"] for c in cons)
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


META_PROMPT = """Người dùng đang thắc mắc về chính các câu trả lời trước của chatbot phân tích số liệu (ví dụ hai lượt mâu thuẫn,
hoặc không hiểu câu trả lời vừa rồi: khi đó giải thích lại bằng lời dễ hiểu câu trả lời đó nói gì, tính trên gì).
Đối chiếu các lượt được nhắc (câu hỏi, câu trả lời, SQL đã chạy, kết quả, lý do từ chối) rồi viết:
- explanation: trả lời thẳng, thừa nhận nếu một lượt trả lời sai (nói rõ lượt mấy và vì sao: ví dụ đã kết luận thiếu dữ liệu trong
  khi lượt sau tìm thấy bảng có dữ liệu; hoặc dùng bảng mới có dữ liệu tới ngày X cho kỳ sau ngày đó). Không đổ lỗi cho người dùng,
  không bịa nguyên nhân ngoài dữ kiện, không nêu con số nào không có trong dữ kiện. Tiếng Việt, tối đa 3 câu. Không hứa sẽ làm
  gì tiếp (“mình sẽ phân tích ngay”): phần chạy lại, nếu có, do hệ thống làm sau và có thể không ra số.
- wrong_turn: số lượt trả lời sai (nếu có).
- rerun_question: chỉ khi lượt sai là một câu hỏi SỐ LIỆU chưa được trả lời đúng và cần số mới: câu hỏi đó viết lại đầy đủ ý (giữ
  đúng ý người dùng ở lượt đó); nếu có dữ kiện về bảng/cột đúng thì đưa vào câu (ví dụ “… theo cột order_total của bảng
  sales_fct_order”). Rỗng khi explanation đã trả lời xong thắc mắc (ví dụ xác nhận hai con số bằng nhau đúng như bảng kết quả),
  hoặc khi lượt sai chỉ diễn giải sai một kết quả đã đúng."""


def meta_answer(database_id: int, cid: str, question: str, ref: dict[str, Any],
                all_cards: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """Giải thích các lượt bị chất vấn và câu hỏi nên chạy lại. None khi không gọi được LLM. all_cards: thẻ đã đọc sẵn."""
    import json as _json

    from lvda.rag.gateway import GatewayUnavailable, get_gateway, wrap_data
    from lvda.rag.replies import _unsupported

    ids = {ref.get("run_id"), *[o["run_id"] for o in ref.get("others") or []]}
    cs = [c for c in (all_cards if all_cards is not None else cards(database_id, cid)) if c["id"] in ids]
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
