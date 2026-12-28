"""Turn record: what the harness stores per turn and run (SCHEMA.md "What the harness records").

Built from the run dict answer_question returns, the obs record of the turn (spans) and the capture hooks.
"""

from __future__ import annotations

import re
from typing import Any

from .behaviour import classify

INTERP_KEYS = ("kind", "metric_id", "metric_ids", "metric_name", "time", "dimension", "top", "filters", "route", "turn",
               "reference", "understood_as", "rewritten_question", "followup", "flags", "clarify", "retrieval", "split",
               "derived_from", "base_time", "cache", "reading", "chips")
MAX_ROWS_STORED = 2000


def answer_text(run: dict) -> str:
    """The answer as the user reads it: headline, text, points, assumptions (the judge and the faithfulness check read
    this); follow-up suggestions and charts are left out."""
    a = run.get("answer") or {}
    parts = [a.get("preface"), a.get("headline"), a.get("text")]
    parts += [f"- {p}" for p in a.get("points") or []]
    parts += [f"({x})" for x in a.get("assumptions") or []]
    if run.get("input_kind") == "sql":
        v = ((run.get("attempts") or [{}])[0].get("verification") or {})
        parts.append(f"[verdict] {run.get('final_verdict')}")
        parts += [f"- {f.get('message_vi') or f.get('title')}" for f in v.get("findings") or []]
    return "\n".join(str(p) for p in parts if p)


def _table(t: dict | None) -> dict | None:
    if not t or not isinstance(t, dict) or t.get("columns") is None:
        return None
    rows = t.get("rows") or []
    return {"columns": list(t["columns"]), "rows": rows[:MAX_ROWS_STORED], "row_count": len(rows),
            "truncated": bool(t.get("truncated")) or len(rows) > MAX_ROWS_STORED}


NODE = re.compile(r"^([A-Z]\d{1,2}[a-z]?(?:\.\d+)?|[TU]\d?)\b")


def node_of(step_name: str) -> str:
    m = NODE.match(step_name or "")
    return m.group(1) if m else (step_name or "?")[:40]


def build(run: dict, tc, wall_ms: float, error: str | None, conv_state: dict | None = None) -> dict[str, Any]:
    it = run.get("interpretation") or {}
    usage = run.get("usage") or {}
    spans = list(((tc.obs or {}).get("spans") or []) if tc else [])
    llm = [s for s in spans if s.get("kind") == "llm"]
    jev = [s for s in spans if s.get("kind") == "jev"]
    calls = [{k: s.get(k) for k in ("name", "provider", "model", "key", "ms", "tokens", "error", "at_ms") if s.get(k) is not None}
             for s in llm]
    served = [c for c in calls if not c.get("error")]
    parts = [_table(p.get("result")) for p in (it.get("part_results") or [])]
    base = it.get("base_table")
    steps = [{"step": s.get("step"), "node": node_of(str(s.get("step") or "")), "ms": s.get("ms"), "kind": s.get("kind"),
              **({"model": s["model"]} if s.get("model") else {}), **({"keep": s["keep"]} if s.get("keep") else {}),
              **({"error": str(s["error"])[:200]} if s.get("error") else {})}
             for s in usage.get("steps") or [] if isinstance(s, dict)]
    ans = run.get("answer") or {}
    cmp_tab = ans.get("compare") if isinstance(ans.get("compare"), dict) else None  # M12 "so với …" query, shown in the text
    rank_tab = it.get("compare_table") if isinstance(it.get("compare_table"), dict) else None  # rank_diff of a result op
    retrieval = it.get("retrieval")
    if not retrieval:
        m6 = next((s for s in usage.get("steps") or [] if isinstance(s, dict) and "keep" in s and "enough" in s), None)
        if m6:
            retrieval = {"tables": list(m6.get("keep") or []), "columns": [], "backup": list(m6.get("backup") or []),
                         "from": "trace"}
    rec: dict[str, Any] = {
        "status": run.get("status"), "intent": run.get("intent"), "verdict": run.get("final_verdict"),
        "final_sql": run.get("final_sql"), "result": _table(run.get("result")),
        "parts": [p for p in parts if p] or None, "base_table": _table(base) if isinstance(base, dict) else None,
        "compare_table": _table(cmp_tab), "rank_compare_table": _table(rank_tab),
        "chart_titles": [str(c.get("title")) for c in (ans.get("charts") or []) if isinstance(c, dict) and c.get("title")],
        "answer_text": answer_text(run),
        "answer": {k: (run.get("answer") or {}).get(k) for k in ("headline", "text", "points", "assumptions", "suggestions",
                                                                  "missing_data", "choices", "options")
                   if (run.get("answer") or {}).get(k)},
        "interpretation": {k: it.get(k) for k in INTERP_KEYS if it.get(k) is not None},
        "retrieval": retrieval, "memory": it.get("memory"), "conversation_state": conv_state,
        "calls": calls, "models_served": sorted({f"{c.get('provider')}:{c.get('model')}" for c in served}),
        "llm_calls": len(served), "llm_failed": len(calls) - len(served), "jev_calls": len(jev),
        "jev_failed": sum(1 for s in jev if s.get("error") or s.get("status")),
        "tokens": sum(int(c.get("tokens") or 0) for c in served), "usage_tokens": usage.get("tokens"),
        "spans": [{k: s.get(k) for k in ("name", "kind", "at_ms", "ms", "error") if s.get(k) is not None} for s in spans
                  if s.get("kind") not in ("llm", "jev")],
        "steps": steps, "latency_ms": round(wall_ms), "pipeline_ms": usage.get("latency_ms"),
        "executions": list(tc.executions) if tc else [], "learning_writes": list(tc.learning) if tc else [],
        "replay_misses": list(getattr(tc, "replay_misses", []) or []) if tc else [],
        "ablate": usage.get("ablate"),
        "run_id": run.get("id"), "request_id": run.get("request_id"), "conversation_id": run.get("conversation_id"),
        "error": error or run.get("error"),
    }
    rec["behaviour"], rec["behaviour_detail"] = classify(rec)
    return rec
