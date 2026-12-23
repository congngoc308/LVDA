# Conversation memory and prompt context: audit and lean design (23/12/2026)

Author: eval-memory agent. Scope: how LVDA carries state from one turn to the next, what each LLM/JEV call on a turn's
path receives, what goes wrong in real use on Olist (database 1), and the design proposed for the lean pipeline.
The dataset that measures all of this is `backend/eval/v2/data/memory_{dev,test}.jsonl`
(see `backend/eval/v2/data/README_memory.md`).

How the numbers were obtained:

- Code read in this worktree (`eval-v2` @ 804d019): `rag/memory.py`, `rag/turn.py`, `rag/m0.py`, `rag/multi.py`,
  `rag/understand.py`, `rag/cues.py`, `rag/graph.py` (T1, M0, M14, `ask`, `_to_run`), `agent/pipeline.py`,
  `conversations.py`, `rag/generate.py` (`_previous_turn`), `api/workspace.py`, frontend `Workbench.tsx`, `AnswerCard.tsx`.
- Real traffic: `D:/CODE/LVDA/backend/logs/trace.jsonl` (137 turns, 16–21/12) joined to `app.qa_runs` by `request_id`;
  only the **73 turns that belong to database 1** are used (28 dwhtest, 10 neondb and 26 unattributed turns excluded).
  `app.qa_runs` / `app.conversations` for database 1 only: 935 runs, 518 conversations.
- Prompt sizes: **rebuilt offline** with the real prompt-building code (`memory._ask_llm`, `cues._questions`,
  `understand.plan_questions`, …) behind a fake gateway that captures the messages without calling any model, on real
  conversations read from `app.qa_runs`. Tokens counted with the local BGE-M3 (XLM-R SentencePiece) tokenizer. Calibration:
  on 7 `resolve_reference` turns whose Gemini usage is in the trace, the rebuilt prompt's count is within ±3 % of
  Gemini's measured input+output tokens (ratio 0.97–1.01), so the counts below can be read as Gemini tokens.
  Where a step logs its own tokens (`qa_runs.usage.steps`), the measured value is given.
- Failures: hand-labelled from the 49 distinct multi-turn question sequences of database 1 (265 multi-turn
  conversations; most are repeats of the old dev eval).

## 1. Current design

### 1.1 Where conversation state lives

| Store | Written by | Read by | Content |
|---|---|---|---|
| `app.qa_runs` rows (`conversation_id`, `turn_no`, `interpretation`, `answer`, `result`, `final_sql`) | `pipeline._persist` | `memory.cards()` every turn (one query, first 40 result rows) | everything; the "card" of a turn is rebuilt from it each time |
| `qa_runs.interpretation.memory` (graph `turn_memory`) | graph node M14 | `graph.ask` → `memory.memory_of(ctx_run)` → `m0.resolve_followup` | slots of that turn: question, metric_id/name, time, dimension, filters, top, intent, focus |
| `qa_runs.interpretation.reference` | `memory.reference_note` | UI ("Trả lời cho lượt N", constraint chips) | relation, target run, confidence, source, constraints |
| `app.conversations.state.analysis` ("phiếu phân tích") | `memory.save_analysis` after each answered turn | `memory._context_text` (LLM prompt) | metric, tables (sqlglot), time + origin, dimension, filters, assumptions, result shape |
| `app.conversations.state.constraints` | `conversations.update_constraints` (LLM `constraints_add/drop`, UI ✕) | `memory._resolve`, prompt | free-text scopes ("chỉ xét bang SP") |
| `app.conversations.summary` | `memory.maybe_compact` (background thread, LLM) | prompt | ≤150-word summary of turns older than the last 6 |
| contextvars in `cues` / `understand` | `cues.begin/prefetch`, `understand.prefetch` | T1, M0, M2–M13 | JEV readings of the question **against the last turn** |
| LangGraph state | graph | graph only | per turn, compiled **without a checkpointer** (`get_graph` → `build_graph(None)`): nothing persists across turns |

There are four structured copies of "what the conversation is about" (card, `interpretation.memory`, `analysis`,
`constraints`) plus a free-text one (summary), and no single one is authoritative.

### 1.2 Life of a follow-up turn

```
POST /db/1/ask {question, conversation_id, target_run_id?}            (frontend: "Hỏi tiếp" sends target_run_id)
  pipeline._answer
   ├─ memory.cards(cid)                       1 DB read, all turns → cards (question, slots, SQL 400 ch, 3 head rows, answer 300 ch)
   ├─ _start_parallel                         background: JEV cues on (question, LAST turn)  ~2.2k tok
   │                                          background: U reading on typed question        ~10.7k tok (prefetch asks every field)
   ├─ _reference
   │    ├─ target_run_id/context_run_id → relation=refine, conf 1.0, NO standalone (skips the LLM)
   │    └─ memory.resolve
   │         ├─ no previous turn → _first_turn: waits for JEV "scope"; LLM only if scope=true
   │         ├─ JEV relation=new & no constraints & scope=false → new (0 LLM)
   │         ├─ 1 previous turn & JEV says follow-up & metric → "single" (0 LLM, no standalone)
   │         ├─ why/challenge/meta & clear top candidate → "jev" (0 LLM)
   │         └─ else LLM resolve_reference (fast tier, 1 call, hedged to the next model after LLM_HEDGE_S)
   │              in: rules + labels + summary + constraints + analysis + 6 recent lines + 4 scored candidates + question
   │              out: target, relation, confidence, standalone (free text), turn_label, time keep/change, constraints ±
   ├─ choices? → ask back with turn buttons (clarify_reference)
   ├─ meta → memory.meta_answer (LLM) → maybe re-run
   ├─ standalone → run the rewritten sentence as a NEW question (ctx=None, basis_run=target) and re-prefetch U on it
   ├─ multi.split (needs m0.analyze; inherits context only if the question has no time)
   └─ graph.ask(ctx_run = target)
        ├─ cues.begin(prev = target)  → second JEV cues read when target ≠ last turn
        ├─ T1: guards / result_op / def / correction regex (turn.correction splices strings) / classify (JEV/LLM, prev text)
        ├─ M0.5 m0.resolve_followup(turn_memory of target)
        │      standalone given → use it;  else JEV relation or regex (SWAP, FOLLOWUP_START, COMPLEX) on the user text
        │      → slot-delta string concat  or  LLM rewrite_followup
        ├─ M0 _basis_period: keep/replace the period from the target (time_change from the resolver)
        ├─ M1 cache keyed on canonical(rewritten text)
        ├─ M2–M13 (M10 prompt gets "Câu trước + SQL câu trước" ≤1,500 ch when basis exists)
        └─ M14 writes turn_memory → interpretation.memory
   save_analysis → conversations.state.analysis;  maybe_compact (thread) → conversations.summary
```

### 1.3 Context received by each model call on the path of a turn

| Call | When | Conversation context it receives | Size (tokens) |
|---|---|---|---|
| JEV `cues` (relation, about, ask, kind, task, 6 flags) | every NL turn, background | typed question + **last** turn's question and answer (300 ch) | 2,240 with a previous turn (11 questions), 1,693 first turn (rebuilt) |
| JEV U reading (`understand.read`, prefetch with `need_label`, `kind=None`) | every NL turn, background; **again** on the standalone when the resolver rewrote the question | question + last turn (300 ch) + options: metrics (714), candidate tables (≈830), columns (≈700), domains, **concept values (≈5,770)**, engineer fields | ≈10,700 rebuilt; measured over 459 runs: p50 3,330, p90 5,756, max 14,501 |
| LLM `resolve_reference` | follow-up when the JEV gate is not sure | system 58 + JSON schema 625 + rules 1,006 + labels 331 (**2,028 fixed**), context text 61→537, candidates 296→2,071 (107–406 each: SQL 400 ch, 3 head rows, answer 300 ch), question | 2,268 (turn 2) → 3,924 (turn 7), ≈ +330 per turn; measured p50 2,907, max 3,904 |
| LLM `rewrite_followup` (M0 fallback) | no standalone and the regex marks the follow-up "complex" | target's question, metric, time, dimension, filters | ≈300 |
| LLM `classify` (T1) | JEV and exemplars unsure | question + last turn question and answer (300 ch) | measured p50 644 |
| LLM `parse_time` | time phrase not parsed by rules | question only (no conversation) | measured p50 1,546 |
| LLM M10 generate / fix | ad-hoc SQL path | schema slice, exemplars, + previous question and SQL (≤1,500 ch) when basis exists | measured p50 1,729 (fix 3,636); basis block ≈230 |
| LLM `meta_answer` | user challenges an earlier answer | the targeted turns' question, answer, SQL, head rows | ≈1,330 |
| LLM `compact_conversation` | background, only if old turns > 5,000 ch or ≥ 12 | lines of old turns + constraints | ≈810 for 7 turns |
| LLM explain / why / chat replies | text turns | target run's SQL, definition, result facts | measured 857 / 1,017 / 463 |

### 1.4 What real traffic shows (database 1)

Latency, 73 traced turns (16–21/12):

| | n | p50 | p90 | max |
|---|---|---|---|---|
| first turns, end to end | 47 | 1.3 s | 9.4 s | 22.0 s |
| **follow-up turns**, end to end | 26 | **3.8 s** | **15.7 s** | 19.2 s |
| `memory.resolve` (all) | 56 | 0.8 s | 4.3 s | 13.9 s |
| `memory.resolve`, source=llm | 16 | 3.0 s | 8.1 s | 13.9 s |
| `memory.resolve`, source=rule (first turn waiting for JEV `scope`) | 30 | 0 s | 1.4 s | 4.4 s |
| `llm:resolve_reference` | 18 | 2.2 s | 6.1 s | 13.0 s |

`memory.resolve` is 87.7 s of the 347 s spent on these 73 turns (25 %). Two of the 18 resolver turns needed a second model
after the first was slow (13.0 s then 5.7 s); one turn made 2 resolver calls. The resolver ran on a turn that was a plain
new question ("Doanh thu Tết Nguyên đán 2018", 2.0 s, relation new) and on seven repeats of a text question about the
previous answer ("Doanh thu gộp lấy từ đâu?", 1.5–2.9 s each).

State stores in use (database 1): of 536 conversations, **0 have a summary and 0 ever had a constraint**; 33 have an
analysis card. The compaction and constraint machinery has never run on real Olist traffic, so it is untested in practice.
Of 417 follow-up turns, 102 carry a reference note; relations: refine 63, about_result 19, why 9, challenge 5,
compare 3, correct 2, meta 1; sources: llm 78, single 22.

Memory failures found (hand-labelled; each is a distinct sequence, several recur across runs):

| # | Conversation (abridged) | What happened | Failure type |
|---|---|---|---|
| F1 | GMV by state 9/2017 → "còn ở RJ thì sao" | slot-delta concatenated the raw first question + "ở RJ" → ad-hoc path → refused (6.7 s) | wrong resolution (fallback string merge) |
| F2 | top 5 categories by GMV 2018 → "theo số đơn thì sao" | in 1 of 13 runs relation none: ran the ellipsis literally | lost reference |
| F3 | … → "danh mục nào chênh thứ hạng nhiều nhất giữa hai cách xếp" | refused once (relation none), answered in other runs | non-deterministic resolution |
| F4 | "có doanh thu tháng 8 không" → "tháng 8 có bao nhiêu khách" | exact cache hit returned the previous turn's GMV answer | false carry through the cache key |
| F5 | "doanh thu tháng nào nhiều nhất" → "thế xét doanh thu theo từng miền thì s" | relation refine/single, no rewrite, answered all-time total GMV | dimension dropped |
| F6 | canceled ("boom") orders by region → by city → "theo từng loại đơn hàng" | rewritten "Số đơn hàng theo bang": canceled filter lost, new dimension ignored | lost constraint + wrong slot |
| F7 | GMV Tết 2018 → "so với năm trc thì s" | relation compare/single, no standalone, ad-hoc SQL compared full years 2017 vs 2016 (15–18 s) | lost period on comparison |
| F8 | GMV Tết 2018 → "so với các tháng khác trong năm thì s" | 23 months of all years instead of 2018 | lost period |
| F9 | AOV by "miền" → "nếu xét theo tỉnh thì s" | both mapped to state; user then asked why both are identical; the rewrite also injected "chỉ tính đơn đã giao" | override not applied; definition leaked into the rewrite |
| F10 | "aov năm 2018 ở SP" → "gmv và số đơn SP năm 2018" | slang table turned "SP" into "sản phẩm"; second turn refused | noisy-form normalisation, not memory, but breaks every later turn |
| F11 | "theo thành phố thì s" (16.8 s, LLM rewrite_followup); "ko, t muốn … theo các loại sp cơ" (38.9 s) | correct but slow | latency |

### 1.5 Design problems behind these failures

1. **Four resolvers for one job.** A follow-up can be rewritten by the LLM resolver (free-text standalone), by M0's
   slot-delta, by M0's LLM `rewrite_followup`, or by T1's `turn.correction` string splice; `multi.answer` has its own
   inheritance rule ("inherit only if the question names no period"). Which one runs depends on JEV confidence, the number
   of previous turns, and the entry point. The fallbacks decide with regexes over the user's text (`m0.SWAP`,
   `FOLLOWUP_START`, `COMPLEX`, `turn.CORRECTION`, `multi.NOT_SPLIT`), against the owner's no-keyword rule.
2. **Free text as the hand-off.** The resolver returns a sentence; M0 re-parses it with the lexicon and time grammar;
   `_basis_period` and `time_change` then patch the period back from the target. Filters, top N, comparison periods and
   "all time" do not survive reliably (F5–F8), and the rewrite can add assumptions the user never said (F9).
3. **The explicit choice gets the weakest path.** "Hỏi tiếp" / a chosen turn sets relation=refine with confidence 1 and no
   standalone, so the turn goes to the regex slot-delta fallback (F1 is this path).
4. **Readings against the wrong turn, twice.** JEV cues and the U reading are computed against the *last* turn and the
   *typed* text in parallel with the resolver; when the resolver picks another turn or rewrites the question, both are
   recomputed (`cues.begin(prev=target)`, `_prefetch_reading(ask_q)`): a follow-up pays up to two ~10k-token JEV readings.
5. **Prompt mostly overhead.** 2,028 of the resolver's 2.3–3.9k tokens are fixed (instructions, label list, a 625-token
   JSON schema); each candidate carries 400 chars of SQL, three result rows and 300 chars of answer, and the same turns
   appear twice (context lines + candidates). Size grows ≈330 tokens per turn until the caps (6 recent, 4 candidates).
6. **Cache keyed on text, not meaning.** M1 keys on the canonical form of the (re)written question, so a slot-delta string
   can collide with another turn (F4) while a correct follow-up rarely hits.
7. **No observable memory state.** The trace logs relation and source only; there is no per-turn record of which slots
   were inherited, overridden or dropped, so carry errors cannot be counted, only found by reading answers.
8. **Unused machinery.** Summary and constraints never fired on database 1; the summary is LLM prose that would be fed back
   as prose. The first turn waits up to 4.4 s for JEV `scope` just to decide whether a constraint is being set.

What is good and should stay: one DB read of the turns per question; result tables never enter prompts (head rows only);
the resolver already returns a closed JSON object with gates (target must exist, label in set, dropped constraint must
exist); asking back with turn buttons when two targets are close; the summary prompt's "five things that must survive".

## 2. Proposed design for the lean pipeline

Principle (d04 "Write / Select / Compress / Isolate"; d03 short- vs long-term memory): the conversation state is a
**structured record written outside the prompt**, the model is asked only for a **delta** in a closed schema, code applies
the delta, and every prompt is assembled by one function under a token budget. Model output is never re-parsed from prose.

### 2.1 Conversation state (one JSON document, `app.conversations.state`, versioned)

```jsonc
{
  "v": 7,                                   // incremented per turn; logged before/after
  "frames": {                               // one per answered data turn, keyed by turn number
    "3": {
      "turn": 3, "run_id": "qa_…", "question": "…",
      "metric": "gmv",                      // catalog metric id, or {"adhoc": "<sql hash>"} for ad-hoc SQL
      "period": {"start": "2018-01-01", "end": "2019-01-01", "label": "năm 2018", "origin": "user|inherited|default"},
      "compare_period": null,
      "filters": [{"col": "mart.fct_orders.customer_state", "op": "=", "value": "SP", "origin": "constraint"}],
      "dimension": "customer_state", "sort": "desc", "limit": 5,
      "result": {"columns": ["customer_state", "gmv"], "row_count": 16,
                 "keys": ["SP", "RJ", "MG", "RS", "PR"],      // first ≤ 10 dimension values, in order (for "cái thứ 2", "bang đó")
                 "sql_hash": "…"}
    }
  },
  "active": 3,                              // frame the next elliptical question applies to
  "constraints": [{"filter": {"col": "…customer_state", "op": "=", "value": "SP"}, "since": 1, "text": "chỉ xét bang SP"}],
  "pending": {"about": "time", "reason": "no_data_for_period", "question": "…", "turn": 5,  // open clarifying question
              "options": [{"id": "p1", "label": "tháng 8/2018", "period": {"start": "2018-08-01", "end": "2018-09-01"}}],
              "partial_frame": {"metric": "gmv", "dimension": null, "filters": []}},
  "summary": {"upto": 6, "frames": [1, 2], "notes": ["user switched from 2017 to 2018 at turn 4"]}
}
```

- Frames are typed slots, not prose: metric id, ISO period, filters with column ids, dimension id, sort/limit and the
  result keys. They come from the run's own structured interpretation (metric match, time parse, value links), never from
  re-reading the answer text.
- `constraints` are filters with a scope ("from now on"); they are applied to every new frame until removed or reset.
- `pending` makes a reply to a clarifying question unambiguous (2.4).
- Compression is structural: frames older than the last 6 keep only metric/period/filters/dimension/keys (≈40 tokens
  each); there is no LLM summary on the hot path. An LLM summary may be produced in the background for display only.

### 2.2 Resolver: one call, delta out

Input: the question, the active frame, up to 3 other candidate frames (scored as today: entity found in the frame's result
keys, metric overlap, embedding similarity, recency), active constraints, `pending` if any.

Output (closed JSON schema, `fast` tier, temperature 0):

```jsonc
{"relation": "new|refine|about_result|why|explain|correct|compare|meta|chat|clarify_reply",
 "target": 3, "others": [1],
 "ops": [{"op": "set", "slot": "period", "value": {"phrase": "năm 2018"}},          // phrases only; code resolves them
         {"op": "add", "slot": "filter", "value": {"phrase": "RJ"}},
         {"op": "remove", "slot": "filter", "value": {"col": "payment_type"}},
         {"op": "set", "slot": "entity", "value": {"from_result": 2}}],               // "cái thứ 2" → key #2 of the target
 "constraint_ops": [], "reset": false,
 "clarify": null,                              // {"about": "entity", "question": "…"} when two readings differ materially
 "answer_kind": "data|text", "confidence": 0.86}
```

Code then (deterministically): resolves phrases with the existing time grammar / lexicon / value index (scanning text for
dates and names that exist in the data is allowed); applies ops to a copy of the target frame; applies constraints;
validates (target exists, slots exist in the catalog, the dimension is compatible with the metric, filters reference real
values); renders a standalone question from the frame with a template (for display "Hiểu là: …", the cache key and the
M10 prompt). If validation fails or two candidate targets are within the margin, it asks back with buttons (as today).

When the resolver is **skipped** (0 LLM): no previous frame; the "Hỏi tiếp"/turn-button path still runs the resolver with
the target fixed (no more regex fallback); the question parses on its own into a complete frame (metric + period or an
explicit "all data") **and** the JEV relation (read against the active frame, not the last turn) is `new` with high
confidence and no constraint/pending is active. All other resolution paths are removed: `m0.resolve_followup` slot-delta
and `rewrite_followup`, `turn.correction`, `multi.answer`'s own inheritance (it receives the resolved frame), and the
regexes listed in 1.5.1.

### 2.3 Inheritance rules (what the delta is applied to)

| Situation (decided by the resolver's relation/ops, not by words) | metric | period | filters | dimension | sort/limit | constraints |
|---|---|---|---|---|---|---|
| refine / ellipsis ("còn 2018?", "theo bang thì sao") | inherit unless set | inherit unless set | inherit; add/remove per ops | inherit unless set; `set dimension` replaces | inherit only if the dimension is unchanged | apply |
| about_result ("bang nào cao nhất", "cái thứ 2") | inherit | inherit | inherit + entity from result keys | inherit (or drop when an entity is picked) | set by op | apply |
| correct ("nhầm, ý mình là …") | replace the corrected slot in the **target** frame; the corrected frame supersedes it as active | | | | | apply |
| compare ("so với năm trước") | inherit | add `compare_period` | inherit | inherit | — | apply |
| new self-contained question (own metric and period) | own | own | **drop** the previous frame's one-off filters | own | own | apply |
| topic return ("quay lại …") | target = the named earlier frame; then as refine | | | | | apply |
| reset ("bỏ hết điều kiện", "làm lại từ đầu") | — | — | — | — | — | **clear**; `active` = none |
| constraint set / remove ("từ giờ chỉ xét SP", "xét tất cả các bang") | constraint_ops; also applied to the current question | | | | | add / remove |
| text follow-up (why / explain / definition) | no new frame; `active` stays; the text reply gets the target frame and its SQL | | | | | — |
| clarify_reply | merge the answer into the **pending** frame (2.4) | | | | | apply |

Period roll-ups keep the metric's own aggregation (e.g. distinct customers over a half-year are recounted, never summed
from monthly counts); the frame records periods, the SQL is regenerated.

### 2.4 Asking back, and replies to a clarifying question

Owner decision (23/12/2026, BRIEF.md): **when the warehouse cannot satisfy what the question needs, ask the user back.**
On Olist (data 10/2016 – 2018-08-29) "tháng này", "tháng trước", "năm qua", "2 tháng gần đây" are read against the real
date, have no data, and must not be answered from the last data date; a missing measure (profit) is asked back too.

When to ask back is decided structurally after the frame is built, not from words: the resolved period does not
intersect the data range of the metric's time column (`profile.data_range`), a required slot is empty (no metric, no
resolvable period), a requested measure has no catalog metric or column (owner decision 4), or the resolver returns
`clarify` because two readings differ materially, including an ambiguous reference such as "bang kia" after two states
were named, even when one reading is more likely (owner decision 9; the candidate referents become the options). The ask-back states what exists (data range, available measures) and offers options as
buttons, each carrying the slot value it would set.

The system then stores `pending = {about, reason, question, options[{id, label, slot value}], partial_frame, turn}`
(2.1). On the next turn:

1. a button press sends the option id: code completes `partial_frame` with the option's value and runs it (0 LLM);
2. free text goes to the resolver with `pending` placed first in its context; a reply that fills the missing slot
   ("ừ lấy tháng 8/2018", "2017", "doanh thu hàng hóa") returns `relation=clarify_reply` and ops on `partial_frame`;
3. a self-contained new question returns `relation=new`: `pending` is cleared and logged as `pending_dropped` (the
   pending metric must not leak into the new question);
4. `pending` lives for one turn; later turns resolve against the frames as usual.

Relative phrases anchored in the conversation ("tháng trước đó" once the user chose 8/2018) are resolved against the
active frame's period, not the real date.

### 2.5 One context-assembly function with budgets

`build_context(task, state, question, budget) -> (messages, manifest)` is the only place prompts are assembled; it returns
the manifest of what went in (sections, tokens each) for the trace. Budgets (tokens, input):

| Task | Static prefix (cacheable) | Conversation part | Total cap |
|---|---|---|---|
| resolver | instructions + slot catalog + schema ≤ 600 | active frame ≤ 120, ≤ 3 candidate frames ≤ 90 each, constraints ≤ 60, pending ≤ 80, question | 1,200 |
| JEV cues / U reading | per field options; U asks only the fields the turn needs (drop `concept` options unless the question has an unmatched value phrase) | the **resolved frame** rendered (≤ 80), not the last turn's answer text | cues ≤ 1,500; U ≤ 4,000 |
| M10 SQL | schema slice, exemplars | resolved frame + target SQL ≤ 1,000 chars when the metric is ad-hoc | as today (p50 1.7k) |
| text replies (explain/why/meta) | template | target frame + its SQL + ≤ 5 result rows | 1,200 |

Over budget, sections are cut in a fixed order (oldest candidate frames → result keys beyond 5 → SQL text), never the
question, the active frame or the constraints. Frames are rendered compactly (one line each,
`#3 gmv | 2018 | customer_state=SP | by customer_state | top 5 → SP, RJ, MG`), not as nested JSON with prose labels.

### 2.6 What gets cached

- Static prompt prefixes (instructions, slot catalog, JSON schema) placed first so provider-side implicit caching applies.
- Resolver output keyed by `(state.v, normalized question)` for retries and the hedged second model.
- The answer cache (M1) keyed by the **resolved frame** (metric, period, filters, dimension, sort, limit, metric version),
  not by text: follow-ups that land on a known frame hit; frames that differ in any slot never collide (fixes F4).
- Frame embeddings for candidate scoring (already cached per card id).

### 2.7 Observability (per turn)

One `memory` event per turn in `logs/trace.jsonl` and `qa_runs.interpretation.memory_v2`:

```jsonc
{"state_v_before": 6, "state_v_after": 7, "resolver": {"source": "skip|llm|user", "model": "…", "ms": 812, "tokens_in": 980,
 "tokens_out": 95, "context": {"instructions": 540, "frames": 260, "constraints": 0, "pending": 0, "question": 14}},
 "relation": "refine", "target": 3, "ops": […], "frame": {…},
 "inherited": ["metric", "period", "filter:customer_state"], "overridden": ["dimension"], "dropped": ["filter:category"],
 "constraints": […], "pending": null, "asked_back": {"reason": null}, "pending_used": false, "pending_dropped": false}
```

The eval harness reads `frame`, `inherited`, `dropped` directly: no parsing of answer text.

### 2.8 Memory metrics the harness computes (on `memory_*.jsonl`)

All per run; 3 runs per configuration, mean with 95 % CI; paired comparison between versions on the same items.

1. **Turn EX**: execution accuracy of every `expect=answer` turn against its standalone `gold_sql`.
2. **EX by turn index** (1, 2, 3, 4–5, 6–7, ≥ 8) and by pattern (field `patterns`).
3. **Conditional EX**: EX of turn *k* given that every earlier data turn it depends on was correct (separates memory errors
   from errors inherited from a failed earlier turn); also EX of turn *k* when the harness replays gold history.
4. **Carry accuracy**: share of `carry` slots present with the right value in the system's structured interpretation.
5. **False-carry rate**: slots present in the interpretation that are neither in the turn's expected `slots` nor carried;
   reported separately for `drop` items (a slot that must be gone after a topic switch, reset or removal).
6. **Behaviour accuracy** per turn (answer / clarify / text / refuse) from structured fields; false clarifications
   (asking back on an answerable turn); clarify-reply success (EX of the reply turn against the period/measure chosen).
7. **Conversation success rate**: all turns of a conversation correct (EX for data turns, behaviour + `must_include` for
   the others).
8. **Latency of follow-up turns vs fresh turns** (p50/p95), and resolver calls, resolver tokens and JEV calls per turn.

## 3. Expected effect and how to verify it

| Change | Failure fixed | Expected latency/token effect |
|---|---|---|
| One resolver, delta schema, code applies | F1, F5–F9, wrong resolution paths | follow-up path loses the M0 LLM rewrite (≈300 tok, up to 16.8 s) and the T1 correction splice |
| Resolver skipped on self-contained questions with no state | — | first and fresh turns: 0 resolver calls (today the first turn waits up to 4.4 s for JEV `scope`) |
| Resolver prompt 2.3–3.9k → ≤ 1.2k, cached prefix | — | ≈ −60 % resolver input tokens; p50 resolver latency should fall from 2.2 s |
| JEV readings on the resolved frame, once | duplicate readings | −1 JEV call (≈1 s, up to 10k tokens) on rewritten follow-ups |
| Frame-keyed cache | F4 | safe hits on repeated follow-ups |
| Per-turn memory event | — | carry / false-carry measurable |

Each change is verified on `memory_dev.jsonl` with the metrics in 2.8 (EX must not drop on any pattern), then on the
Olist single-turn set for regressions, before the owner-approved run on `memory_test.jsonl`.

## 4. Decisions for the owner

1. **Stale relative time — decided 23/12 (BRIEF.md).** Ask back with the data range and options; do not answer from the
   last data date. The memory set encodes it: 14 `clarify` turns (10 dev, 4 test), 13 of them followed by a
   `clarify_reply` answer turn, plus one conversation where the user ignores the question (mem-0061). Today's
   `graph._stale_relative` already asks back in the simple case; the lean design moves the check onto the frame (2.4).
2. **Dropping one-off filters on a self-contained new question** (rule 2.3, row "new"): the current resolver prompt says
   the same; the dataset encodes it (`drop`). Confirm.
3. **Explicit user override of a metric definition** ("từ giờ chỉ tính đơn đã giao" for order counts): the set expects the
   user's filter to win over the definition (verifier V04 fires, the answer should flag it). Confirm.
4. Whether the "Hỏi tiếp" button should still force the target turn (it should, but through the resolver, not the regex
   fallback).
