"""DecisionPort (mục 3.1, 4.3): mọi quyết định "chọn trong danh sách đóng" đi qua đây.

- rank / choose: Cross-Encoder ONNX local (không gọi mạng). Điểm sigmoid được đổi thành xác suất trên danh sách đóng
  bằng softmax theo logit, có thêm lựa chọn "không cái nào" với logit cố định, nên câu ad-hoc không bị ép khớp bừa.
- classify / confirm: cần xác suất cho quyết định nhị phân/phân loại. Thiết kế gốc dùng JEV (TypeSafe); bản này dùng
  LLM-nhanh qua ModelGateway (structured output có trường confidence), đường lui là Cross-Encoder.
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

from lvda import config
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
    if k in _cache:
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
    _cache[k] = d
    return d


class _Label(BaseModel):
    label: str
    confidence: float = Field(..., ge=0, le=1)
    reason: str = ""


def classify(question: str, labels: dict[str, str], hint: str = "") -> Decision:
    """Phân loại vào nhãn đóng, kèm xác suất (vai trò của JEV trong thiết kế gốc)."""
    import time

    t0 = time.perf_counter()
    k = _key("classify", question, labels, hint)
    if k in _cache:
        return _cache[k]  # type: ignore[return-value]
    gw = get_gateway()
    if gw.available("fast"):
        prompt = (f"Phân loại câu hỏi vào đúng MỘT nhãn trong danh sách, kèm confidence 0..1 đã hiệu chỉnh "
                  f"(chỉ ≥ 0.8 khi thật sự chắc).\nNhãn: {json.dumps(labels, ensure_ascii=False)}\n"
                  f"Gợi ý từ luật: {hint or 'không'}\nCâu hỏi: {wrap_data(question)}")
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
    d = choose(question, labels, allow_none=False)
    d.adapter += "+fallback"
    return d


class _Same(BaseModel):
    same: bool
    confidence: float = Field(..., ge=0, le=1)


def confirm_same(q1: str, q2: str) -> Decision:
    """Hai câu hỏi có cùng một yêu cầu dữ liệu không (M1.3)."""
    k = _key("same", q1, q2)
    if k in _cache:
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
