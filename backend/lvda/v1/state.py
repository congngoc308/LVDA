"""Conversation state of the V1 engine: one versioned JSON document per conversation (`app.conversations.state["v1"]`).

Written by code outside the prompt (d04 "Write"), never re-parsed from answer text (memory audit 2.1):

    {"v": 7,
     "frames": {"3": {turn, run_id, question, standalone, kind (metric|adhoc), metrics, periods [span], all_time, dim,
                       filters [{col, op, vals}], sort, limit, offset, threshold, shape,
                       result {columns, row_count, keys [first ≤ 8 group values, in order]}, sql_hash}},
     "active": 3,                                  # frame the next elliptical question applies to
     "constraints": [{col, op, vals, since}],      # scopes for the following questions ("từ giờ chỉ xét SP")
     "pending": {about, reason, text, options [{id, label, period?, metric?, value?}], partial_frame, turn} | null}

Compression is structural: the prompt shows the last FULL frames in full and older ones as one short line; there is no
LLM summary on the hot path.
"""

from __future__ import annotations

import copy
import hashlib
from typing import Any

KEY = "v1"
FULL = 6
MAX_FRAMES = 30


def empty() -> dict[str, Any]:
    return {"v": 0, "frames": {}, "active": None, "constraints": [], "pending": None}


def load(cid: str | None) -> dict[str, Any]:
    if not cid:
        return empty()
    from lvda import conversations, db

    conversations.ensure_schema()
    r = db.fetch_one("SELECT state FROM app.conversations WHERE id = %s", (cid,))
    st = ((r or {}).get("state") or {}).get(KEY)
    if not isinstance(st, dict):
        return empty()
    out = empty() | st
    out["frames"] = {str(k): v for k, v in (out.get("frames") or {}).items()}
    return out


def save(cid: str | None, state: dict[str, Any]) -> None:
    if not cid:
        return
    from lvda import conversations

    frames = state.get("frames") or {}
    if len(frames) > MAX_FRAMES:
        keep = sorted(frames, key=int)[-MAX_FRAMES:]
        state["frames"] = {k: frames[k] for k in keep}
    # constraints also go to the key the app and the harness already read (conversations.get_state → constraints)
    cons = [{"text": constraint_text(c), "since": c.get("since"), "filter": c} for c in state.get("constraints") or []]
    conversations.set_state(cid, {KEY: state, "constraints": cons})


def sql_hash(sql: str | None) -> str | None:
    return hashlib.sha256(" ".join((sql or "").lower().split()).encode()).hexdigest()[:12] if sql else None


def frame_of(state: dict[str, Any], turn: Any) -> dict[str, Any] | None:
    if turn is None:
        return None
    return (state.get("frames") or {}).get(str(turn))


def active(state: dict[str, Any]) -> dict[str, Any] | None:
    return frame_of(state, state.get("active"))


def add_frame(state: dict[str, Any], frame: dict[str, Any]) -> None:
    state.setdefault("frames", {})[str(frame["turn"])] = frame
    state["active"] = frame["turn"]


def copy_frame(f: dict[str, Any] | None) -> dict[str, Any]:
    return copy.deepcopy(f) if f else {}


# ------------------------------------------------------------------ rendering for the prompt
def filter_text(f: dict[str, Any]) -> str:
    col = str(f.get("col") or "").rsplit(".", 1)[-1] if str(f.get("col") or "").count(".") == 2 else str(f.get("col") or "")
    vals = f.get("vals") or []
    op = f.get("op") or "="
    if op in ("in", "not_in") or len(vals) > 1:
        return f"{col} {'không thuộc' if op == 'not_in' else 'thuộc'} ({', '.join(map(str, vals))})"
    return f"{col}{op}{vals[0] if vals else ''}"


def constraint_text(c: dict[str, Any]) -> str:
    return "chỉ xét " + filter_text(c)


def period_text(f: dict[str, Any]) -> str:
    ps = f.get("periods") or []
    if ps:
        return " so với ".join(p.get("label", "?") for p in ps) if len(ps) > 1 else ps[0].get("label", "?")
    return "toàn bộ dữ liệu"


def frame_line(f: dict[str, Any], full: bool = True) -> str:
    what = ",".join(f.get("metrics") or []) or ("adhoc: " + (f.get("standalone") or f.get("question") or "")[:90])
    parts = [f"#{f['turn']} {what}", period_text(f)]
    if f.get("filters"):
        parts.append("; ".join(filter_text(x) for x in f["filters"]))
    if f.get("dim"):
        parts.append(f"theo {f['dim']}")
    if f.get("sort") or f.get("limit"):
        parts.append(f"{f.get('sort') or 'desc'} top {f.get('limit') or ''}".strip()
                     + (f" bỏ {f['offset']}" if f.get("offset") else ""))
    if f.get("threshold"):
        t = f["threshold"]
        parts.append(f"ngưỡng {t.get('op')} {t.get('value')}{'%' if t.get('pct') else ''}")
    line = " | ".join(parts)
    res = f.get("result") or {}
    if full and res:
        keys = res.get("keys") or []
        if keys:
            line += " → " + ", ".join(f"{i + 1}.{k}" for i, k in enumerate(keys[:8])) + (" …" if res.get("row_count", 0) > 8 else "")
        elif res.get("row_count") is not None:
            line += f" → {res['row_count']} dòng"
    if full and f.get("kind") == "text":
        line += " (trả lời bằng chữ)"
    return line


def render(state: dict[str, Any]) -> list[tuple[str, str]]:
    """Prompt sections (name, text): frames (newest last), constraints, pending. Old frames are one short line each."""
    frames = sorted((state.get("frames") or {}).values(), key=lambda f: int(f["turn"]))
    out: list[tuple[str, str]] = []
    if frames:
        old, recent = frames[:-FULL], frames[-FULL:]
        lines = [frame_line(f, full=False) for f in old] + [frame_line(f) for f in recent]
        act = state.get("active")
        if act is not None:
            lines.append(f"(lượt đang bàn: #{act})")
        out.append(("state", "\n".join(lines)))
    if state.get("constraints"):
        out.append(("constraints", "\n".join(f"- {constraint_text(c)} (từ lượt #{c.get('since')})" for c in state["constraints"])))
    p = state.get("pending")
    if p:
        opts = "; ".join(f"{o['id']}: {o['label']}" for o in p.get("options") or [])
        pf = p.get("partial_frame") or {}
        out.append(("pending", f"Lượt #{p.get('turn')} đã hỏi lại ({p.get('about')}): {p.get('text', '')[:300]}"
                               + (f"\nLựa chọn: {opts}" if opts else "")
                               + (f"\nKhung đang chờ: {frame_line({**pf, 'turn': p.get('turn')}, full=False)}" if pf else "")))
    return out
