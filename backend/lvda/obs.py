"""Quan sát một lượt hỏi (Day13): trace dạng cây từ lúc nhận request tới lúc lưu, và trần thời gian của lượt (Day04).

- begin() ở đầu answer_question: mở bản ghi cho request (request_id, câu hỏi, mốc bắt đầu, hạn chót của lượt).
- span()/record(): mọi bước đáng đo ghi vào bản ghi, kể cả phần chạy trước graph (bộ nhớ hội thoại, tách câu), từng lần gọi
  JEV và LLM (model, ms, token, lỗi), và phần lưu kết quả. Luồng con chép contextvars nên ghi vào cùng bản ghi.
- remaining()/expired(): còn bao nhiêu giây trong ngân sách của lượt; vòng sửa SQL và gateway đọc để dừng đúng lúc.
- finish(): ghi một dòng JSON vào logs/trace.jsonl (kể cả khi DB tắt vẫn còn dấu vết để phân tích).

Không chứa nội dung kết quả hay khóa; câu hỏi được ghi để biết câu nào chậm.
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from lvda import config

log = logging.getLogger("lvda.obs")

_req: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("lvda_obs", default=None)
_file_lock = threading.Lock()
TRACE_FILE = Path(config.BASE_DIR) / "logs" / "trace.jsonl"


def begin(request_id: str, question: str, budget_s: float | None = None,
          listener: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """listener: nhận sự kiện tiến trình ({"type": "stage", "stage": i}) để giao diện hiện đúng bước đang chạy (Day08)."""
    t0 = time.perf_counter()
    rec = {"rid": request_id, "question": question[:300], "t0": t0, "wall": time.time(),
           "deadline": t0 + (config.TURN_BUDGET_S if budget_s is None else budget_s),
           "spans": [], "lock": threading.Lock(), "listener": listener, "stage": -1}
    _req.set(rec)
    return rec


# giai đoạn hiện trên giao diện: 0 hiểu câu hỏi, 1 viết SQL, 2 kiểm định, 3 chạy truy vấn
STAGES = ("Hiểu câu hỏi", "Viết SQL", "Kiểm định", "Chạy truy vấn")
NODE_STAGE = {"turn": 0, "m0": 0, "m1": 0, "m2": 0, "m3": 0, "m5_branch": 1, "m9a": 1, "m5_merge": 1, "m6": 1, "m7": 1,
              "m8": 1, "m9b": 1, "m10": 1, "m11": 2, "rulefix": 2, "m12": 3, "m13": 3}


def node(name: str) -> None:
    """Graph vào một node: báo giai đoạn mới cho giao diện (chỉ tiến, vòng sửa SQL không kéo thanh tiến trình lùi lại)."""
    rec = _req.get()
    if rec is None or rec.get("listener") is None:
        return
    st = NODE_STAGE.get(name)
    if st is None or st <= rec["stage"]:
        return
    rec["stage"] = st
    try:
        rec["listener"]({"type": "stage", "stage": st, "label": STAGES[st]})
    except Exception:  # noqa: BLE001 - giao diện ngắt kết nối không được làm hỏng câu trả lời
        log.debug("listener lỗi", exc_info=True)


def notify(event: dict[str, Any], once: str | None = None) -> None:
    """Gửi thêm một sự kiện tiến trình cho giao diện (ví dụ tên kết quả đã hiểu, phán quyết trước khi có số).
    once: chỉ gửi lần đầu theo khóa này trong lượt (vòng sửa SQL đi qua node nhiều lần)."""
    rec = _req.get()
    if rec is None or rec.get("listener") is None:
        return
    if once:
        sent = rec.setdefault("notified", set())
        if once in sent:
            return
        sent.add(once)
    try:
        rec["listener"](event)
    except Exception:  # noqa: BLE001 - giao diện ngắt kết nối không được làm hỏng câu trả lời
        log.debug("listener lỗi", exc_info=True)


def current() -> dict[str, Any] | None:
    return _req.get()


def record(name: str, kind: str, ms: float, started: float | None = None, **attrs: Any) -> None:
    rec = _req.get()
    if rec is None:
        return
    at = round(((started if started is not None else time.perf_counter() - ms / 1000) - rec["t0"]) * 1000)
    entry = {"name": name, "kind": kind, "at_ms": at, "ms": round(ms, 1),
             **{k: v for k, v in attrs.items() if v is not None}}
    with rec["lock"]:
        rec["spans"].append(entry)


@contextmanager
def span(name: str, kind: str = "step", **attrs: Any) -> Iterator[dict[str, Any]]:
    """Đo một đoạn; attrs thêm sau được bằng cách sửa dict trả về."""
    t0 = time.perf_counter()
    extra: dict[str, Any] = dict(attrs)
    try:
        yield extra
    except Exception as e:
        extra["error"] = type(e).__name__
        raise
    finally:
        record(name, kind, (time.perf_counter() - t0) * 1000, started=t0, **extra)


def remaining() -> float | None:
    """Số giây còn lại của ngân sách lượt; None khi không ở trong một lượt hỏi (kiểm thử, việc nền)."""
    rec = _req.get()
    return None if rec is None else rec["deadline"] - time.perf_counter()


def expired(margin_s: float = 0.0) -> bool:
    r = remaining()
    return r is not None and r <= margin_s


def finish(run: dict[str, Any] | None = None, *, error: str | None = None) -> None:
    rec = _req.get()
    if rec is None:
        return
    _req.set(None)
    total = round((time.perf_counter() - rec["t0"]) * 1000)
    usage = (run or {}).get("usage") or {}
    from lvda import ablate

    line = {"ts": round(rec["wall"], 3), "rid": rec["rid"], "question": rec["question"], "total_ms": total,
            "status": (run or {}).get("status"), "error": error, "llm_calls": usage.get("llm_calls"),
            "over_budget": total > (rec["deadline"] - rec["t0"]) * 1000,
            "spans": sorted(rec["spans"], key=lambda s: s["at_ms"]),
            "graph": [{k: s.get(k) for k in ("step", "ms", "kind", "adapter", "model", "provider") if s.get(k) is not None}
                      for s in usage.get("steps") or []]}
    if ablate.label():
        line["ablate"] = ablate.label()
    try:
        with _file_lock:
            TRACE_FILE.parent.mkdir(parents=True, exist_ok=True)
            with TRACE_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
    except OSError:
        log.warning("không ghi được trace.jsonl", exc_info=True)
