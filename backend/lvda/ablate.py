"""Ablation switches for the evaluation harness: turn one layer of the pipeline off at a time.

`LVDA_ABLATE` is a comma-separated list of switch names (or presets starting with "@"). It is read on every check, not
at import, so a harness can change it between requests. `override()` sets the switches for the current context only
(threads started with a copied context inherit it), for in-process A/B runs and tests.

Each switch routes to the simplest sound fallback that already exists in the code (docs/refactor/ablation.md). With the
variable unset and no override, `on()` is False everywhere and the pipeline behaves exactly as before.

Switches only turn existing code off; they never add a new way of reading the user's text. Turning JEV off makes the
steps fall back to the legacy rules that were already there for "no JEV key" (kept as is, not extended).
"""

from __future__ import annotations

import contextvars
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager

log = logging.getLogger("lvda.ablate")

ENV = "LVDA_ABLATE"

# name -> what it turns off (the fallback is documented in docs/refactor/ablation.md)
SWITCHES: dict[str, str] = {
    # before the graph and the understanding cascade
    "jev": "every JEV call (signals, reading, classify, closed-list choice, time parse)",
    "jev_cues": "the JEV signal call (lvda.rag.cues) fired at the start of the turn",
    "jev_reading": "the JEV understanding sheet U (lvda.rag.understand), prefetched or inline",
    "t1_rules": "T1 rule pre-routes: result ops, metric definition, deprecated table, correction, calendar, either",
    "t1_exemplars": "T1 BGE-M3 exemplar similarity and the exemplar+lexicon 'data' shortcut",
    "memory_llm": "the LLM call of conversation memory (reference resolution + standalone rewrite)",
    "followup_rewrite_llm": "the LLM standalone rewriter of M0.5 (slot-delta is used instead)",
    "multi_split": "splitting a question with several metrics into one question per metric",
    "time_llm": "the LLM fallback of M0 time parsing (learned phrases, then JEV, then ask back)",
    "learning": "reading and writing self-learned items (T1 exemplars in app.turn_examples, app.time_phrases)",
    "memo": "reuse of in-process DecisionPort results (JEV/LLM/cross-encoder decisions memoised per process)",
    # metric path
    "cache_semantic": "the semantic tier of M1 (vector lookup + confirm); exact and negative tiers stay",
    "metric_choice": "the M3 cross-encoder (+JEV) metric choice; only a JEV reading or a lexicon hit picks a metric",
    "rule_fix": "the AST rule fix of a red metric SQL (the red SQL runs flagged red instead)",
    "reconcile": "the M12 reference query run next to the metric SQL",
    # ad-hoc RAG path
    "domain_pick": "the M5.0b domain filter (cross-encoder over business domains)",
    "m5_parallel": "the 10 per-index parallel M5 branches (one hybrid query over all indexes instead)",
    "rerank": "the cross-encoder rerank of candidate tables in M5",
    "expand_1hop": "the 1-hop join-graph expansion of candidate tables in M5",
    "examples": "M9a/M9b verified examples and metric-definition examples in the M10 prompt",
    "steiner": "M7 Steiner join planning and fan-out/chasm hints (declared FK edges of the slice are listed instead)",
    "value_linking": "M8 linking of non-PII value mentions to columns (PII still becomes :pN parameters)",
    "corrective_retrieval": "M11.4: a 'missing table/column' verdict reloads tables (an LLM fix is used instead)",
    "widen": "M10: when the LLM says data is missing, search more tables and retry",
    "exec_rewrite": "M12 rewrites after EXPLAIN/execution (E01 coverage, E02 duplicate groups, E03 opaque ids, E04 heavy)",
    # after the answer
    "chart_llm": "the LLM chart template choice (the default template is kept)",
}

# Presets: pure on/off combinations of the switches above, for "fast path" experiments. They add no new code path.
PRESETS: dict[str, tuple[str, ...]] = {
    "@pre_graph": ("jev_cues", "multi_split", "memory_llm"),
    "@understanding": ("jev", "t1_exemplars", "time_llm", "followup_rewrite_llm"),
    "@fast_rag": ("m5_parallel", "rerank", "expand_1hop", "domain_pick", "examples"),
    "@fast_metric": ("cache_semantic", "metric_choice", "reconcile"),
    "@post": ("chart_llm",),
    "@eval_hygiene": ("learning", "memo"),
}

_override: contextvars.ContextVar[frozenset[str] | None] = contextvars.ContextVar("lvda_ablate", default=None)
_warned: set[str] = set()


def parse(raw: str | None) -> tuple[frozenset[str], list[str]]:
    """(known switch names, unknown names). Presets expand to their switches."""
    names: set[str] = set()
    unknown: list[str] = []
    for item in (raw or "").split(","):
        n = item.strip().lower()
        if not n:
            continue
        if n in PRESETS:
            names.update(PRESETS[n])
        elif n in SWITCHES:
            names.add(n)
        else:
            unknown.append(n)
    return frozenset(names), unknown


def active() -> frozenset[str]:
    """Switches in force for this request: the context override if set, else `LVDA_ABLATE` read now."""
    o = _override.get()
    if o is not None:
        return o
    raw = os.environ.get(ENV)
    if not raw:
        return frozenset()
    names, unknown = parse(raw)
    for n in unknown:
        if n not in _warned:
            _warned.add(n)
            log.warning("LVDA_ABLATE: unknown switch %r ignored (known: %s)", n, ", ".join(sorted(SWITCHES)))
    return names


def on(name: str) -> bool:
    """True when layer `name` is switched off for this request."""
    if name not in SWITCHES:
        raise KeyError(f"unknown ablation switch {name!r}")
    return name in active()


def jev_off(kind: str | None = None) -> bool:
    """JEV call of a given kind ('cues', 'reading') or any JEV call is switched off."""
    a = active()
    return "jev" in a or (kind is not None and f"jev_{kind}" in a)


@contextmanager
def override(names: str | list[str] | frozenset[str] | None) -> Iterator[frozenset[str]]:
    """Set the switches for the current context (tests, in-process harness). None clears to the env variable."""
    if names is None:
        value = None
    else:
        raw = names if isinstance(names, str) else ",".join(names)
        value, unknown = parse(raw)
        if unknown:
            raise KeyError(f"unknown ablation switch(es): {', '.join(unknown)}")
    token = _override.set(value)
    try:
        yield value if value is not None else active()
    finally:
        _override.reset(token)


def label() -> list[str] | None:
    """Sorted switch names for run metadata (usage.ablate), None when nothing is switched off."""
    a = active()
    return sorted(a) if a else None
