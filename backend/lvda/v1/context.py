"""build_context(): the only place the V1 engine assembles a prompt (d04 context engineering: Select / Compress).

Each task has a token budget per section and a fixed cut order; the manifest (section → tokens) goes into the trace and
into the per-turn memory event, so what each prompt carried is observable. Tokens are counted with the BGE-M3
tokenizer of the local models (within ±3 % of Gemini's count, memory audit), with a character estimate as fallback.

Static parts come first (instructions, the warehouse catalog) so provider-side prefix caching applies; the conversation
part and the question come last.
"""

from __future__ import annotations

import threading
from datetime import date
from typing import Any

from lvda.v1 import state as st_mod

# understanding call: instructions + schema (system) and catalog are the static prefix; the conversation part is capped
BUDGETS: dict[str, dict[str, int]] = {
    "understand": {"catalog": 1500, "state": 600, "constraints": 80, "pending": 160, "question": 400, "total": 4600},
}

_tok = None
_tok_lock = threading.Lock()


def tokens(text: str) -> int:
    global _tok
    if not text:
        return 0
    if _tok is None:
        with _tok_lock:
            if _tok is None:
                try:
                    from tokenizers import Tokenizer

                    from lvda import config

                    _tok = Tokenizer.from_file(str(config.MODELS_DIR / "bge-m3" / "tokenizer.json"))
                except Exception:  # noqa: BLE001 - no local tokenizer: estimate
                    _tok = False
    if _tok:
        return len(_tok.encode(text, add_special_tokens=False).ids)
    return max(1, len(text) // 3)


def _cut(text: str, budget: int) -> str:
    """Keep the newest lines (end of the text) within the budget; the first line kept intact when possible."""
    if tokens(text) <= budget:
        return text
    lines = text.splitlines()
    while len(lines) > 1 and tokens("\n".join(lines)) > budget:
        lines.pop(0)  # oldest frame first (memory audit 2.5 cut order)
    out = "\n".join(lines)
    while tokens(out) > budget and len(out) > 40:
        out = out[: int(len(out) * 0.85)]
    return out


def build_context(task: str, *, system: str, catalog: str, state: dict[str, Any] | None, question: str, today: date,
                  data_range: dict[str, date] | None, extra: dict[str, str] | None = None) -> tuple[str, str, dict[str, Any]]:
    """→ (system text, user text, manifest {section: tokens, cut: [...], total}). The question and the pending
    clarification are never cut; old frames are cut first."""
    b = BUDGETS[task]
    sections: list[tuple[str, str]] = []
    cut: list[str] = []
    cat = catalog
    if tokens(cat) > b["catalog"]:
        cat, _ = _cut(cat, b["catalog"]), cut.append("catalog")
    sections.append(("catalog", cat))
    rng = f"{data_range['start'].isoformat()} → {data_range['end'].isoformat()}" if data_range else "không rõ"
    sections.append(("today", today.isoformat()))
    sections.append(("data_range", rng))
    for name, text in st_mod.render(state or {}):
        lim = b.get(name, 400)
        if name != "pending" and tokens(text) > lim:
            text = _cut(text, lim)
            cut.append(name)
        sections.append((name, text))
    for name, text in (extra or {}).items():
        sections.append((name, text))
    q = question.strip()
    if tokens(q) > b["question"]:
        q = q[:1500]
        cut.append("question")
    sections.append(("question", q))
    user = "\n".join(f"<{n}>\n{t}\n</{n}>" for n, t in sections if t)
    manifest: dict[str, Any] = {"system": tokens(system)}
    for n, t in sections:
        manifest[n] = tokens(t)
    manifest["total"] = manifest["system"] + sum(v for k, v in manifest.items() if k != "system")
    manifest["budget"] = b["total"]
    if cut:
        manifest["cut"] = cut
    return system, user, manifest
