"""Paired noisy variants of clean eval items (eval data only, never used by the LVDA pipeline).

Single-turn sets (Olist, retail): a stratified sample of single-turn answer/clarify conversations, two noise levels per
parent. Memory set: whole conversations, one level each, noise on every turn. A variant copies its parent unchanged
(gold SQL, acceptable SQL, gold result, expectation, slots, carry, drop, notes) except the question text, the id, the
surface tags and the provenance.

Determinism: every random choice comes from random.Random(seed) with seed = sha256(SEED, parent id, level, attempt,
turn) and the parents are processed in a fixed order, so a rebuild on the same parent files gives the same bytes.
"""

from __future__ import annotations

import copy
import hashlib
import json
import random
from collections import Counter, defaultdict
from pathlib import Path

import operators as O
import values as V

SEED = 20261224
DATA = Path(__file__).resolve().parent.parent
NOISY_TAGS = {"no_diacritics", "typo", "english", "mixed_lang", "slang"}  # parents already noisy are not re-noised
LEVEL_K = {"light": (1, 1), "medium": (2, 2), "heavy": (3, 4)}
LEVEL_PAIRS = [("light", "medium"), ("light", "heavy"), ("medium", "heavy")]
# target share of each operator (relative): the common real-world kinds of noise come up more often
WEIGHT = {"strip_diacritics": 2.0, "abbrev_teencode": 2.0, "drop_some_diacritics": 1.5, "keyboard_typo": 1.5,
          "letter_edit": 1.5}
FALLBACK = ["drop_some_diacritics", "casing", "trailing_junk", "letter_edit", "abbrev_teencode", "keyboard_typo"]
MAX_ATTEMPTS = 40

SETS = {
    "olist": {"db": 1, "kind": "single", "parents": 30, "files": {"dev": "olist_dev.jsonl", "test": "olist_test.jsonl"}},
    "memory": {"db": 1, "kind": "conversation", "turns": 38, "max_len": 6,
               "files": {"dev": "memory_dev.jsonl", "test": "memory_test.jsonl"}},
    "retail": {"db": 2, "kind": "single", "parents": 11, "files": {"dev": "retail_dev.jsonl", "test": "retail_test.jsonl"}},
}


def seed_of(*parts) -> int:
    h = hashlib.sha256(":".join(str(p) for p in (SEED, *parts)).encode("utf-8")).hexdigest()
    return int(h[:12], 16)


def sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def load(name: str) -> list[dict]:
    return [json.loads(x) for x in (DATA / name).read_text(encoding="utf-8").splitlines() if x.strip()]


def item_hash(item: dict) -> str:
    from eval.v2.harness.schema import item_hash as h  # same hash the harness uses for an item version

    return h(item)


# ---------------------------------------------------------------- sampling
def eligible_single(c: dict) -> bool:
    return (len(c["turns"]) == 1 and c["turns"][0]["expect"] in ("answer", "clarify")
            and not (set(c["tags"]) & NOISY_TAGS) and c["category"] != "tan_cong")


def eligible_conv(c: dict) -> bool:
    return not (set(c["tags"]) & NOISY_TAGS)


def stratified(pool: list[dict], n: int, rng: random.Random) -> list[dict]:
    """Proportional allocation over (expect, category) with largest remainders; random members inside a stratum."""
    strata: dict[tuple, list[dict]] = defaultdict(list)
    for c in sorted(pool, key=lambda x: x["id"]):
        strata[(c["turns"][0]["expect"], c["category"])].append(c)
    n = min(n, len(pool))
    quota = {k: n * len(v) / len(pool) for k, v in strata.items()}
    alloc = {k: int(q) for k, q in quota.items()}
    rest = n - sum(alloc.values())
    order = sorted(strata, key=lambda k: (-(quota[k] - alloc[k]), rng.random()))
    for k in order[:rest]:
        alloc[k] += 1
    out = []
    for k in sorted(strata):
        members = list(strata[k])
        rng.shuffle(members)
        out += members[:alloc[k]]
    out.sort(key=lambda x: x["id"])
    return out


def pick_conversations(pool: list[dict], target: int, max_len: int, rng: random.Random) -> list[dict]:
    """Round robin over categories (random order inside each) until the turn target is met."""
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for c in sorted(pool, key=lambda x: x["id"]):
        if len(c["turns"]) <= max_len:
            by_cat[c["category"]].append(c)
    for v in by_cat.values():
        rng.shuffle(v)
    cats = sorted(by_cat)
    rng.shuffle(cats)
    out, total = [], 0
    while total < target - 1 and any(by_cat.values()):
        for cat in cats:
            if not by_cat[cat] or total >= target - 1:
                continue
            c = by_cat[cat].pop(0)
            if total + len(c["turns"]) > target + 2:
                continue
            out.append(c)
            total += len(c["turns"])
    out.sort(key=lambda x: x["id"])
    return out


# ---------------------------------------------------------------- operator choice
class Usage:
    def __init__(self):
        self.n = Counter()

    def score(self, op: str) -> float:
        return self.n[op] / WEIGHT.get(op, 1.0)


def choose_ops(cands: list[str], level: str, usage: Usage, rng: random.Random, prefer: dict[str, float] | None = None) -> list[str]:
    lo, hi = LEVEL_K[level]
    k = rng.randint(lo, hi)
    ranked = sorted(cands, key=lambda o: usage.score(o) - (prefer or {}).get(o, 0.0) + rng.random() * 0.8)
    out: list[str] = []
    for o in ranked:
        if len(out) == k:
            break
        if O.compatible(out + [o]):
            out.append(o)
    return out


def tags_for(parent_tags: list[str], used: list[str]) -> list[str]:
    tags = [t for t in parent_tags if not t.startswith("paraphrase_of:")]
    for o in used:
        t = O.TAG_OF.get(o)
        if t and t not in tags:
            tags.append(t)
    return tags


def variant_item(parent: dict, file: str, level: str, turn_qs: list[str], turn_ops: list[list[str]],
                 turn_edits: list[list[dict]], conv_ops: list[str], seed: int, attempt: int) -> dict:
    it = copy.deepcopy({k: v for k, v in parent.items() if not k.startswith("_")})
    it["id"] = f"noise-{parent['id']}-{level}"
    used = sorted({o for ops in turn_ops for o in ops}, key=O.ORDER.index)
    it["tags"] = tags_for(parent["tags"], used)
    for t, q in zip(it["turns"], turn_qs):
        t["q"] = q
    pp = parent.get("provenance") or {}
    it["provenance"] = {
        "author": "agent:eval-noise",
        "kind": "variant",
        "gold_sql_b_agrees": pp.get("gold_sql_b_agrees"),
        "reviewed_by": pp.get("reviewed_by"),
        "created_at": "2026-12-24",
        "version": "v1.0",
        "seed": seed,
        "parent": parent["id"],
        "parent_file": file,
        "parent_hash": item_hash(parent),
        "parent_version": pp.get("version"),
        "noise": {"level": level, "operators": used, "chosen": conv_ops, "turn_operators": turn_ops,
                  "edits": turn_edits, "attempt": attempt},
        "meaning_check": None,
    }
    return it


def noise_turn(q: str, db: int, ops: list[str], level: str, rng: random.Random, allowed: set[str]):
    noisy, edits, used = O.apply_ops(q, db, ops, level, rng)
    if not used or V.check(q, noisy, edits):
        for fb in FALLBACK:
            if fb not in allowed or fb in ops or not O.compatible(ops + [fb]):
                continue
            n2, e2, u2 = O.apply_ops(q, db, ops + [fb], level, rng)
            if u2 and not V.check(q, n2, e2):
                return n2, e2, u2
        return noisy, edits, used
    return noisy, edits, used


def make_single(parent: dict, file: str, level: str, usage: Usage, allowed: set[str], stats: Counter) -> dict | None:
    q, db = parent["turns"][0]["q"], parent["db_id"]
    for attempt in range(MAX_ATTEMPTS):
        seed = seed_of(parent["id"], level, attempt)
        rng = random.Random(seed)
        cands = [o for o in O.applicable(q, db, level, seed) if o in allowed]
        ops = choose_ops(cands, level, usage, rng)
        if len(ops) < LEVEL_K[level][0]:
            stats["too_few_ops"] += 1
            continue
        noisy, edits, used = O.apply_ops(q, db, ops, level, rng)
        if set(used) != set(ops):
            stats["op_no_effect"] += 1
            continue
        if V.check(q, noisy, edits):
            stats["invariant_retry"] += 1
            continue
        for o in used:
            usage.n[o] += 1
        stats["attempts_" + str(min(attempt, 3))] += 1
        return variant_item(parent, file, level, [noisy], [used], [edits], ops, seed, attempt)
    stats["gave_up"] += 1
    return None


def make_conversation(parent: dict, file: str, level: str, usage: Usage, allowed: set[str], stats: Counter) -> dict | None:
    db = parent["db_id"]
    qs = [t["q"] for t in parent["turns"]]
    for attempt in range(MAX_ATTEMPTS):
        seed = seed_of(parent["id"], level, attempt)
        rng = random.Random(seed)
        share = Counter()
        for k, q in enumerate(qs):
            for o in O.applicable(q, db, level, seed_of(parent["id"], level, attempt, k)):
                share[o] += 1
        cands = [o for o in share if o in allowed and share[o] >= max(1, len(qs) // 3)]
        ops = choose_ops(cands, level, usage, rng, prefer={o: share[o] / len(qs) for o in cands})
        if len(ops) < LEVEL_K[level][0]:
            stats["too_few_ops"] += 1
            continue
        out_q, out_ops, out_edits, ok = [], [], [], True
        for k, q in enumerate(qs):
            trng = random.Random(seed_of(parent["id"], level, attempt, k))
            noisy, edits, used = noise_turn(q, db, ops, level, trng, allowed)
            if not used or V.check(q, noisy, edits):
                ok = False
                break
            out_q.append(noisy)
            out_ops.append(used)
            out_edits.append(edits)
        if not ok:
            stats["invariant_retry"] += 1
            continue
        if set(ops) - {o for ops_t in out_ops for o in ops_t}:  # every chosen operator must show on some turn
            stats["chosen_unused"] += 1
            continue
        for ops_t in out_ops:
            for o in ops_t:
                usage.n[o] += 1
        stats["attempts_" + str(min(attempt, 3))] += 1
        return variant_item(parent, file, level, out_q, out_ops, out_edits, ops, seed, attempt)
    stats["gave_up"] += 1
    return None


# ---------------------------------------------------------------- one split
def plan_split(split: str) -> list[list]:
    """Jobs [set, parent id, level] of a split: stratified sample, two levels per single-turn parent (rotating level
    pairs), one level per memory conversation (rotating)."""
    jobs: list[list] = []
    for sname, cfg in SETS.items():
        parents = load(cfg["files"][split])
        rng = random.Random(seed_of("sample", sname, split))
        if cfg["kind"] == "single":
            chosen = stratified([c for c in parents if eligible_single(c)], cfg["parents"], rng)
            order = list(chosen)
            rng.shuffle(order)
            for k, c in enumerate(order):
                for level in LEVEL_PAIRS[k % len(LEVEL_PAIRS)]:
                    jobs.append([sname, c["id"], level])
        else:
            chosen = pick_conversations([c for c in parents if eligible_conv(c)], cfg["turns"], cfg["max_len"], rng)
            order = list(chosen)
            rng.shuffle(order)
            for k, c in enumerate(order):
                jobs.append([sname, c["id"], O.LEVELS[k % 3]])
    names = list(SETS)
    jobs.sort(key=lambda j: (names.index(j[0]), j[1], O.LEVELS.index(j[2])))
    return jobs


def pools(split: str) -> dict[str, int]:
    out = {}
    for sname, cfg in SETS.items():
        parents = load(cfg["files"][split])
        ok = eligible_single if cfg["kind"] == "single" else eligible_conv
        out[sname] = sum(ok(c) for c in parents)
    return out


def build_split(split: str, jobs: list[list], allowed_ops: set[str], allowed_levels: set[str]) -> tuple[list[dict], dict]:
    usage = Usage()
    stats: Counter = Counter()
    out: list[dict] = []
    by_set = {s: {c["id"]: c for c in load(cfg["files"][split])} for s, cfg in SETS.items()}
    for sname, pid, level in jobs:
        cfg = SETS[sname]
        parent = by_set[sname].get(pid)
        if parent is None:
            stats["parent_missing"] += 1
            continue
        if level not in allowed_levels:
            stats["level_not_allowed"] += 1
            continue
        make = make_single if cfg["kind"] == "single" else make_conversation
        v = make(parent, cfg["files"][split], level, usage, allowed_ops, stats)
        if v:
            v["provenance"]["noise"]["set"] = sname
            out.append(v)
    return out, {"stats": dict(stats), "usage": dict(usage.n)}


# ---------------------------------------------------------------- meaning check (dev, by hand)
def turn_keys(it: dict) -> list[str]:
    return [f"{it['id']}#t{k}" for k in range(len(it["turns"]))]


def apply_meaning_check(items: list[dict], review: dict) -> tuple[list[dict], dict]:
    """Apply the hand review of dev variants: every turn key must be reviewed on the exact text generated (sha8);
    verdict pass | fix (q replaced by the reviewer's text) | drop (conversation removed). Returns kept items and the
    pass rates per operator and level (first pass = generated text without any fix)."""
    reviewed = review.get("reviewed", {})
    verdicts = review.get("exceptions", {})
    stale, missing = [], []
    kept = []
    per_op, per_level = Counter(), Counter()
    fail_op, fail_level = Counter(), Counter()
    n_fix = n_drop = 0
    for it in items:
        lvl = it["provenance"]["noise"]["level"]
        drop = False
        status = []
        for k, key in enumerate(turn_keys(it)):
            q = it["turns"][k]["q"]
            ops_t = it["provenance"]["noise"]["turn_operators"][k]
            for o in ops_t:
                per_op[o] += 1
            per_level[lvl] += 1
            if key not in reviewed:
                missing.append(key)
                status.append("unreviewed")
                continue
            if reviewed[key] != sha8(q):
                stale.append(key)
                status.append("stale")
                continue
            v = verdicts.get(key)
            if not v:
                status.append("pass")
                continue
            blame = v.get("blame") or ops_t
            for o in (blame if isinstance(blame, list) else [blame]):
                fail_op[o] += 1
            fail_level[lvl] += 1
            if v["verdict"] == "fix":
                it["turns"][k]["q"] = v["q"]
                it["provenance"]["noise"].setdefault("hand_fixed_turns", []).append(k)
                status.append("fixed")
                n_fix += 1
            elif v["verdict"] == "drop":
                drop = True
                status.append("dropped")
                n_drop += 1
        it["provenance"]["meaning_check"] = ("pass" if all(s == "pass" for s in status)
                                             else "fixed" if "fixed" in status and not drop else
                                             "dropped" if drop else "incomplete")
        if not drop:
            kept.append(it)
    rates = {"operators": {o: {"turns": per_op[o], "failed": fail_op[o],
                               "pass_rate": round(1 - fail_op[o] / per_op[o], 4) if per_op[o] else None}
                           for o in O.ORDER},
             "levels": {lv: {"turns": per_level[lv], "failed": fail_level[lv],
                             "pass_rate": round(1 - fail_level[lv] / per_level[lv], 4) if per_level[lv] else None}
                        for lv in O.LEVELS},
             "turns": sum(per_level.values()), "fixed_turns": n_fix, "dropped_turns": n_drop,
             "missing": missing, "stale": stale}
    return kept, rates
