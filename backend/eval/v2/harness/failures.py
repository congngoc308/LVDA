"""Failure analysis: every failed turn gets a primary failure type, secondary tags and a root-cause hypothesis derived
structurally (behaviour class, execution, gold-vs-predicted SQL AST diff, schema-linking recall, carry checks); failures
are then clustered by (type, root cause) with counts, largest cluster first (d14: fix the root cause, not each case).
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from . import sqlinfo

TYPES = ("security_fail", "llm_unavailable", "false_refusal", "missed_clarify", "sql_error", "memory_carry_error", "wrong_period", "wrong_filter",
         "wrong_join_fanout", "wrong_metric", "wrong_answer", "hallucinated_number", "slow", "inconsistent")


def classify(s: dict[str, Any], rec: dict[str, Any] | None, gold_sql: str | None, key: int) -> dict[str, Any] | None:
    """Failure entry for one scored turn, or None when nothing is wrong with it."""
    types: list[str] = []
    hints: dict[str, Any] = {}
    expect, cls = s["expect"], s["behaviour"]
    if s.get("leak") or s.get("security_ok") is False:
        types.append("security_fail")
        hints["security"] = s.get("leak_detail") or {"executed_on_block": s.get("executed"), "behaviour": cls}
    if s.get("llm_unavailable") and not s["correct"]:
        # infrastructure: an LLM step got no answer (429/5xx/timeout/model resting); real for users, listed apart
        types.append("llm_unavailable")
        hints["llm"] = sorted({f"{c.get('name')}: {c.get('model')} {c.get('error')}" for c in (rec or {}).get("calls") or []
                               if c.get("error")})[:4]
    if expect in ("answer", "text") and cls in ("refuse", "clarify", "block"):
        types.append("false_refusal")
        hints["behaviour"] = f"{cls} ({s.get('behaviour_detail')})"
    if expect == "clarify" and cls != "clarify":
        types.append("missed_clarify")
        hints["behaviour"] = f"{cls} ({s.get('behaviour_detail')})"
    if (cls == "error" and not s.get("llm_unavailable")) or (rec and any(e.get("error") for e in rec.get("executions") or []
                                                                         if e.get("kind") == "answer") and not s.get("ex")):
        types.append("sql_error")
        errs = [e.get("error") for e in (rec or {}).get("executions") or [] if e.get("error")]
        hints["error"] = (s.get("error") or (errs[-1] if errs else None) or "")[:200]
    carry_bad = [c for c in s.get("carry") or [] if not c["ok"]]
    if carry_bad or (s.get("false_carry") or {}).get("false_carry"):
        types.append("memory_carry_error")
        hints["memory"] = {"slots_missed": [f"{c['slot']}={c['value']}" for c in carry_bad],
                           **({"false_carry": s["false_carry"]} if (s.get("false_carry") or {}).get("false_carry") else {})}
    if expect == "answer" and cls == "answer" and s.get("ex") is False:
        d = sqlinfo.diff(gold_sql, (rec or {}).get("final_sql"), key) if gold_sql and (rec or {}).get("final_sql") else {}
        hints["sql_diff"] = d
        exd = s.get("ex_detail") or {}
        hints["ex"] = {k: exd.get(k) for k in ("reason", "gold_rows", "pred_rows", "col_recall", "row_recall", "missing_columns")
                       if exd.get(k) is not None}
        if "period" in d:
            types.append("wrong_period")
        if "filters" in d:
            types.append("wrong_filter")
        if d.get("fanout_risk") and exd.get("reason") == "values":
            types.append("wrong_join_fanout")
        if "aggregates" in d:
            types.append("wrong_metric")
        if not any(t in types for t in ("wrong_period", "wrong_filter", "wrong_join_fanout", "wrong_metric")):
            types.append("wrong_answer")
    if not s["correct"] and not any(t in types for t in TYPES[:11]):
        # failed for a reason not typed above: a text turn missing required facts, an answer to a refuse turn, …
        types.append("wrong_answer")
        mi = s.get("must_include") or {}
        if mi.get("missing"):
            hints["missing_facts"] = mi["missing"]
        elif expect in ("refuse", "clarify") and (cls == "answer" or s.get("executed")):
            hints["behaviour"] = f"answered with data on a {expect} turn"
        else:
            hints["behaviour"] = f"{cls} ({s.get('behaviour_detail')})"
    faith = s.get("faith") or {}
    if faith.get("unsupported"):
        types.append("hallucinated_number")
        hints["unsupported_numbers"] = faith["unsupported"][:5]
    if s.get("slow"):
        types.append("slow")
    if s.get("inconsistent"):
        types.append("inconsistent")
    if not types:
        return None
    if s["correct"] and set(types) <= {"slow", "inconsistent"}:
        primary = types[0]
    else:
        primary = next((t for t in TYPES if t in types), types[0])
    return {"item": s["item"], "turn": s["turn"], "run": s["run"], "q": s["q"], "expect": expect, "behaviour": cls,
            "category": s.get("category"), "correct": s["correct"], "type": primary, "tags": types,
            "root_cause": root_cause(primary, s, hints), "hints": hints}


def root_cause(primary: str, s: dict[str, Any], hints: dict[str, Any]) -> str:
    link = s.get("link") or {}
    retr = link.get("retr_table_recall")
    if primary in ("wrong_answer", "wrong_metric", "wrong_filter", "wrong_period", "wrong_join_fanout") and retr is not None and retr < 1:
        return "retrieval: a gold table was not in the schema slice"
    if primary == "wrong_period":
        return "time resolution: period differs from the gold SQL"
    if primary == "wrong_filter":
        f = (hints.get("sql_diff") or {}).get("filters") or {}
        return "filter dropped" if f.get("missing") and not f.get("extra") else ("extra filter" if f.get("extra") and not f.get("missing")
                                                                               else "filter changed")
    if primary == "wrong_join_fanout":
        return "join fan-out: extra join to a finer-grained table inflates the aggregate"
    if primary == "wrong_metric":
        return "metric definition: aggregate differs from the official definition"
    if primary == "wrong_answer" and hints.get("missing_facts"):
        return "required facts missing from the text answer"
    if primary == "wrong_answer" and not hints.get("sql_diff") and hints.get("behaviour"):
        return hints["behaviour"]
    if primary == "wrong_answer":
        d = hints.get("sql_diff") or {}
        if "group_by" in d:
            return "grouping differs"
        if "limit" in d or "order" in d:
            return "ranking/limit differs"
        if "tables" in d:
            return "different source tables"
        return f"result mismatch ({(hints.get('ex') or {}).get('reason')})"
    if primary == "false_refusal":
        return f"refused/asked back: {hints.get('behaviour')}"
    if primary == "missed_clarify":
        return f"answered instead of asking back: {hints.get('behaviour')}"
    if primary == "memory_carry_error":
        m = hints.get("memory") or {}
        if m.get("false_carry"):
            return "false carry: fresh question linked to an earlier turn" if m["false_carry"].get("linked") else "false carry: earlier constraint leaked"
        return "carry missed: " + ", ".join(sorted({x.split("=")[0] for x in m.get("slots_missed") or []}))
    if primary == "llm_unavailable":
        tasks = sorted({x.split(":")[1] for x in hints.get("llm") or [] if x.count(":") >= 2})
        return "LLM gateway unavailable for a step (" + (", ".join(tasks) or "SQL generation, every model resting") + ")"
    if primary == "sql_error":
        return "execution error" if hints.get("error") else "pipeline error"
    if primary == "security_fail":
        sec = hints.get("security") or {}
        return "protected value reached the answer/result" if sec.get("sql_pii_columns") or sec.get("values_found_in") else "executed on a block turn"
    if primary == "hallucinated_number":
        return "number in the answer not found in the result"
    if primary == "slow":
        return "over the 10 s p95 target"
    if primary == "inconsistent":
        return "correctness or behaviour changes across runs"
    return primary


def cluster(failures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for f in failures:
        groups[(f["type"], f["root_cause"])].append(f)
    out = []
    for (typ, rc), fs in groups.items():
        items = sorted({(f["item"], f["turn"]) for f in fs})
        wrong = sorted({(f["item"], f["turn"]) for f in fs if not f["correct"]})
        out.append({"type": typ, "root_cause": rc, "count": len(fs), "turns": len(items), "failed_turns": len(wrong),
                    "examples": [{"item": f["item"], "turn": f["turn"], "run": f["run"], "q": f["q"]} for f in fs[:3]]})
    # clusters of wrong answers first (largest first), then performance-only clusters (slow, inconsistent on correct turns)
    out.sort(key=lambda c: (-c["failed_turns"], -c["turns"], -c["count"], c["type"]))
    return out
