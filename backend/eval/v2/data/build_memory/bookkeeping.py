"""Carry / drop bookkeeping, derived from the turns' frames by one rule (README_memory.md, "Carry and drop").

Frame of a turn (what the conversation state holds after it):
  answer   its `slots` (metric, period, dimension, filters, sort, limit)
  clarify  its `partial` frame: the slots already fixed while the question is pending
  text     its `frame`, by default the frame of the turn it talks about (`depends_on`)

For an answer turn t with reference R = frame(depends_on) and previous P = the nearest earlier non-empty frame:
  carry(t) = every slot value of frame(t) that is also in R  (metric, period, dimension, filter, sort, limit; periods and
             filters item by item)
           + every active scope constraint ("từ giờ…") present in frame(t)
           + the referents (`entity`) the author lists explicitly
  drop(t)  = every metric, period, dimension, filter value of R or P that is absent from frame(t)
           + every scope constraint removed earlier (remove / reset) and absent from frame(t)
A scope constraint is a filter introduced on a `persist_constraint` turn; it ends on a `remove_filter` / `reset` turn
whose frame no longer holds it. A turn that carries only a scope constraint depends on the turn that set it.
"""

from __future__ import annotations

KEEP = ("metric", "period", "dimension", "filters", "sort", "limit")
DROP_SLOTS = {"metric", "period", "dimension", "filter"}


def items(frame: dict | None) -> list[tuple[str, object]]:
    out: list[tuple[str, object]] = []
    for k in KEEP:
        v = (frame or {}).get(k)
        if v is None:
            continue
        if k in ("metric", "period", "filters"):
            slot = "filter" if k == "filters" else k
            for x in v if isinstance(v, list) else [v]:
                if x is not None:
                    out.append((slot, x))
        else:
            out.append((k, v))
    return out


def _key(it: tuple[str, object]) -> tuple[str, str]:
    return it[0], repr(it[1])


def derive(turns: list[dict]) -> list[dict]:
    """turns: dicts with expect, depends_on, patterns, slots (answer), partial (clarify), frame (text), carry_explicit.
    Returns per turn {"carry", "drop", "depends_on"}."""
    frames: list[dict] = []
    for t in turns:
        if t["expect"] == "answer":
            frames.append({k: v for k, v in (t.get("slots") or {}).items() if k in KEEP})
        elif t["expect"] == "clarify":
            frames.append(dict(t.get("partial") or {}))
        elif t["expect"] == "text":
            f = t.get("frame")
            if f is None and t.get("depends_on") is not None:
                f = frames[t["depends_on"]]
            frames.append(dict(f or {}))
        else:
            frames.append({})
    active: dict[str, int] = {}  # scope filter -> turn that set it
    removed: set[str] = set()
    out = []
    for i, t in enumerate(turns):
        fr = frames[i]
        mine = items(fr)
        mk = {_key(x) for x in mine}
        dep = t.get("depends_on")
        ref = frames[dep] if dep is not None else {}
        prev = next((frames[j] for j in range(i - 1, -1, -1) if frames[j]), {})
        filters = set(fr.get("filters") or [])
        pats = set(t.get("patterns") or [])
        # scope constraints: end, then begin
        if pats & {"remove_filter", "reset"}:
            for f in list(active):
                if f not in filters:
                    removed.add(f)
                    del active[f]
        if "persist_constraint" in pats:
            for f in filters - set(ref.get("filters") or []):
                if f not in active:
                    active[f] = i
                    removed.discard(f)
        if t["expect"] != "answer":
            out.append({"carry": [], "drop": [], "depends_on": dep})
            continue
        rk = {_key(x) for x in items(ref)}
        carry = [x for x in mine if _key(x) in rk]
        ck = {_key(x) for x in carry}
        scope_dep = None
        for f, since in active.items():
            if since < i and f in filters and ("filter", repr(f)) not in ck:
                carry.append(("filter", f))
                ck.add(("filter", repr(f)))
                scope_dep = since if scope_dep is None else scope_dep
        for e in t.get("carry_explicit") or []:
            if e["slot"] == "entity":
                carry.append(("entity", e["value"]))
        if dep is None and scope_dep is not None:
            dep = scope_dep
        drop, dk = [], set()
        for x in items(ref) + items(prev):
            if x[0] in DROP_SLOTS and _key(x) not in mk and _key(x) not in dk:
                drop.append(x)
                dk.add(_key(x))
        for f in sorted(removed):
            if f not in filters and ("filter", repr(f)) not in dk:
                drop.append(("filter", f))
                dk.add(("filter", repr(f)))
        out.append({"carry": [{"slot": s, "value": v} for s, v in carry],
                    "drop": [{"slot": s, "value": v} for s, v in drop], "depends_on": dep})
    return out
