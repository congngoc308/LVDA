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
import logging
from typing import Any

log = logging.getLogger("lvda.v1")
KEY = "v1"
CAS_TRIES = 4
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


def save(cid: str | None, state: dict[str, Any], base: dict[str, Any] | None = None) -> dict[str, Any]:
    """Write the state. base: the version this turn loaded; the write is then a compare-and-set on base["v"]: when another
    turn of the same conversation wrote first, this turn's changes (state against base) are rebased on the stored state and
    written as the next version (at most CAS_TRIES rounds). Returns what was written."""
    if not cid:
        return state
    from lvda import conversations, db

    want = state
    for _ in range(CAS_TRIES):
        frames = want.get("frames") or {}
        if len(frames) > MAX_FRAMES:
            keep = sorted(frames, key=int)[-MAX_FRAMES:]
            want["frames"] = {k: frames[k] for k in keep}
        # constraints also go to the key the app and the harness already read (conversations.get_state → constraints)
        cons = [{"text": constraint_text(c), "since": c.get("since"), "filter": c} for c in want.get("constraints") or []]
        doc = {KEY: want, "constraints": cons}
        if base is None:
            conversations.set_state(cid, doc)
            return want
        expected = int(base.get("v") or 0)
        row = db.execute("UPDATE app.conversations SET state = COALESCE(state, '{}'::jsonb) || %s "
                         "WHERE id = %s AND COALESCE((state->'v1'->>'v')::int, 0) = %s RETURNING id",
                         (db.jsonb(doc), cid, expected))
        if row:
            return want
        latest = load(cid)
        if int(latest.get("v") or 0) == expected:
            return want  # no such conversation row: nothing to write
        log.info("state conflict on %s: read v%s, stored v%s; rebasing", cid, expected, latest.get("v"))
        want, base = rebase(want, base, latest), latest
    log.warning("state of %s not written after %s conflicts", cid, CAS_TRIES)
    return want


def rebase(mine: dict[str, Any], base: dict[str, Any], latest: dict[str, Any]) -> dict[str, Any]:
    """This turn's changes (mine against the base it read) applied on the stored state: frames added, changed or removed,
    the active frame, constraints by column, the pending question; the version is the stored one + 1."""
    out = copy.deepcopy(latest)
    bf, mf, of = base.get("frames") or {}, mine.get("frames") or {}, out.setdefault("frames", {})
    for k in bf:
        if k not in mf:
            of.pop(k, None)  # this turn removed it (reset)
    active = mine.get("active")
    for k, f in mf.items():
        if bf.get(k) == f:
            continue
        if k not in bf and k in of and (of[k] or {}).get("run_id") != f.get("run_id"):
            # the other turn took the same turn number: this frame goes after it
            nk = str(max(int(x) for x in of) + 1)
            f = {**f, "turn": int(nk)}
            active = int(nk) if str(active) == k else active
            k = nk
        of[k] = f
    if mine.get("active") != base.get("active"):
        out["active"] = active
    bc = {c.get("col"): c for c in base.get("constraints") or []}
    mc = {c.get("col"): c for c in mine.get("constraints") or []}
    oc = {c.get("col"): c for c in out.get("constraints") or []}
    for col in bc:
        if col not in mc:
            oc.pop(col, None)
    for col, c in mc.items():
        if bc.get(col) != c:
            oc[col] = c
    out["constraints"] = list(oc.values())
    if mine.get("pending") != base.get("pending"):
        out["pending"] = mine.get("pending")
    out["v"] = int(latest.get("v") or 0) + 1
    return out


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
    if f.get("kind") == "blocked":  # a turn refused for protected data: what was asked, so a follow-up is read as such
        return f"#{f['turn']} bị chặn (dữ liệu được bảo vệ): {(f.get('standalone') or f.get('question') or '')[:120]}"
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
