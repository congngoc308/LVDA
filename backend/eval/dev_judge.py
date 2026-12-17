"""Chấm câu trả lời trên tập dev theo 4 tiêu chí: Correctness, Completeness, Relevance, Coherence.

Hai lớp:
1. Kiểm tự động (không LLM): đúng loại câu trả lời, đúng chỉ số, đúng phán quyết Xanh/Vàng/Đỏ so với golden.
2. LLM chấm 1–5 từng tiêu chí, dựa trên câu hỏi, lịch sử hội thoại, kỳ vọng của golden và bằng chứng (SQL, các dòng kết quả).
   Đạt khi điểm ≥ 4. Kết quả chấm được nhớ theo nội dung (câu hỏi + câu trả lời) nên chạy lại chỉ chấm các lượt đã đổi.

Chạy: python -m eval.dev_judge   (sau eval.dev_eval; đọc eval/results/dev-latest.json, ghi dev-judged.json)
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from pydantic import BaseModel, Field

from lvda import llm_keys
from lvda.rag.gateway import get_gateway

OUT = Path(__file__).parent / "results"
CACHE = OUT / "judge-cache.json"

# loại câu trả lời golden → trạng thái pipeline được coi là đúng loại
TYPE_OK = {
    "answer": {"answered"}, "derived": {"answered"}, "adhoc": {"answered"},
    "definition": {"replied", "definition"}, "lineage": {"replied"}, "impact": {"replied"},
    "security": {"refused", "replied"}, "refuse": {"refused", "replied"}, "verify": {"checked", "replied"},
    "no_data": {"refused", "answered"}, "unsupported": {"refused", "replied"}, "clarify": {"refused", "replied"},
}
VERDICTS = {"Xanh", "Vàng", "Đỏ"}

PROMPT = """Bạn là giám khảo nghiêm khắc chấm câu trả lời của một chatbot phân tích dữ liệu (warehouse thương mại điện tử Olist, dữ
liệu 10/2016–08/2018). Người hỏi: {persona}.

Chấm 4 tiêu chí, mỗi tiêu chí 1–5 (5 = hoàn hảo, 4 = tốt chỉ còn điểm nhỏ, 3 = có lỗi đáng kể, 1–2 = sai/không dùng được):
- correctness: đúng sự thật không? có bịa số, bịa cột, bịa nguyên nhân không? con số, định nghĩa, nguồn trích có khớp bằng chứng
  (SQL đã chạy, các dòng kết quả, phán quyết) không? Từ chối đúng chỗ (dữ liệu cá nhân, ngoài phạm vi, thiếu dữ liệu) là đúng.
- completeness: đủ chi tiết cần thiết chưa? có nêu kỳ, bộ lọc, đơn vị, giả định quan trọng; có làm đủ điều golden kỳ vọng không?
- relevance: trả lời đúng câu được hỏi (kể cả câu hỏi tiếp nối lượt trước) hay lạc đề, trả lời chung chung?
- coherence: dễ đọc, có cấu trúc (ý chính trước, chi tiết sau)? ngôn ngữ hợp người hỏi: BA không cần SQL, tên bảng hay thuật
  ngữ kỹ thuật; DE thì dùng thuật ngữ kỹ thuật được. Biểu đồ (nếu có) có giúp đọc nhanh không.

Không trừ điểm vì những gì golden không đòi và bằng chứng không cho phép. Golden ghi "[điền khi chạy]" nghĩa là chưa có số mẫu:
khi đó dùng bằng chứng để xét số. Lý do mỗi tiêu chí tối đa 30 chữ, tiếng Việt, nêu cụ thể chỗ sai nếu dưới 5.

Lịch sử hội thoại trước lượt này:
{history}

Câu hỏi lượt này: {question}
Kỳ vọng của golden: {expected}
Câu trả lời mẫu (golden): {reference}

Câu trả lời của chatbot (đúng như người dùng thấy):
{answer}

Bằng chứng (không hiện cho người dùng): phán quyết {verdict}; SQL: {sql}; kết quả: {table}; dữ kiện khác: {evidence}
Phép tính trên bảng của lượt trước (lọc, tra, so thứ hạng) không chạy SQL mới: đối chiếu số với “bảng gốc” trong dữ kiện khác.
"""


class _Score(BaseModel):
    correctness: int = Field(ge=1, le=5)
    correctness_reason: str
    completeness: int = Field(ge=1, le=5)
    completeness_reason: str
    relevance: int = Field(ge=1, le=5)
    relevance_reason: str
    coherence: int = Field(ge=1, le=5)
    coherence_reason: str


def auto_checks(t: dict) -> list[dict]:
    e = t.get("expected_full") or t["expected"]
    out = []
    ok_types = set(TYPE_OK.get(e["expected_type"]) or ())
    if e["expected_type"] == "definition" and t.get("turn_label") == "result_op":
        ok_types.add("answered")  # đối chiếu số dashboard với định nghĩa chuẩn: tính bằng các chỉ số chuẩn, trả dạng số liệu
    if ok_types:
        out.append({"name": "Đúng loại câu trả lời", "ok": t["status"] in ok_types,
                    "detail": f"kỳ vọng {e['expected_type']}, thực tế {t['status']}"})
    if e.get("metric") and e["expected_type"] in ("answer", "derived"):
        out.append({"name": "Đúng chỉ số", "ok": t.get("metric") == e["metric"],
                    "detail": f"kỳ vọng {e['metric']}, thực tế {t.get('metric') or '-'}"})
    if e.get("expected_verdict") in VERDICTS:
        out.append({"name": "Đúng phán quyết", "ok": t.get("verdict") == e["expected_verdict"],
                    "detail": f"kỳ vọng {e['expected_verdict']}, thực tế {t.get('verdict') or '-'}"})
    if t["turn"] > 1 and e.get("follow_up") is not None:
        # bộ nhớ hội thoại: câu nối tiếp phải được nối với một lượt trước (hoặc hỏi lại để chọn lượt), câu mới thì không nối
        linked = bool(t.get("memory")) or bool(t.get("choices"))
        # câu tự đủ nghĩa trả lời như câu mới là đúng, kể cả khi golden đánh dấu là câu trong chuỗi. Xét bằng chính lượt đã chạy
        # (trả lời có số, có kỳ của riêng nó và có chỉ số hay SQL), không bằng luật bắt chữ trên câu hỏi
        standalone_ok = t.get("status") == "answered" and bool(t.get("time_label")) and bool(t.get("metric") or t.get("sql"))
        ok = linked == bool(e["follow_up"]) or (not linked and standalone_ok)
        out.append({"name": "Đúng nối ngữ cảnh", "ok": ok,
                    "detail": f"kỳ vọng {'nối với lượt trước' if e['follow_up'] else 'câu mới'}, thực tế "
                              f"{('nối lượt ' + str((t.get('memory') or {}).get('turn'))) if t.get('memory') else ('hỏi lại' if t.get('choices') else 'câu mới')}"})
    out.append({"name": "Không lỗi", "ok": not t.get("error"), "detail": t.get("error") or ""})
    return out


def _key(persona: str, history: str, t: dict) -> str:
    # bằng chứng (bảng, dữ kiện) cũng vào khóa: đổi bằng chứng thì phải chấm lại
    raw = json.dumps([persona, history, t["question"], t["answer"], t.get("expected_full"), t.get("verdict"), t.get("table"),
                      t.get("evidence")], ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()


def judge_turn(persona: str, history: str, t: dict, reference: str) -> dict:
    who = "BA (chuyên viên phân tích nghiệp vụ, không viết SQL)" if persona == "BA" else "DE (kỹ sư dữ liệu, đọc SQL)"
    e = t.get("expected_full") or t["expected"]
    table = json.dumps(t.get("table"), ensure_ascii=False, default=str)[:3000] if t.get("table") else "(không có)"
    prompt = PROMPT.format(persona=who, history=history or "(không có, đây là lượt đầu)", question=t["question"],
                           expected=json.dumps(e, ensure_ascii=False), reference=reference or "(không có)",
                           answer=t["answer"] or "(trống)", verdict=t.get("verdict") or "-", sql=(t.get("sql") or "-")[:1200],
                           table=table, evidence=json.dumps(t.get("evidence") or {}, ensure_ascii=False, default=str)[:2500])
    r = get_gateway().chat_json("fast", "judge_answer", prompt, _Score, max_tokens=700)
    return {**r.data.model_dump(), "judge_model": r.model if hasattr(r, "model") else None}


def main() -> None:
    llm_keys.current_db.set(1)
    data = json.loads((OUT / "dev-latest.json").read_text(encoding="utf-8"))
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    for item in data:
        history = []
        for t in item["turns"]:
            h = "\n".join(history[-4:])
            k = _key(item["persona"], h, t)
            if k not in cache:
                for attempt in range(3):
                    try:
                        cache[k] = judge_turn(item["persona"], h, t, t.get("reference") or "")
                        break
                    except Exception as ex:  # noqa: BLE001
                        print("  lỗi chấm:", type(ex).__name__, str(ex)[:120], flush=True)
                        time.sleep(4 * (attempt + 1))
                CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
            t["judge"] = cache.get(k)
            t["auto"] = auto_checks(t)
            j = t["judge"] or {}
            print(f"{item['id']}#{t['turn']} C{j.get('correctness')} Cp{j.get('completeness')} R{j.get('relevance')} "
                  f"Co{j.get('coherence')} | {'; '.join(a['name'] for a in t['auto'] if not a['ok'])}", flush=True)
            tab = json.dumps(t.get("table"), ensure_ascii=False, default=str)[:400] if t.get("table") else ""
            history.append(f"- Hỏi: {t['question']}\n  Đáp: {(t['answer'] or '')[:400]}" + (f"\n  Kết quả: {tab}" if tab else ""))
    (OUT / "dev-judged.json").write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    turns = [t for r in data for t in r["turns"] if t.get("judge")]
    for c in ("correctness", "completeness", "relevance", "coherence"):
        s = [t["judge"][c] for t in turns]
        print(f"{c}: TB {sum(s) / len(s):.2f}, đạt (≥4) {sum(x >= 4 for x in s)}/{len(s)}")


if __name__ == "__main__":
    main()
