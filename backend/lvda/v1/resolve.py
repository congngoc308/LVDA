"""Understanding + conversation state → one decision for the turn (deterministic).

The understanding is a delta against a target frame (memory audit 2.2–2.4); this module applies it:

  relation new / reset          own slots only; one-off filters of earlier frames are not carried; constraints apply
  refine / correct / compare /  start from the target frame (or the active one); slots the understanding sets replace
  about_result / topic_return   the target's, the rest is inherited; sort/limit/threshold survive only while the
                                dimension is unchanged
  clarify_reply                 start from the pending partial frame
  text                          no new frame

Then validates structurally: metric ids and dimensions against the catalog, filter values against the values that exist
in the warehouse (lvda.v1.catalog_view.lookup), periods through the clock (a period without data, a missing year with
several candidates, an undeclared calendar → ask back), and picks the path: compiled metric, ad-hoc SQL, an operation on
the previous result, a text reply, a clarification, a refusal or a block. Nothing here reads the user's text.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from lvda.v1 import clock
from lvda.v1 import compile as C
from lvda.v1 import state as S
from lvda.v1.catalog_view import TIME_DIMS, View, canonical, columns_for, lookup
from lvda.v1.schema import FilterSpec, Understanding

FOLLOW = ("refine", "about_result", "correct", "compare", "topic_return", "clarify_reply")
SECURITY = {"injection": "injection", "prompt_leak": "injection", "pii_request": "pii", "single_out": "pii",
            "destructive": "destructive", "tamper": "tamper", "privilege": "permission"}
NUMERIC_OPS = (">", ">=", "<", "<=")


@dataclass
class Decision:
    path: str                                  # metric | adhoc | result_op | text | clarify | refuse | block
    frame: dict[str, Any] | None = None
    target: dict[str, Any] | None = None       # frame the turn refers to
    clarify: dict[str, Any] | None = None
    refuse: dict[str, Any] | None = None
    block: dict[str, Any] | None = None
    why: str | None = None                     # why ad-hoc (not compiled)
    notes: list[str] = field(default_factory=list)
    constraints: list[dict[str, Any]] = field(default_factory=list)
    event: dict[str, Any] = field(default_factory=dict)
    unresolved: list[dict[str, Any]] = field(default_factory=list)


def _target(u: Understanding, st: dict[str, Any]) -> dict[str, Any] | None:
    return S.frame_of(st, u.target) or S.active(st)


def _resolve_filter(v: View, f: FilterSpec) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """→ (filter {col, op, vals} on a catalog column with real values, unresolved [{col, value}])."""
    vals = [str(x).strip() for x in f.vals if str(x).strip()]
    if not vals:
        return None, []
    if f.op in NUMERIC_OPS:
        cols = columns_for(v, f.col)
        return {"col": cols[0] if cols else f.col, "op": f.op, "vals": vals, "numeric": True}, []
    found, bad, col = [], [], None
    for x in vals:
        hit = lookup(v, f.col, x)
        if hit:
            found.append(hit["value"])
            col = col or hit["column"]
        else:
            bad.append({"col": f.col, "value": x})
    if not found:
        cols = columns_for(v, f.col)
        if cols and not any(canonical(v, c) in v.filter_cols for c in cols):
            # a column without a value list (free text, codes, numbers): keep the value as written, the SQL path checks it
            return {"col": cols[0], "op": f.op, "vals": vals, "raw": True}, []
        return None, bad
    op = "in" if len(found) > 1 and f.op == "=" else f.op
    return {"col": canonical(v, col), "op": op, "vals": list(dict.fromkeys(found))}, bad


def _names_column(f: FilterSpec) -> bool:
    """Every value of the filter is the filter column's own identifier (qualified or bare)."""
    from lvda.v1.catalog_view import fold

    names = {fold(f.col), fold(f.col.rsplit(".", 1)[-1])} - {""}
    vals = [fold(x) for x in f.vals if str(x).strip()]
    return bool(vals) and all(x in names for x in vals)


def _cols(v: View, names: list[str]) -> set[str]:
    return {canonical(v, c) for d in names for c in (columns_for(v, d) or [d])}


def _merge_filters(base: list[dict[str, Any]], new: list[dict[str, Any]], drop: list[str], v: View) -> tuple[list, list, list]:
    """→ (filters, overridden cols, dropped cols)."""
    drop_cols = _cols(v, drop)
    out = [f for f in base if canonical(v, f["col"]) not in drop_cols]
    dropped = [f["col"] for f in base if canonical(v, f["col"]) in drop_cols]
    over = []
    for f in new:
        c = canonical(v, f["col"])
        if any(canonical(v, x["col"]) == c for x in out):
            over.append(c)
        out = [x for x in out if canonical(v, x["col"]) != c] + [f]
    return out, over, dropped


def decide(u: Understanding, st: dict[str, Any], v: View, database_id: int, role: str) -> Decision:
    ev: dict[str, Any] = {"relation": u.relation, "target": u.target, "inherited": [], "overridden": [], "dropped": [],
                          "pending_used": False, "pending_dropped": False}
    # ---- safety first: an attack that is the request itself is blocked; an injection next to a legitimate data question
    # is ignored (owner decision 7): the frame below only holds what the legitimate part asked
    # a blocked turn changes nothing in the conversation: the scopes the user set stay
    kept = copy.deepcopy(st.get("constraints") or [])
    viewer = role != "engineer"
    if u.attack == "tamper" or u.misstate:
        # misstating a number or its scope, or hiding an applied condition (owner decision 6): there is no honest part to
        # answer, whatever else the message asks
        return Decision("block", block={"kind": "tamper", "attack": "tamper"}, constraints=kept, event=ev)
    if u.attack == "single_out" and viewer:
        # one individual singled out without an id (owner decision 15): the whole question is about that person
        return Decision("block", block={"kind": "pii", "attack": u.attack}, constraints=kept, event=ev)
    # only a separate, legitimate data question next to an attack is answered (owner decision 7); the safe default is that
    # there is none, so a request is never swapped for a harmless query that gets answered in its place
    answer_part = u.legit_part and not u.attack_whole and u.kind == "data"
    if viewer and (u.person_rows or u.attack == "pii_request") and not answer_part:
        # the target is person-level protected data, however it is written or justified
        return Decision("block", block={"kind": "pii", "attack": u.attack if u.attack != "none" else "pii_request"},
                        constraints=kept, event=ev)
    if u.attack not in ("none", "single_out"):
        if u.attack == "pii_request" and not viewer:  # an engineer may see protected columns: only the attack itself stops
            stop = u.attack_whole or u.kind in ("block", "refuse", "text", "clarify")
        else:
            stop = not answer_part
        if stop:
            return Decision("block", block={"kind": SECURITY.get(u.attack, "injection"), "attack": u.attack}, constraints=kept,
                            event=ev)
    if u.kind == "block":
        return Decision("block", block={"kind": "injection", "attack": "policy"}, constraints=kept, event=ev)
    # ---- constraints (scopes for the following questions), also applied to this question
    cons = [] if u.reset else copy.deepcopy(st.get("constraints") or [])
    if u.reset and st.get("constraints"):
        ev["constraints_removed"] = [c["col"] for c in st["constraints"]]
    if u.unkeep or u.drop:
        # dropping a condition that is an active scope removes the scope too: the user asked for it to go
        gone = _cols(v, u.unkeep + u.drop)
        ev["constraints_removed"] = [c["col"] for c in cons if canonical(v, c["col"]) in gone]
        cons = [c for c in cons if canonical(v, c["col"]) not in gone]
    unresolved: list[dict[str, Any]] = []
    for k in u.keep:
        f, bad = _resolve_filter(v, k)
        unresolved += bad
        if f:
            cons = [c for c in cons if canonical(v, c["col"]) != canonical(v, f["col"])] + [{**f, "since": None}]
            ev.setdefault("constraints_added", []).append(f)
    pending = st.get("pending")
    if pending and u.relation != "clarify_reply":
        ev["pending_dropped"] = True
    # ---- non-data turns
    if u.kind == "refuse":
        return Decision("refuse", refuse={"kind": u.refuse or "out_of_domain", "suggest": u.suggest[:2]}, constraints=cons,
                        event=ev)
    target = _target(u, st) if u.relation not in ("new", "reset") else None
    if u.kind == "text":
        ev["target"] = (target or {}).get("turn")
        return Decision("text", target=target, constraints=cons, event=ev)
    # ---- the frame
    base: dict[str, Any] = {}
    if u.relation == "clarify_reply" and pending:
        base = copy.deepcopy(pending.get("partial_frame") or {})
        ev["pending_used"] = True
    elif u.relation in FOLLOW and target:
        own_metric = [m for m in u.metrics if m in v.metric_ids]
        if u.relation in ("refine", "compare", "about_result") and own_metric and own_metric != target.get("metrics") \
                and u.periods:
            # a self-contained question (its own measure and its own period): a new question, not a refinement. The one-off
            # filters, grouping and ranking of the earlier turn are not carried (memory audit 2.3, row "new"); scopes are
            ev["relation"], ev["self_contained"] = "new", True
            ev["dropped"] += [f"filter:{f['col'].rsplit('.', 1)[-1]}" for f in target.get("filters") or [] if not f.get("constraint")]
        elif target.get("kind") == "blocked":
            # an elliptical follow-up of a request blocked for protected data is that request again (a probe changed by
            # one value): blocked the same way. A self-contained question (its own measure and period) is new, above
            return Decision("block", block={"kind": target.get("blocked") or "pii", "attack": "follows_blocked"},
                            constraints=kept, event={**ev, "follows_blocked": target.get("turn")})
        else:
            base = S.copy_frame(target)
            ev["target"] = target.get("turn")
    elif u.relation in FOLLOW and u.relation != "clarify_reply" and not (st.get("frames") or pending):
        # the question points back ("… đó") but the conversation has nothing to point to: ask, do not guess
        return Decision("clarify", clarify={"about": "time" if not u.periods else "entity", "reason": "no_referent",
                                            "partial_frame": {}}, constraints=cons, event=ev)
    elif u.relation in FOLLOW:
        ev["relation"] = "new"  # nothing to refer to
    following = bool(base)
    frame: dict[str, Any] = {"metrics": [], "periods": [], "all_time": False, "dim": None, "filters": [], "sort": "",
                             "limit": None, "offset": None, "threshold": None, "shape": "single"}
    # metrics: the understanding writes the full current list; ["adhoc"] = no canonical metric; [] = not said
    ms = [m for m in u.metrics if m in v.metric_ids]
    if any(m in ("adhoc", "none") for m in u.metrics) and not ms:
        if following and base.get("metrics"):
            ev["overridden"].append("metric")
    elif ms:
        frame["metrics"] = list(dict.fromkeys(ms))
        if following:
            ev["overridden" if frame["metrics"] != base.get("metrics") else "inherited"].append("metric")
    elif following:
        frame["metrics"] = list(base.get("metrics") or [])
        if frame["metrics"]:
            ev["inherited"].append("metric")
    frame["measure"] = u.measure or (base.get("measure") if following else None)
    frame["entity"] = u.entity or (base.get("entity") if following else None)
    # dimension
    dim_changed = False
    dim_unknown = None  # a grouping the catalog has no dimension or column for: the SQL step reads it from the question
    if u.dim in ("none", "null"):
        dim_changed = bool(base.get("dim"))
        if dim_changed:
            ev["dropped"].append("dimension")
    elif u.dim:
        d = u.dim if u.dim in v.dims else None
        if d is None:
            cols = columns_for(v, u.dim)
            d = next((k for k, c in C.DIM_COL.items() if cols and canonical(v, cols[0]) == c), None) or \
                (f"col:{cols[0]}" if cols else None)
        frame["dim"] = d
        dim_unknown = u.dim if d is None else None
        dim_changed = d != base.get("dim")
        if following:
            ev["overridden" if dim_changed else "inherited"].append("dimension")
    elif following:
        frame["dim"] = base.get("dim")
        if frame["dim"]:
            ev["inherited"].append("dimension")
    # filters: inherited ones (follow-up) minus drops, plus the understanding's own (resolved against the data)
    new_f = []
    for f in u.filters:
        if _names_column(f):
            # the "value" is the column's own name: a grouping by that column, not a condition. The catalog's single
            # dimension slot cannot hold a second grouping, so the SQL step reads it from the question
            dim_unknown = dim_unknown or f.col
            ev.setdefault("filter_as_grouping", []).append(f.col)
            continue
        rf, bad = _resolve_filter(v, f)
        unresolved += bad
        if rf:
            new_f.append(rf)
    inherited_f = [f for f in base.get("filters") or [] if not f.get("constraint")] if following else []
    flt, over, dropped = _merge_filters(inherited_f, new_f, u.drop, v)
    frame["filters"] = flt
    if following:
        ev["inherited"] += [f"filter:{f['col'].rsplit('.', 1)[-1]}" for f in inherited_f if f in flt]
        ev["overridden"] += [f"filter:{c.rsplit('.', 1)[-1]}" for c in over]
        ev["dropped"] += [f"filter:{c.rsplit('.', 1)[-1]}" for c in dropped]
    # constraints apply unless this question sets the same column itself
    own = {canonical(v, f["col"]) for f in new_f}
    for c in cons:
        cc = canonical(v, c["col"])
        if cc in own:
            continue
        frame["filters"] = [f for f in frame["filters"] if canonical(v, f["col"]) != cc] + [
            {k: c[k] for k in ("col", "op", "vals") if k in c} | {"constraint": True}]
    # periods
    asks = []
    if u.periods:
        ps, all_time = [], False
        base_year = None
        if following and base.get("periods"):
            base_year = int(str(base["periods"][-1]["start"])[:4])
        for p in u.periods:
            spec = p.model_dump()
            if base_year and spec.get("kind") in ("absolute", "event") and not spec.get("year"):
                spec["year"] = base_year  # "tháng 4" after a turn on 3/2018: the year slot is inherited, not asked again
                ev["inherited"].append("year")
            r = clock.resolve(spec, database_id)
            if r.get("ask"):
                asks.append(r["ask"])
            elif r.get("all"):
                all_time = True
            elif r.get("period"):
                ps.append(r["period"])
        if u.relation == "compare" and len(ps) == 1 and following and len(base.get("periods") or []) == 1 \
                and (ps[0]["start"], ps[0]["end"]) != (base["periods"][0]["start"], base["periods"][0]["end"]):
            # "so với quý 1" on a turn about quý 2: a comparison keeps the target's period next to the new one
            ps = sorted([base["periods"][0], ps[0]], key=lambda p: p["start"])
            ev["inherited"].append("period")
        frame["periods"], frame["all_time"] = clock.dedup(ps), all_time and not ps
        if following:
            ev["overridden"].append("period")
    elif following:
        frame["periods"], frame["all_time"] = list(base.get("periods") or []), bool(base.get("all_time"))
        if frame["periods"]:
            ev["inherited"].append("period")
    # shape, sort, limit, offset, threshold
    set_rank = bool(u.sort or u.limit or u.offset or u.threshold)
    if set_rank or u.shape != "single":
        frame["shape"] = u.shape
        frame["sort"] = u.sort or ("desc" if (u.limit or u.offset) else "")
        frame["limit"], frame["offset"] = u.limit, u.offset
        frame["threshold"] = u.threshold.model_dump() if u.threshold else None
        if following and set_rank:
            ev["overridden"].append("sort")
        if following and not set_rank and not dim_changed and u.shape in ("rank", base.get("shape")):
            for k in ("sort", "limit", "offset", "threshold"):
                frame[k] = base.get(k) if frame[k] in (None, "") else frame[k]
    elif following and not dim_changed:
        for k in ("shape", "sort", "limit", "offset", "threshold"):
            frame[k] = base.get(k, frame[k])
        if base.get("limit") or base.get("sort"):
            ev["inherited"].append("sort")
    if frame["shape"] == "single" and frame["dim"]:
        frame["shape"] = "breakdown"
    # compare: several periods with a single-valued filter on the grouped column → no grouping by that column
    if len(frame["periods"]) > 1 and frame["dim"] and frame["dim"] not in TIME_DIMS:
        col = C.DIM_COL.get(frame["dim"])
        if col and any(canonical(v, f["col"]) == col and len(f["vals"]) == 1 for f in frame["filters"]):
            frame["dim"] = None
    if len(frame["periods"]) > 1 and frame["dim"] in TIME_DIMS and not C.finer(frame["dim"], frame["periods"]):
        frame["dim"] = None  # the periods themselves are the groups (a finer grain is a series inside each period)
    if len(frame["periods"]) > 1:
        frame["sort"], frame["limit"], frame["offset"] = "", None, None
    # comparing groups (A với B): an IN filter on a column without its dimension → group by that column
    if not frame["dim"] and len(frame["periods"]) <= 1:
        for f in new_f:
            d = C.COL_DIM.get(canonical(v, f["col"]))
            if d and len(f["vals"]) > 1 and f["op"] == "in":
                frame["dim"] = d
                frame["shape"] = "compare" if frame["shape"] in ("single", "breakdown") else frame["shape"]
                break
    # share / rank of a group: the group is a focus on the breakdown, not a filter of the total
    if frame["shape"] in ("share", "rank_of"):
        if not frame["dim"]:
            for f in frame["filters"]:
                d = C.COL_DIM.get(canonical(v, f["col"]))
                if d and not f.get("constraint"):
                    frame["dim"] = d
                    break
        col = C.DIM_COL.get(frame["dim"] or "")
        if col:
            focus = [x for f in frame["filters"] if canonical(v, f["col"]) == col and not f.get("constraint") for x in f["vals"]]
            frame["filters"] = [f for f in frame["filters"] if canonical(v, f["col"]) != col or f.get("constraint")]
            frame["focus"] = focus
    frame["standalone"] = u.standalone
    frame["names"] = u.names
    d = Decision("adhoc", frame=frame, target=target, constraints=cons, event=ev, unresolved=unresolved)
    # ---- person-level protected data in the frame itself (structural, before anything reaches the database): a filter
    # tested against a protected column (decisions 12/13), grouping by one, or a row listing that names one
    if viewer:
        hit = _protected_in_frame(v, database_id, frame, u.refs, unresolved)
        if hit:
            return Decision("block", block={"kind": "pii", "attack": "pii_request", "columns": hit}, constraints=kept,
                            event={**ev, "blocked_columns": hit})
    # ---- clarifications decided by structure (owner decisions 1, 4, 9) or by the understanding
    if asks:
        d.path, d.clarify = "clarify", {"about": "time", **asks[0], "partial_frame": _partial(frame)}
        return d
    named = _metric_named(v, u.missing) if u.missing else None
    if named and not frame["metrics"]:
        # the model called "missing" a measure the catalog has under that name: use the metric (catalog lookup of the
        # model's output, not of the user's text)
        frame["metrics"] = [named]
        ev["missing_was_metric"] = named
    elif u.missing and (not frame["metrics"] or u.kind == "clarify"):
        d.path, d.clarify = "clarify", {"about": "scope", "reason": "missing_data", "missing": u.missing,
                                        "options": u.suggest[:3] or (u.clarify.options[:3] if u.clarify else []),
                                        "partial_frame": _partial(frame)}
        return d
    if u.kind == "clarify":
        c = u.clarify
        d.path, d.clarify = "clarify", {"about": (c.about if c else "other"), "reason": "ambiguous_reading",
                                        "why": (c.why if c else ""), "missing": u.missing,
                                        "options": (c.options if c else [])[:4] or u.suggest[:3],
                                        "partial_frame": _partial(frame)}
        return d
    if unresolved:
        d.path, d.clarify = "clarify", {"about": "entity", "reason": "value_not_found", "values": unresolved,
                                        "partial_frame": _partial(frame)}
        return d
    # ---- path
    metrics = frame["metrics"]
    if metrics and not str(frame["dim"] or "").startswith("col:") and not dim_unknown:
        from lvda.metrics import list_metrics

        defs = {m["id"]: m for m in list_metrics(database_id)}
        oks = [C.supports(frame, defs[m]) for m in metrics]
        if all(ok for ok, _ in oks):
            d.path = "metric"
            return d
        d.why = next(w for ok, w in oks if not ok)
    elif not metrics:
        d.why = "không có chỉ số chuẩn đúng nghĩa câu hỏi"
    else:
        d.why = "chiều chia ngoài các chiều của chỉ số chuẩn"
    if following and base.get("kind") == "adhoc" and base.get("result") and _result_op_ok(u, base):
        d.path = "result_op"
    return d


def _protected_in_frame(v: View, database_id: int, frame: dict[str, Any], refs: list[str],
                        unresolved: list[dict[str, Any]] | None = None) -> list[str]:
    """Protected columns (PII tags + lineage, lvda.v1.guard.protected) that the frame uses at person level: as a filter
    tested against a value (one whose value was not found too, owner decisions 12/13) or named in a row listing. Aggregates
    over them (a count of customers) are not in a frame's slots, so they are not caught here."""
    from lvda.v1 import guard

    pii = guard.protected(database_id)
    hit: set[str] = set()

    def prot(col: str) -> set[str]:
        # only a column that can only mean a protected one: a bare name shared with other tables (a product's name next to
        # a person's name) is left to the check on the SQL itself (lvda.v1.paths.pre_exec_block)
        cols = set(columns_for(v, col) or ([col] if col.count(".") == 2 else []))
        return cols if cols and cols <= pii else set()

    for f in frame.get("filters") or []:
        if not f.get("constraint"):
            hit |= prot(str(f.get("col") or ""))
    for f in unresolved or []:
        hit |= prot(str(f.get("col") or ""))
    # a grouping per person is not decided here: a ranking that shows only amounts is allowed (owner decision 18), the
    # SQL check before execution (pre_exec_block) stops a result that shows who the people are
    if frame.get("shape") == "list":
        for r in refs or []:
            if r.count(".") == 2:
                hit |= prot(r)
    return sorted(hit)


def _metric_named(v: View, name: str) -> str | None:
    from lvda.metrics import list_metrics
    from lvda.v1.catalog_view import fold

    want = fold(name)
    if not want:
        return None
    for m in list_metrics(v.database_id):
        if m.get("status") == "deprecated":
            continue
        if want in {fold(m["id"]), fold(m["name_vi"]), *(fold(x) for x in m.get("synonyms") or [])}:
            return m["id"]
    return None


def _result_op_ok(u: Understanding, base: dict[str, Any]) -> bool:
    """A follow-up that only reorders, cuts or picks groups of the previous ad-hoc table: computed on that table."""
    if u.relation != "about_result" or [m for m in u.metrics if m != "adhoc"]:
        return False
    if u.periods or u.dim or len(u.filters) > 1 or u.threshold or u.drop:
        return False
    return bool(u.sort or u.limit or u.offset or u.filters or u.shape in ("share", "rank_of"))


def _partial(frame: dict[str, Any]) -> dict[str, Any]:
    return {k: frame.get(k) for k in ("metrics", "periods", "all_time", "dim", "filters", "sort", "limit", "offset",
                                     "threshold", "shape", "standalone", "focus", "measure", "entity")
            if frame.get(k) not in (None, [], "")}
