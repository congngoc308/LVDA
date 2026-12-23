"""DecisionPort (mục 3.1, 4.3): mọi quyết định "chọn trong danh sách đóng" đi qua đây.

- rank / choose: Cross-Encoder ONNX local (không gọi mạng). Điểm sigmoid được đổi thành xác suất trên danh sách đóng
  bằng softmax theo logit, có thêm lựa chọn "không cái nào" với logit cố định, nên câu ad-hoc không bị ép khớp bừa.
- classify / confirm: cần xác suất cho quyết định nhị phân/phân loại. Có khóa JEV (TypeSafe) thì hỏi JEV trước; JEV không
  chắc hoặc không có thì dùng LLM-nhanh qua ModelGateway (structured output có trường confidence), đường lui là Cross-Encoder.
- choose: cross-encoder không chắc thì hỏi JEV trên cùng danh sách (nếu có khóa).
- Ngưỡng ba vùng: high ≥ τ_high → đi tiếp; τ_low ≤ p < τ_high → hỏi lại / giữ dự phòng; < τ_low → nhánh khác.
- Cache quyết định theo hash(câu, danh sách lựa chọn, model) (nhóm cache III).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from lvda import ablate, config
from lvda.agent.nlu import strip_accents
from lvda.rag import onnx_models
from lvda.rag.gateway import GatewayUnavailable, get_gateway, wrap_data

Zone = Literal["high", "mid", "low"]
NONE_LOGIT = math.log(0.03 / 0.97)  # lựa chọn "không cái nào" ~ điểm 0,03 của cross-encoder
_cache: dict[str, object] = {}


@dataclass
class Decision:
    choice: str | None
    p: float
    zone: Zone
    adapter: str
    ranked: list[tuple[str, float]] = field(default_factory=list)
    ms: int = 0
    tokens: int = 0
    cost_usd: float = 0.0


def zone(p: float) -> Zone:
    return "high" if p >= config.TAU_HIGH else "mid" if p >= config.TAU_LOW else "low"


def _key(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _lexical(query: str, docs: list[str]) -> list[float]:
    """Đường lui khi không có cross-encoder: độ phủ trigram ký tự trên bản không dấu."""
    def grams(s: str) -> set[str]:
        s = f"  {strip_accents(s)} "
        return {s[i:i + 3] for i in range(len(s) - 2)}
    q = grams(query)
    return [len(q & grams(d)) / max(len(q), 1) for d in docs]


def rank(query: str, options: dict[str, str]) -> tuple[list[tuple[str, float]], str]:
    """Điểm liên quan 0..1 của từng lựa chọn, giảm dần."""
    if not options:
        return [], "none"
    ids, docs = list(options), list(options.values())
    rr = onnx_models.reranker()
    if rr is not None:
        scores, adapter = rr.score(query, docs), "onnx-rerank"
    else:
        scores, adapter = _lexical(query, docs), "lexical"
    return sorted(zip(ids, scores, strict=True), key=lambda x: -x[1]), adapter


def choose(query: str, options: dict[str, str], *, allow_none: bool = True, prior: dict[str, float] | None = None) -> Decision:
    """Chọn 1 trong danh sách (hoặc None). `prior` cộng thêm logit cho lựa chọn có tín hiệu từ điển (Aho-Corasick)."""
    import time

    t0 = time.perf_counter()
    k = _key("choose", query, options, allow_none, prior)
    if k in _cache and not ablate.on("memo"):
        return _cache[k]  # type: ignore[return-value]
    ranked, adapter = rank(query, options)
    if not ranked:
        return Decision(None, 0.0, "low", adapter)
    logits = []
    for oid, s in ranked:
        s = min(max(s, 1e-4), 1 - 1e-4)
        logits.append((oid, math.log(s / (1 - s)) + (prior or {}).get(oid, 0.0)))
    if allow_none:
        logits.append(("__none__", NONE_LOGIT))
    mx = max(lg for _, lg in logits)
    z = sum(math.exp(lg - mx) for _, lg in logits)
    probs = sorted(((oid, math.exp(lg - mx) / z) for oid, lg in logits), key=lambda x: -x[1])
    best, p = probs[0]
    d = Decision(None if best == "__none__" else best, round(p, 4), zone(p) if best != "__none__" else "low", adapter,
                 [(o, round(q, 4)) for o, q in probs[:6]], round((time.perf_counter() - t0) * 1000))
    if d.zone != "high" and len(options) > 1:
        # cross-encoder không chắc: hỏi JEV trên cùng danh sách (kèm "không cái nào") nếu có khóa
        top = {o: options[o] for o, _ in ranked[:8]}
        j = jev_classify(query, top | ({"__none__": "không lựa chọn nào khớp"} if allow_none else {}),
                         instructions="Lựa chọn nào khớp với câu hỏi?")
        if j is not None and j.zone == "high":
            d = Decision(None if j.choice == "__none__" else j.choice, j.p, "low" if j.choice == "__none__" else "high", "jev",
                         j.ranked, d.ms + j.ms)
    _cache[k] = d
    return d


# ------------------------------------------------------------------ JEV (TypeSafe)
# Theo tài liệu chính thức https://docs.typesafe.ai/api:
#   POST https://api.typesafe.ai/v1/systemone, Authorization: Bearer <khóa>
#   {"model": "jev-1.14.0", "state": <nội dung>, "questions": {"pick": {"type": "choice", "instructions": "...",
#                                                              "criteria": {"<nhãn>": "<mô tả>", ...}}}}   (1–255 lựa chọn)
#   → {"model": "...", "answers": {"pick": {"type": "choice", "choice": "<nhãn>", "confidence": 0.93,
#                                           "probabilities": {"<nhãn>": 0.93, ...}}}, "usage": {"input_tokens": n, ...}}
# Giá: chỉ tính token vào (~$0.042 / 1 triệu token); token ra miễn phí.
JEV_PATH = "/v1/systemone"
JEV_PRICE_PER_TOKEN = 0.042 / 1_000_000


class JevError(RuntimeError):
    pass


def _jev_call(key: str, text: str, labels: dict[str, str], context: str | None, instructions: str | None = None,
              timeout: float = 4.0) -> dict:
    state: str | dict = {"câu hỏi": text, "lượt trước": context} if context else text
    q = {"pick": {"type": "choice", "instructions": instructions or "Câu hỏi này thuộc loại nào?",
                  "criteria": dict(list(labels.items())[:255])}}
    r = _jev_post(key, state, q, timeout)
    ans = r["answers"].get("pick")
    if not isinstance(ans, dict):
        raise JevError("JEV trả dữ liệu không đúng định dạng")
    probs = {str(k): float(v) for k, v in (ans.get("probabilities") or {}).items()}
    return {"label": str(ans.get("choice") or ""), "p": float(ans.get("confidence") or probs.get(ans.get("choice"), 0.0)),
            "probs": probs, "tokens": r["tokens"], "cost_usd": r["cost_usd"]}


def _jev_post(key: str, state: str | dict, questions: dict[str, dict], timeout: float = 4.0) -> dict:
    """Một request, nhiều câu hỏi (choice | noul | score); JEV trả lời từng câu độc lập trên cùng `state`."""
    import time

    import httpx

    from lvda import obs

    body = {"model": config.JEV_MODEL, "state": state, "questions": questions}
    names = ",".join(list(questions)[:8])
    t0 = time.perf_counter()
    try:
        r = httpx.post(f"{config.JEV_BASE_URL}{JEV_PATH}", headers={"Authorization": f"Bearer {key}"}, json=body,
                       timeout=timeout, follow_redirects=False)
    except httpx.HTTPError as e:
        obs.record("jev", "jev", (time.perf_counter() - t0) * 1000, started=t0, questions=names, error=type(e).__name__)
        raise JevError(f"không kết nối được JEV ({type(e).__name__})") from None
    obs.record("jev", "jev", (time.perf_counter() - t0) * 1000, started=t0, questions=names, n=len(questions),
               status=r.status_code if r.status_code >= 400 else None)
    if r.status_code == 401:
        raise JevError("JEV từ chối khóa này")
    if r.status_code in (429, 529):
        raise JevError("JEV đang quá tải hoặc hết hạn mức")
    if r.status_code >= 400:
        raise JevError(f"JEV trả lỗi {r.status_code}")
    try:
        data = r.json()
        answers = data["answers"]
        usage = data.get("usage") or {}
        if not isinstance(answers, dict):
            raise TypeError
    except (ValueError, KeyError, AttributeError, TypeError):
        raise JevError("JEV trả dữ liệu không đúng định dạng") from None
    return {"answers": answers, "tokens": int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0),
            "cost_usd": round(int(usage.get("input_tokens") or 0) * JEV_PRICE_PER_TOKEN, 8)}


def jev_ask(state: str | dict, questions: dict[str, dict], timeout: float = 5.0) -> dict | None:
    """Hỏi JEV nhiều câu trong một lần. Trả {answers: {tên: {value, p, ranked}}, ms, tokens, cost_usd} hoặc None
    (không có khóa / lỗi). choice → value là nhãn; noul → value là True/False, p là độ chắc của chính giá trị đó."""
    import time

    from lvda.llm_keys import jev_key

    key = None if ablate.jev_off() else jev_key()
    if not key or not questions:
        return None
    k = _key("jev_ask", state, questions)
    if k in _cache and not ablate.on("memo"):
        return _cache[k]  # type: ignore[return-value]
    t0 = time.perf_counter()
    try:
        r = _jev_post(key, state, questions, timeout)
    except JevError:
        return None
    out: dict[str, dict] = {}
    for name, q in questions.items():
        a = r["answers"].get(name)
        if not isinstance(a, dict):
            continue
        try:
            if q["type"] == "noul":
                y = float(a["noul"])
                out[name] = {"value": y >= 0.5, "p": round(max(y, 1 - y), 4), "ranked": [("true", round(y, 4)), ("false", round(1 - y, 4))]}
            else:
                probs = sorted(((str(x), float(v)) for x, v in (a.get("probabilities") or {}).items()), key=lambda x: -x[1])
                choice = str(a.get("choice") or "")
                if choice not in q.get("criteria", {}):
                    continue
                out[name] = {"value": choice, "p": round(float(a.get("confidence") or dict(probs).get(choice, 0.0)), 4),
                             "ranked": [(x, round(v, 4)) for x, v in probs[:4]]}
        except (KeyError, TypeError, ValueError):
            continue
    res = {"answers": out, "ms": round((time.perf_counter() - t0) * 1000), "tokens": r["tokens"], "cost_usd": r["cost_usd"]}
    _cache[k] = res
    return res


def jev_probe(key: str) -> None:
    """Thử khóa trước khi lưu: GET /v1/models (không tốn token)."""
    import httpx

    from lvda.llm_keys import LlmKeyError

    try:
        r = httpx.get(f"{config.JEV_BASE_URL}/v1/models", headers={"Authorization": f"Bearer {key}"}, timeout=10,
                      follow_redirects=False)
    except httpx.HTTPError as e:
        raise LlmKeyError(f"Không kết nối được TypeSafe: {type(e).__name__}.") from None
    if r.status_code in (401, 403):
        raise LlmKeyError("TypeSafe từ chối khóa này. Kiểm tra lại API key.")
    if r.status_code >= 400:
        raise LlmKeyError(f"TypeSafe trả lỗi {r.status_code} khi thử khóa.")
    try:
        data = r.json()
        items = data.get("data") if isinstance(data, dict) else data
        names = {(m.get("id") or m.get("name")) if isinstance(m, dict) else str(m) for m in items or []}
    except (ValueError, AttributeError, TypeError):
        names = set()
    if names and config.JEV_MODEL not in names:
        raise LlmKeyError(f"Khóa hợp lệ nhưng tài khoản không dùng được model {config.JEV_MODEL}.")


def jev_available() -> bool:
    from lvda.llm_keys import jev_key

    return bool(jev_key()) and not ablate.jev_off()


def jev_classify(text: str, labels: dict[str, str], context: str | None = None, instructions: str | None = None) -> Decision | None:
    """Gọi JEV; không có khóa hoặc lỗi thì trả None để bậc sau (LLM) xử lý."""
    import time

    from lvda.llm_keys import jev_key

    key = None if ablate.jev_off() else jev_key()
    if not key:
        return None
    k = _key("jev", text, labels, context, instructions)
    if k in _cache and not ablate.on("memo"):
        return _cache[k]  # type: ignore[return-value]
    t0 = time.perf_counter()
    try:
        r = _jev_call(key, text, labels, context, instructions)
    except JevError:
        return None
    lab = r["label"] if r["label"] in labels else None
    p = r["p"] if lab else 0.0
    ranked = sorted(r["probs"].items(), key=lambda x: -x[1])[:6]
    d = Decision(lab, round(p, 4), zone(p), "jev", [(o, round(q, 4)) for o, q in ranked], round((time.perf_counter() - t0) * 1000),
                 r["tokens"], r["cost_usd"])
    _cache[k] = d
    return d


class _Label(BaseModel):
    label: str
    confidence: float = Field(..., ge=0, le=1)
    reason: str = ""


def classify(question: str, labels: dict[str, str], hint: str = "", context: str | None = None, jev: bool = True) -> Decision:
    """Phân loại vào nhãn đóng, kèm xác suất. Thứ tự: JEV (nếu có khóa) → LLM-nhanh → Cross-Encoder."""
    import time

    t0 = time.perf_counter()
    k = _key("classify", question, labels, hint, context, jev)
    if k in _cache and not ablate.on("memo"):
        return _cache[k]  # type: ignore[return-value]
    j = jev_classify(question, labels, context) if jev else None
    if j is not None and j.zone == "high":
        _cache[k] = j
        return j
    gw = get_gateway()
    if gw.available("fast"):
        prompt = (f"Phân loại câu hỏi vào đúng MỘT nhãn trong danh sách, kèm confidence 0..1 đã hiệu chỉnh "
                  f"(chỉ ≥ 0.8 khi thật sự chắc).\nNhãn: {json.dumps(labels, ensure_ascii=False)}\n"
                  f"Gợi ý từ luật: {hint or 'không'}\n"
                  + (f"Lượt trước trong hội thoại: {wrap_data(context)}\n" if context else "")
                  + f"Câu hỏi: {wrap_data(question)}")
        try:
            r = gw.chat_json("fast", "classify", prompt, _Label, max_tokens=200)
            lab = r.data.label if r.data.label in labels else None
            p = r.data.confidence if lab else 0.0
            d = Decision(lab, round(p, 4), zone(p), f"llm:{r.provider}", [(lab or "?", p)],
                         round((time.perf_counter() - t0) * 1000), r.tokens_in + r.tokens_out, r.cost_usd)
            _cache[k] = d
            return d
        except GatewayUnavailable:
            pass
    if j is not None:  # JEV không chắc nhưng LLM không gọi được: dùng JEV còn hơn cross-encoder
        return j
    d = choose(question, labels, allow_none=False)
    d.adapter += "+fallback"
    return d


class _Same(BaseModel):
    same: bool
    confidence: float = Field(..., ge=0, le=1)


def confirm_same(q1: str, q2: str) -> Decision:
    """Hai câu hỏi có cùng một yêu cầu dữ liệu không (M1.3)."""
    k = _key("same", q1, q2)
    if k in _cache and not ablate.on("memo"):
        return _cache[k]  # type: ignore[return-value]
    gw = get_gateway()
    if gw.available("fast"):
        try:
            r = gw.chat_json("fast", "confirm_same",
                             "Hai câu hỏi sau có yêu cầu CÙNG một con số/bảng kết quả không (cùng chỉ số, kỳ, chiều chia, "
                             f"bộ lọc)? Trả {{same, confidence}}.\nA: {wrap_data(q1)}\nB: {wrap_data(q2)}", _Same, max_tokens=80)
            p = r.data.confidence if r.data.same else 1 - r.data.confidence
            d = Decision("same" if r.data.same else "different", round(p, 4), zone(p), f"llm:{r.provider}",
                         tokens=r.tokens_in + r.tokens_out, cost_usd=r.cost_usd)
            _cache[k] = d
            return d
        except GatewayUnavailable:
            pass
    rr = onnx_models.reranker()
    s = rr.score(q1, [q2])[0] if rr else _lexical(q1, [q2])[0]
    norm = lambda x: re.sub(r"\W+", " ", strip_accents(x)).strip()  # noqa: E731
    p = 1.0 if norm(q1) == norm(q2) else s
    d = Decision("same" if p >= config.TAU_HIGH else "different", round(p, 4), zone(p), "onnx-rerank" if rr else "lexical")
    _cache[k] = d
    return d
