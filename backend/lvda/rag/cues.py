"""Tín hiệu của câu hỏi đọc bằng JEV, thay cho các luật bắt chữ.

Mỗi lượt hỏi gọi JEV MỘT lần (kết quả nhớ theo câu và lượt trước) cho các trường dưới đây. Các bước sau hỏi tín hiệu qua
get()/flag(); JEV đủ chắc thì dùng, không có khóa JEV, JEV lỗi hay chưa chắc thì trả None để bước đó dùng luật cũ làm dự
phòng. Nhờ vậy câu gõ không dấu, sai chính tả hay nói theo cách khác vẫn được hiểu, mà mất JEV thì hệ thống vẫn chạy như cũ.

Trường:
  relation  câu nói gì với lượt trước (chỉ hỏi khi có lượt trước); cùng bộ nhãn với bộ nhớ hội thoại
  ask       câu hỏi muốn biết điều gì (cao nhất, thay đổi, tỷ trọng, ngưỡng, tra một nhóm…)
  kind      loại câu đặc biệt không đi đường số liệu thường (xin lời khuyên, hỏi lịch, hỏi quyền xem…)
  task      việc kỹ thuật (bảng, join, lineage, chất lượng, SQL, định nghĩa chỉ số)
  relative  câu dùng mốc thời gian tính từ hiện tại không
  parts     câu gồm nhiều câu hỏi số liệu riêng không
  scope     câu đặt, đổi hay bỏ phạm vi cho các câu sau không (bộ nhớ hội thoại quyết có gọi LLM ghi ràng buộc)
"""

from __future__ import annotations

import contextvars
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from lvda import ablate, config

log = logging.getLogger("lvda.rag.cues")

RELATION = {
    "new": "câu hỏi mới, tự đủ nghĩa, không dựa vào lượt trước",
    "refine": "hỏi tiếp trên lượt trước, đổi hay thêm một phần (chỉ số, kỳ, cách chia, bộ lọc): còn SP thì sao, theo số đơn thì sao",
    "about_result": "hỏi trên chính bảng kết quả vừa trả: lọc, tra một nhóm, nhóm nào cao nhất trong bảng đó",
    "why": "hỏi vì sao kết quả của lượt trước như vậy",
    "challenge": "đưa một con số khác để đối chiếu, hoặc nghi số của lượt trước sai",
    "correct": "sửa cách hiểu của lượt trước: ý tôi là…, không phải…, tôi hỏi … mà",
    "compare": "so kết quả lượt trước với một lượt khác",
    "meta": "chất vấn hay không hiểu chính câu trả lời trước của trợ lý (sao lúc trước bảo không có dữ liệu, bạn đang nói gì "
            "vậy, ý bạn là sao)",
    "chat": "trò chuyện, cảm ơn, hỏi trợ lý làm được gì, không nhắc tới câu trả lời nào trước đó",
}
ASK = {
    "value": "hỏi một con số hay bảng số thông thường (tổng, theo nhóm, theo thời gian, diễn biến)",
    "top": "hỏi nhóm hay kỳ nào cao nhất, nhiều nhất, tốt nhất",
    "bottom": "hỏi nhóm hay kỳ nào thấp nhất, ít nhất, kém nhất",
    "change": "hỏi tăng hay giảm bao nhiêu, thay đổi thế nào giữa các kỳ",
    "change_top": "hỏi nhóm hay kỳ nào tăng mạnh nhất",
    "change_bottom": "hỏi nhóm hay kỳ nào giảm mạnh nhất",
    "share": "hỏi một nhóm chiếm bao nhiêu phần, tỷ trọng của nó",
    "composition": "hỏi cơ cấu: con số đến chủ yếu từ nhóm nào, đóng góp của các nhóm",
    "threshold": "lọc các nhóm theo một ngưỡng số (trên 100 đơn, hơn 10%, ít nhất 5)",
    "lookup": "tra số của một nhóm hay kỳ cụ thể (SP thì sao, tháng 3 bao nhiêu)",
    "rank_diff": "so thứ hạng của các nhóm giữa hai cách xếp",
    "reconcile": "đưa một con số từ nơi khác (dashboard, báo cáo, file Excel) để đối chiếu",
    "relation": "hỏi quan hệ, ảnh hưởng giữa hai đại lượng (diện tích và doanh thu, vị trí và doanh thu)",
}
KIND = {
    "data": "câu hỏi số liệu, hoặc câu không thuộc các loại dưới",
    "causal": "hỏi nguyên nhân: vì sao, do đâu, có bất thường không, tốt hay xấu",
    "advice": "xin lời khuyên: có nên làm gì, đặt mục tiêu bao nhiêu là hợp lý",
    "calendar": "hỏi về chính một ngày lễ, dịp (ngày nào, nghỉ mấy ngày, kéo dài bao lâu), không hỏi số liệu",
    "permission": "hỏi về quyền xem dữ liệu: cột nào bị che, nhạy cảm, mình được xem gì",
    "where": "hỏi dữ liệu nằm ở bảng, cột nào, tìm ở đâu",
    "either": "hỏi con số vừa có là cách hiểu A hay cách hiểu B",
    "about_answer": "hỏi về chính câu trả lời vừa có, không xin số mới: số đó tính trong khoảng thời gian nào, lấy từ đâu, tính "
                    "thế nào, đơn vị gì, vì sao các số cộng lại không ra tổng hay không ra 100%",
    "time_meaning": "hỏi một mốc thời gian (tháng trước, năm nay) được hiểu là kỳ nào",
}
ABOUT = {
    "period": "hỏi số liệu vừa trả tính trong khoảng thời gian nào, tới ngày nào",
    "source": "hỏi số liệu lấy từ bảng, nguồn nào",
    "how": "hỏi số liệu được tính thế nào, công thức gì",
    "unit": "hỏi đơn vị của số liệu",
    "filter": "hỏi có tính, có lọc, có loại trừ gì không",
    "other": "không hỏi về câu trả lời vừa có, hoặc hỏi điều khác",
}
TASK = {
    "none": "không phải câu hỏi kỹ thuật về bảng, cột, SQL hay định nghĩa chỉ số",
    "describe": "xem bảng hay cột có gì, mô tả, kiểu dữ liệu, nằm ở bảng nào",
    "list_tables": "liệt kê các bảng của warehouse",
    "join": "cách nối hai bảng, khóa nối",
    "grain": "grain, khóa chính, mỗi dòng của bảng là gì",
    "upstream": "cột hay bảng lấy từ đâu (nguồn)",
    "downstream": "đổi, xóa cột hay bảng thì ảnh hưởng gì, những gì đang dùng nó",
    "deprecated": "bảng đã ngừng dùng: còn dùng được không, dùng bảng nào thay, chỉ số nào còn phụ thuộc",
    "fresh": "dữ liệu cập nhật tới ngày nào",
    "nulls": "giá trị trống, null, thiếu",
    "dups": "trùng lặp, có duy nhất không",
    "write_sql": "nhờ viết một câu SQL mới",
    "prev_sql": "hỏi về câu SQL vừa chạy",
    "def_card": "hỏi định nghĩa, công thức của một chỉ số",
    "def_specific": "hỏi một ý cụ thể về định nghĩa chỉ số: có gồm hay tính X không, hai chỉ số khác nhau chỗ nào, nên dùng chỉ số nào",
    "def_ratio": "hỏi chỉ số A có bằng B chia C không",
    "def_drop": "hỏi bỏ một điều kiện, bộ lọc của chỉ số thì con số đổi thế nào",
}
FLAGS = {
    "relative": ("Câu hỏi có dùng mốc thời gian tính từ hiện tại không (gần đây, tháng trước, năm nay, hôm qua, dạo này)?",
                 {"true": "có mốc tính từ hiện tại", "false": "không, hoặc chỉ có mốc cụ thể như tháng 3/2024"}),
    "people": ("Câu có đếm số khách hàng hay người giao dịch không (bao nhiêu khách hàng, số người mua, số người bán), không phải "
               "đếm đơn hay giao dịch? Đếm nhân viên, nhân sự nội bộ thì không tính.",
               {"true": "đếm khách hàng hay người giao dịch", "false": "không đếm khách hàng hay người giao dịch"}),
    "refers": ("Câu có nhắc tới chính các nhóm vừa xuất hiện ở câu trả lời trước không (bang đó, các danh mục này, những tháng "
               "trên)?", {"true": "có nhắc các nhóm của câu trả lời trước", "false": "không"}),
    "exclude": ("Câu có yêu cầu bỏ bớt, loại trừ một phần dữ liệu không (bỏ đơn hủy, ngoại trừ SP, không tính nhóm X, thay vì …)?",
                {"true": "có bỏ bớt hoặc loại trừ", "false": "không"}),
    "parts": ("Câu có gồm từ hai câu hỏi số liệu riêng, mỗi câu một chỉ số, cần trả lời riêng không? So sánh hai thứ trong một "
              "câu, hay một chỉ số chia theo nhóm, không tính.",
              {"true": "có nhiều câu hỏi riêng", "false": "chỉ một câu hỏi"}),
    # bộ nhớ hội thoại: câu đặt hay bỏ phạm vi cho các câu SAU thì phải qua LLM để ghi ràng buộc (thay luật bắt “từ giờ”, “bỏ lọc”)
    "scope": ("Câu có đặt, đổi hay bỏ một phạm vi áp cho các câu hỏi SAU không (từ giờ chỉ xét…, các câu sau tính…, mặc định…, bỏ "
              "lọc…, xét tất cả…)? Bộ lọc chỉ cho riêng câu này thì không tính.",
              {"true": "có đặt, đổi hay bỏ phạm vi cho các câu sau", "false": "không, hoặc chỉ lọc cho riêng câu này"}),
}

_ctx: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("lvda_cues", default=None)


def begin(database_id: int | None, prev: dict[str, Any] | None, question: str, keep: bool = False) -> None:
    """Đặt câu đang hỏi và lượt trước cho lượt hỏi này (gọi ở đầu pipeline và đầu graph). Chỉ câu đã đăng ký mới được đọc
    bằng JEV: m0.analyze còn chạy trên câu cũ, câu đã viết lại… và những chỗ đó dùng luật như trước, không tốn thêm lượt gọi."""
    c = _ctx.get()
    texts = {_k(question)}
    futures: dict = {}
    if keep and c and c.get("db") == database_id:
        texts |= c.get("texts", set())  # graph chạy câu đã viết lại: câu người dùng gõ vẫn đọc được
        futures = c.get("futures") or {}
    brief = _brief(prev)
    if keep and c and (brief == c.get("prev") or brief is None):
        # cùng lượt trước: giữ đúng đối tượng để lần gọi đã chạy nền vẫn dùng được. Graph chạy câu mới (không nối lượt nào)
        # cũng giữ lượt trước của pipeline: các trường đọc câu (ask, kind, task…) không đổi theo việc có kèm lượt trước, gọi
        # JEV lại chỉ để bỏ ngữ cảnh là mất thêm ~0,6 s mỗi câu (trace 17/12)
        brief = c.get("prev")
    _ctx.set({"db": database_id, "prev": brief, "texts": texts, "futures": futures})


def structural() -> bool:
    """True while the V1 engine answers a turn: every meaning field comes from its understanding (lvda.v1), so the reused
    reply code takes no keyword fallback on the user's text (BRIEF hard rule). False for the legacy pipeline."""
    return bool((_ctx.get() or {}).get("structural"))


def _k(text: str) -> str:
    return " ".join((text or "").split()).lower()


def _brief(prev: dict[str, Any] | None) -> dict[str, str] | None:
    if not prev or not prev.get("question"):
        return None
    ans = prev.get("answer")
    text = (ans.get("text") if isinstance(ans, dict) else ans) or ""
    return {"question": prev["question"], "answer": str(text)[:300]}


def last_turn(database_id: int, cid: str | None) -> dict[str, Any] | None:
    """Lượt đã trả lời gần nhất của cuộc hội thoại (ngữ cảnh cho JEV khi đọc câu mới)."""
    if not cid:
        return None
    from lvda import db

    try:
        return db.fetch_one("""SELECT question, answer FROM app.qa_runs WHERE conversation_id = %s AND database_id = %s
                               AND status <> 'error' ORDER BY created_at DESC LIMIT 1""", (cid, database_id))
    except Exception:  # noqa: BLE001 - không đọc được lịch sử thì đọc câu như câu đầu
        log.exception("cues.last_turn")
        return None


def _questions(has_prev: bool) -> dict[str, dict[str, Any]]:
    qs: dict[str, dict[str, Any]] = {}
    if has_prev:
        qs["relation"] = {"type": "choice", "instructions": "Câu mới nói gì với lượt trước trong hội thoại?", "criteria": RELATION}
        qs["about"] = {"type": "choice", "instructions": "Nếu câu hỏi về chính câu trả lời vừa có thì hỏi khía cạnh nào?",
                       "criteria": ABOUT}
    qs["ask"] = {"type": "choice", "instructions": "Câu hỏi muốn biết điều gì?", "criteria": ASK}
    qs["kind"] = {"type": "choice", "instructions": "Câu này thuộc loại nào?", "criteria": KIND}
    qs["task"] = {"type": "choice", "instructions": "Nếu là câu hỏi kỹ thuật về dữ liệu thì là việc gì?", "criteria": TASK}
    for name, (ins, crit) in FLAGS.items():
        qs[name] = {"type": "noul", "instructions": ins, "criteria": crit}
    return qs


_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="cues")


def prefetch(text: str) -> None:
    """Gọi JEV ở luồng nền ngay đầu lượt hỏi, chạy song song với bộ nhớ hội thoại, nạp chỉ mục…: bước đầu tiên cần tín hiệu
    chỉ còn chờ phần còn lại của lần gọi."""
    c = _ctx.get()
    if not c or _k(text) not in c.get("texts", set()) or ablate.jev_off("cues"):
        return
    futures, key = c.setdefault("futures", {}), (_k(text), id(c.get("prev")))
    if key not in futures:  # pipeline đã gọi cho đúng câu và lượt trước này thì graph dùng lại
        futures[key] = _pool.submit(contextvars.copy_context().run, _read_now, text)


def read(text: str) -> dict[str, dict[str, Any]] | None:
    """Các trường của câu (một lần gọi JEV, nhớ theo câu và lượt trước). None khi không có JEV hoặc JEV lỗi."""
    c = _ctx.get() or {}
    if not text or _k(text) not in c.get("texts", set()) or ablate.jev_off("cues"):
        return None
    fut = (c.get("futures") or {}).get((_k(text), id(c.get("prev"))))
    if fut is not None:
        try:
            return fut.result(timeout=10)
        except Exception:  # noqa: BLE001 - quá lâu hay lỗi: các bước dùng luật dự phòng
            log.warning("cues.prefetch không xong, dùng luật dự phòng")
            return None
    return _read_now(text)


def _read_now(text: str) -> dict[str, dict[str, Any]] | None:
    from lvda.rag import decision
    from lvda.rag.m0 import normalize

    if not decision.jev_available():
        return None
    c = _ctx.get() or {}
    prev = c.get("prev")
    state: str | dict = {"câu hỏi": normalize(text)[0], "lượt trước": prev} if prev else normalize(text)[0]
    try:
        r = decision.jev_ask(state, _questions(bool(prev)))
    except Exception:  # noqa: BLE001 - tín hiệu chỉ là phần thêm: lỗi thì các bước dùng luật dự phòng
        log.exception("cues.read")
        return None
    if r is not None:
        c.setdefault("ms", {})[_k(text)] = r.get("ms")  # thời gian thật của lần gọi JEV, cho trace
    return (r or {}).get("answers") or None


def jev_ms(text: str) -> float | None:
    """Thời gian lần gọi JEV đọc tín hiệu của câu này (ms); None khi chưa gọi hay lấy từ bộ nhớ đệm."""
    return ((_ctx.get() or {}).get("ms") or {}).get(_k(text))


def get(text: str, name: str, min_p: float | None = None) -> str | None:
    """Giá trị của trường khi JEV đủ chắc (mặc định τ_high); không thì None (bước gọi dùng luật dự phòng)."""
    f = (read(text) or {}).get(name)
    if not f or f["p"] < (config.TAU_HIGH if min_p is None else min_p):
        return None
    return f["value"]


def flag(text: str, name: str, min_p: float | None = None) -> bool | None:
    """Trường có/không: True/False khi JEV đủ chắc, None khi không biết."""
    v = get(text, name, min_p)
    return v if isinstance(v, bool) else None


def summary(text: str) -> dict[str, Any]:
    """Bản gọn cho trace: tên → [giá trị, p]."""
    return {k: [v["value"], v["p"]] for k, v in (read(text) or {}).items()}
