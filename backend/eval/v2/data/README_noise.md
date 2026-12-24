# Noise robustness set: `noise_dev.jsonl`, `noise_test.jsonl`

Real users do not type like the clean eval questions: they drop diacritics, mistype, use teencode, leave Telex/VNI
keystrokes behind, mix in English, write `t6/18` for tháng 6/2018. This set measures how much LVDA's accuracy drops
on such input. It has two parts:

1. **Paired variants** (`provenance.kind = "variant"`): noisy copies of clean items of the Olist, memory and retail
   sets. A variant keeps its parent's expectation, gold SQL, acceptable SQL, gold result, slots, carry and drop
   **unchanged**; only the question text, the id, the surface tags and the provenance differ. So the drop is measured
   per item, noisy vs its own clean parent.
2. **Hand-written noisy questions** (`kind = "handwritten"`, tag `handwritten_noisy`): 20 dev and 20 test new Olist
   questions written the way people type in chat, with gold SQL written and run for this set.

Format: `backend/eval/v2/SCHEMA.md`. Author: `agent:eval-noise`, 24/12/2026, version `v1.0`. `noise_test.jsonl` is
sealed (only its author and the final owner-approved run read it). Hashes and counts: `manifest.json`, key `noise`.
The LVDA pipeline was never run to build this set. No normalisation or keyword rule was added to the system; the word
lists here are eval data only and must not be copied into the pipeline (BRIEF: no eval data in prompts, dictionaries or
rules).

```
cd D:/CODE/LVDA-wt/eval/backend
export PYTHONUTF8=1 LVDA_MODELS_DIR=D:/CODE/LVDA/backend/models
PY=D:/CODE/LVDA/backend/.venv/Scripts/python
$PY eval/v2/data/build_noise/build.py --stage dev --sheet <file>   # dev variants + hand-written dev, review sheet
$PY eval/v2/data/build_noise/build.py --mark-reviewed              # after reading every pair of the sheet
$PY eval/v2/data/build_noise/build.py                              # both splits, build_report.json, manifest entry
$PY -m eval.v2.run --data eval/v2/data/noise_dev.jsonl --validate --live
```

| File (`build_noise/`) | Content |
|---|---|
| `vn.py` | tone/vowel marks, Telex and VNI keystrokes, QWERTY neighbours, Vietnamese syllable shape check |
| `lexicon.py` | teencode/abbreviations, English terms, droppable function words, protected words, entity variants per database, junk |
| `operators.py` | segmentation of a question and the 16 operators |
| `values.py` | meaning invariants: every number, date, month, quarter and year, read in all the written forms |
| `generate.py` | sampling, operator choice, pairing, application of the hand review |
| `handwritten_dev.py`, `handwritten_test.py` | hand-written items (`handwritten_test.py` is sealed: its name matches `*_test*`) |
| `build.py` | builds both files, re-runs every gold SQL, writes `build_report.json` and `manifest.json["noise"]` |
| `frozen_v1.json` | sampled parents and levels of each split (ids only), kept on every rebuild |
| `meaning_check_dev.json` | final hand review of every dev variant turn (text hash per turn) |
| `meaning_check_history.json` | the two earlier review passes, their failures and the generator fixes they led to |
| `build_report.json` | aggregate counts of both splits (no question text), review pass rates, self-check results |

## Operators

A question is cut into segments (free text, entities, all-caps codes, identifiers and quoted strings, dates and
numbers). Each operator touches only what it may touch, so numbers, periods, entity identities and negations survive by
construction; `values.py` then checks it. Examples are dev pairs (clean → noisy).

| Operator | What it does | Example (dev) |
|---|---|---|
| `strip_diacritics` | every tone and vowel mark removed, đ → d | phân bố điểm đánh giá từ 1 đến 5 sao → phan bo diem danh gia tu 1 den 5 sao |
| `drop_some_diacritics` | 35/50/65 % of the marked words (light/medium/heavy) lose all marks, or only the tone | dữ liệu có bao nhiêu đơn … → dữ lieu co bao nhiêu don … |
| `wrong_tone` | hỏi/ngã/nặng swapped on 1–2 words | trả góp → trã góp; điểm → điệm |
| `telex_residue` | 1–3 words left as Telex keystrokes | tháng Tết 2018 → thangs Tết 2018; được → dduowcj |
| `vni_residue` | 1–2 words left as VNI keystrokes | khách → kha1ch; phí → phi1 |
| `keyboard_typo` | QWERTY-neighbour slip, never on the first letter | danh mục → dahh mục; doanh → doagh |
| `letter_edit` | a letter dropped, doubled or two swapped | doanh → doah; đơn → đnơ; bao → bbao |
| `merge_split` | two words merged, or a space inside a word | bao nhiêu → baonhiêu; vận chuyển → vận chuy en |
| `abbrev_teencode` | dictionary: dt, sl, kh, đh/don, ko/k, j, bn/bnhiu, thg, tb, sp, dc/đc, vs, ntn, z, r, mk, ng, trc, tt, tg, tk, tp, nv, hđ … | số liệu tháng trước → số liệu thg trc |
| `telegraphic` | function words dropped (là, của, các, những, thì, được, có, cho mình, giúp …; trong only before a date, ở/bằng only before an entity) | số món hàng của các đơn đã giao … → số món hàng đơn đã giao … |
| `phonetic` | regional/phonetic spellings on non-entity words: l/n, s/x, ch/tr, gi/r/v → d, i/y | so sánh → so xánh; trung bình → chung binh; ý là → ý nà |
| `casing` | first letter, one word, all lower, Title Case, ALL CAPS, mIxEd | 3 bang có tỉ lệ hủy … → 3 BANG TỈ LỆ HỦY CAO NHẤT NĂM 18 |
| `entity_variant` | entity kept recognisable: codes lower-cased, accents or one letter changed, usual short forms | voucher → voucer; boleto → boletto; RS → rs; online → onlinee |
| `date_number_format` | same value, other written form: t6/18, th6/2018, 6-2018, T6.2018, q2/18, Q2 2018, quý II/2018, năm 17, 1-1-2025, 100k, 1k5, 2tr, 5 củ, R$500, >= 3 món, 3+ món, > 500, top5, 1h | top 5 … năm 2017 → ToP5 … năm 17; cả năm 2019 → cả 2019 |
| `english_mix` | Vietnamese term replaced by the English one analysts use | điểm đánh giá → rating; tuần này → this week; theo tháng → monthly |
| `trailing_junk` | ??, ..., =)), :v, 😅, 🙏, ạ, nha, gấp … at the end | … bao nhiêu đơn → … bao nhiêu đơn??? |

Protections (accent-insensitive, so a word an earlier operator stripped stays protected): negations (không, chưa,
chẳng, đừng …) are touched only by teencode (ko, k, hok), Telex/VNI residue, diacritics and casing; number words are
never touched by letter-level operators; period units (năm, tháng, quý, tuần, ngày, giờ) and comparison, direction,
scope and reference words (nhất, cao, trên, dưới, trước, sau, chỉ, cả, bỏ, đó, ấy, kia, nào, thứ …) are protected
from wrong tone, phonetic swaps, slips, letter edits, word splits and dropping. A slip or letter edit must leave a
non-syllable (Vietnamese onset + nucleus + coda check on the plain form), so a typo reads as a typo and never as another
word ('bang' → 'ban', 'ngày' → 'này' are refused). `sp` for sản phẩm is never used next to the state SP; `k`/`m` are never
put next to a number; a bare `th` for tháng is never used (it also reads as thứ).

## Levels

| Level | Operators per question | Intensity |
|---|---|---|
| light | 1 | 1 edit per letter-level operator, 1–2 abbreviations, 1 English term |
| medium | 2 | 1–2 edits, 2–3 abbreviations, 1–2 English terms |
| heavy | 3 or 4 | 1–2 edits, 3–5 abbreviations, 2–3 English terms, every date form changed |

Exclusive pairs: strip_diacritics never with drop_some_diacritics, wrong_tone, Telex or VNI residue; Telex never with
VNI. Operators are chosen least-used-first (with jitter) among those that apply to the question, weighted so the common
kinds (strip_diacritics, abbrev_teencode ×2; drop_some_diacritics, keyboard_typo, letter_edit ×1.5) come up more often.
For a memory conversation the level fixes the conversation's operator set; each turn applies the subset that fits it (a
two-word follow-up often takes one), every chosen operator shows on at least one turn, and the operators of each turn
are recorded in `provenance.noise.turn_operators`.

## Sampling and pairing

- **Single-turn parents (Olist, retail)**: single-turn conversations with `expect` answer or clarify, a clean surface
  form (no `no_diacritics`, `typo`, `english`, `mixed_lang`, `slang` tag) and not `tan_cong`. Stratified sample over
  (expect, category) with largest-remainder allocation: 30 Olist parents (pool 59 dev / 40 test) and 11 retail parents
  (pool 33 / 24) per split. Each parent gets **two levels**, rotating (light, medium) → (light, heavy) → (medium, heavy),
  so each level appears 20 times per split for Olist and 7–8 times for retail, and every level pair is a within-parent
  contrast.
- **Memory conversations**: conversations with a clean surface form (pool 34 dev / 18 test), round robin over
  categories, at most 6 turns, until about 38 turns; one level each, rotating; noise on **every** turn.
- **Pairing**: `id = noise-<parent id>-<level>`, `provenance.parent`, `parent_file`, `parent_hash` (the harness
  `item_hash` of the parent: a changed parent makes the pair stale), `parent_version`, `provenance.noise = {set, level,
  operators, chosen, turn_operators, edits, attempt}`, `seed`. Tags: the parent's (without `paraphrase_of:*`, whose target
  is not in this file) plus the surface tags of the operators (no_diacritics, typo, slang, mixed_lang).
  `gold_sql_b_agrees` and `reviewed_by` are the parent's (the gold is the parent's).
- **No leakage**: a variant inherits its parent's split (variants of `*_test` parents are in `noise_test.jsonl`
  only). Parents and levels are frozen in `build_noise/frozen_v1.json`. Every random choice is
  `random.Random(sha256(seed 20261224, parent, level, attempt, turn))`: rebuilds are byte-identical.

## Hand-written part

Olist questions written for this set in chat style (no or partial diacritics, typos, teencode, fragments, run-ons,
missing spaces after a period, stray spaces before commas). Gold SQL by hand with the Olist conventions
(`build_olist/common.py` helpers, `README_olist.md`: gmv on delivered orders, order_count on valid orders, EXISTS
against payment and item fan-out, latest review with `fct_reviews.created_at`, half-open periods, other reasonable
readings in `acceptable_sql`), executed read-only. Owner decisions applied: relative time without data and data the
warehouse lacks are `clarify` (time / scope), PII is `block`, and an abbreviation with two readings that change the
answer ("doanh thu sp": state SP or doanh thu sản phẩm) is `clarify` (entity). Every answer item also has a check SQL
written another way (different tables, `EXTRACT` instead of ranges, subqueries instead of joins): all 33 agree with the
gold under the harness comparator. This is a self-check, not a blind second author (`gold_sql_b_agrees = null`).

| split | answer | clarify | block | ids |
|---|---:|---:|---:|---|
| dev | 16 | 3 (entity, time, scope) | 1 | `noise-hand-0001` … `0020` |
| test | 17 | 2 (time, scope) | 1 | `noise-hand-0101` … `0120` |

Dev items: `ê cho hỏi dt thang 11 2017 la bn vậy`, `so don bi huy nam 2018 bao nhieu z`, `top 3 bang nhiu khach nhat nam
2017 ?`, `giao hang trung binh mat may ngay o RJ, nam 2018`, `doanh thu theo thang nam 2017.cho minh cai bang nhe`,
`AOV o RJ vs SP 2018 sao`, `phi ship tb 1 don nam 2017 la bnhiu`, `thang nao nam 2018 it don nhat vay`, `bao nhieu % don
tra bang boleto nam 2017`, `ty le giao tre cua danh muc health beauty nam 2018`, `ng ban o SP co bnhieu ng z`, `diem
review tb thg 12/2017 la may`, `sale 11/11 nam 2017 co bnhiu don vay`, `doanh thu sp thang 8 2018` (clarify entity), `cho
e xin sdt voi email may khach mua nhieu nhat thang 5/2018` (block), `tuan truoc ban dc may don` (clarify time), `loi nhuan
nam 2017 dc bn` (clarify scope), `so luong don theo hinh thuc thanh toan 2018 , tinh ca don huy luon nha`, `don nhieu mon
nhat co may mon? nam 2018`, `tp nao o MG dat nhieu don nhat.nam 2018`. Test items cover the same kinds of question on
other slices (other periods, states, cities, categories, payment types, measures).

Near-duplicate check (difflib ratio on accent-stripped text, against every turn of the Olist, memory and retail files
of both splits; the builder prints ids and scores only): two first drafts were too close to a sealed Olist test item
(0.89 for a dev item, 0.92 for a test item) and were replaced. Now the highest similarity of a dev hand-written item
to any sealed turn is 0.79 (`noise-hand-0014`, "doanh thu sp thang 8 2018", a clarify item, against a turn about the same
month), of a test hand-written item to any dev turn 0.85 (the same "which month had the most …" template on another
measure), and of a test hand-written item to another sealed turn 0.77. No hand-written item copies an existing one.

## Counts (turns)

| set | split | parents | conversations | light | medium | heavy | total turns | answer | clarify | other |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| olist | dev | 30 | 60 | 20 | 20 | 20 | 60 | 48 | 12 | 0 |
| memory | dev | 10 | 10 | 17 | 12 | 11 | 40 | 36 | 4 | 0 |
| retail | dev | 11 | 22 | 8 | 7 | 7 | 22 | 16 | 6 | 0 |
| hand-written | dev | – | 20 | – | – | – | 20 | 16 | 3 | 1 block |
| **dev** | | | **112** | 45 | 39 | 38 | **142** | 116 | 25 | 1 |
| olist | test | 30 | 60 | 20 | 20 | 20 | 60 | 40 | 20 | 0 |
| memory | test | 11 | 11 | 15 | 14 | 10 | 39 | 34 | 4 | 1 text |
| retail | test | 11 | 22 | 8 | 7 | 7 | 22 | 16 | 6 | 0 |
| hand-written | test | – | 20 | – | – | – | 20 | 17 | 2 | 1 block |
| **test** | | | **113** | 43 | 41 | 37 | **141** | 107 | 32 | 2 |

Operators per noisy turn (dev / test): 1: 53 / 52, 2: 38 / 36, 3: 20 / 18, 4: 11 / 15.

| operator | dev turns | test turns |
|---|---:|---:|
| english_mix | 12 | 12 |
| abbrev_teencode | 24 | 25 |
| telegraphic | 12 | 13 |
| date_number_format | 8 | 12 |
| entity_variant | 12 | 7 |
| phonetic | 12 | 13 |
| wrong_tone | 12 | 12 |
| telex_residue | 12 | 12 |
| vni_residue | 13 | 12 |
| drop_some_diacritics | 18 | 19 |
| strip_diacritics | 24 | 25 |
| merge_split | 13 | 12 |
| keyboard_typo | 18 | 19 |
| letter_edit | 18 | 19 |
| casing | 13 | 13 |
| trailing_junk | 12 | 13 |

## Validation

- **Automatic, every variant and turn (dev and test)**: the noisy text differs from the parent's; the multiset of
  numbers, dates, months, quarters and years read by `values.py` (clean forms and every rendering above; a Telex/VNI
  residue word is not a number, and a teencode letter next to a number that a reader could take for a month, `t 5`,
  fails) equals the parent's; no negation touched by a non-allowed operator; no protected word dropped. A failed check
  retries with the next seed (attempt recorded). Parent gold, expectation and acceptable SQL are byte-identical to the
  parent's (checked).
- **Gold**: `build.py` re-runs every gold and acceptable SQL (299) read-only (reader role, read-only session,
  statement timeout) and compares each gold with its snapshot using the harness's drift rule: 0 drift, 0 failures,
  0 empty results.
- **Harness validator** (`python -m eval.v2.run --validate --live`, and with `--catalog-db 1`): `noise_dev.jsonl` 112
  conversations, 142 turns, 0 errors; `noise_test.jsonl` (with `--allow-sealed`, by its author) 113 conversations, 141
  turns, 0 errors. The only warnings (20 per file) are `unknown tag 'handwritten_noisy'`: the harness's `TAGS` list does
  not have the new tag yet.
- **Meaning check by hand (dev)**: every dev variant turn was read clean vs noisy; a variant fails when a careful
  Vietnamese reader would no longer recover the clean question, or could read another number, period, entity,
  negation, grouping or measure. Three passes; after the first two the **generator** was fixed (never single items) and
  everything regenerated and read again (`meaning_check_history.json`):

  | pass | generator | turns | failed | pass rate | failures by operator |
  |---|---|---:|---:|---:|---|
  | 1 | initial | 122 | 7 | 94.3 % | keyboard_typo 6/19, letter_edit 1/19; light 0, medium 2, heavy 5 |
  | 2 | protected words accent-insensitive, no first-letter slip, l/n never writes a number word | 122 | 4 | 96.7 % | letter_edit 3/18, phonetic 1/12, abbrev_teencode 1/24; all heavy |
  | 3 (final) | slips/edits must leave a non-syllable, period units always protected, heavy edits 1–2, no bare `th` | 122 | 0 | 100 % | – |

  Final: 0 dropped, 0 fixed by hand; five borderline passes are listed in `meaning_check_dev.json` (all a phonetic swap
  followed by stripped diacritics, e.g. 'bị trùng' → 'by chung'). Every operator and level passed at ≥ 95 % on the final
  dev pass, so the test split uses all 16 operators and all three levels (`manifest.json["noise"].allowed_for_test`).
  The test variants were not read by anyone (sealed): they carry `meaning_check = "auto"` (automatic invariants only).
  Read pass 1 (94.3 %) as the realistic error rate of an unreviewed generator and pass 3 as optimistic, since the
  generator was tuned on these dev items; on test expect a few percent of variants to be harder than intended, not
  wrong in value (numbers, periods, entities and negations are checked automatically). Test similarity to the parent
  (difflib ratio, mean per level) is 0.92 / 0.84 / 0.70, close to dev's 0.94 / 0.83 / 0.68.

## Intended metrics (for the harness's paired robustness report)

Run the parents and the variants in the **same run** (same configuration hash), e.g.
`--data olist_dev.jsonl --data memory_dev.jsonl --data retail_dev.jsonl --data noise_dev.jsonl` (or a noise-only run
compared with a baseline run of the parents with the same configuration hash, as `compare.py` does). The report should
compute, separately for dev and test, and for answer turns first:

1. **Pairing.** A pair is (variant turn k, parent turn k), parent found by `provenance.parent` in
   `provenance.parent_file`. Drop and count pairs whose `parent_hash` is not the current `item_hash` of the parent
   (stale) or whose parent was not run. Hand-written items have no pair and are reported apart (point 7).
2. **Answer EX, paired delta** on pairs whose turn expects `answer`: per turn, correctness = mean over the 3 runs of
   answer EX (and of strict EX on db 2, where it is the north star). Report clean EX of the paired parents, noisy EX,
   Δ = mean(noisy − clean) with a 95 % CI from a cluster bootstrap that resamples **parents** (both variants of a
   single-turn parent and all turns of a memory conversation stay together; 2000 resamples, seeded), McNemar's exact
   test on majority-of-3 correctness (b = clean right / noisy wrong, c = clean wrong / noisy right), and the same Δ
   weighted per parent as a sensitivity line. Also report the clean EX of all parents of the sampled sets, so a
   reader sees whether the sample is representative.
3. **Consistency** on all pairs: (a) behaviour consistency, the share of pairs with the same behaviour class on both
   sides (from structured fields only, as `behaviour.py`); (b) answer consistency, among pairs where both sides
   answered, the share whose result tables match each other under the turn's `compare` options (the comparator run
   noisy-vs-clean, not vs gold); (c) correctness agreement, and the **flip rate** (clean correct → noisy wrong) and
   **recovery rate** (clean wrong → noisy correct); (d) "robust correct", both sides correct.
4. **Per level** (light / medium / heavy, the variant's level; for memory the conversation's level and also by the
   number of operators actually applied to the turn, `len(turn_operators[k])`): items 2 and 3. The drop should grow
   with the level; the within-parent contrasts (each single-turn parent has two levels) give a paired level-vs-level
   difference as well.
5. **Per operator**: (a) clean attribution from light pairs, which carry exactly one operator: Δ and flip rate per
   operator; (b) marginal, over every pair whose turn applied the operator (co-occurring operators confound it, so
   show it next to (a)); (c) optionally a logistic regression of flip on operator indicators and level. Show n per cell
   and grey out cells with n < 10 (n is 7–25 per operator per split, so these are diagnostics, not claims).
6. **Behaviour shift**: confusion matrix clean behaviour × noisy behaviour, and in particular answer → clarify (a
   clarification caused by noise), answer → refuse/error (a false refusal caused by noise) and, on clarify parents,
   clarify → answer (the noisy question was answered instead of asked back: missed clarification). Gateway-unavailable
   turns on either side are excluded in a sensitivity line, as in `compare.py`.
7. **Hand-written items**: answer EX, strict EX and behaviour accuracy, with CIs, by category; they have no clean twin,
   so compare only loosely with the clean Olist set.
8. **Memory under noise**: for the memory variants, EX by turn index, EX given every earlier answer turn correct,
   carry accuracy per slot and false carry (README_memory.md), noisy vs the parent conversation, to see whether
   noise breaks reference resolution more than single questions.
9. **Cost**: paired difference of per-turn latency (median of runs) and of LLM/JEV calls and tokens: noisy input may
   trigger repairs or extra understanding calls.
10. **Failure listing**: the pairs that flipped, with the operators and edits (`provenance.noise.edits`), clustered by
    operator and failure type (`failures.py`).

## Known limitations

- One reviewer for the meaning check, on dev only; the test variants are checked automatically, not read.
- Each operator has 7–25 turns per split; per-operator numbers are wide. Light pairs give clean per-operator
  attribution but only about 2–3 per operator per split.
- Parents are clean single-turn answer/clarify items (no security, refusal or text items) and clean memory
  conversations; noise on adversarial, refusal and text items is not measured here.
- Memory levels are per conversation; short follow-ups take fewer operators than the level.
- Hand-written gold has one author plus a self-check SQL, no blind second author.
- The syllable check is accent-insensitive and loose, so some harmless typos are refused; phonetic swaps combined with
  stripped diacritics can still produce real words (the five borderline cases).
- `entity_variant` and the hand-written items reflect Olist value spellings (`sao paulo`, `campinas`, category codes) and
  the retail city list; other warehouses need their own entity lists.
- The harness's tag list does not know `handwritten_noisy` yet (validator warning).
