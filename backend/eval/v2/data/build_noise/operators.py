"""Named noise operators over a segmented question (eval data only, never used by the LVDA pipeline).

A question is cut into segments: free text, entities (state codes, cities, payment types, categories, holidays),
codes (all-caps acronyms), identifiers and quoted strings, dates and numbers. Each operator only touches the
segment kinds it is allowed to touch, so numbers, periods, entity identities and negations survive by construction:

| kind   | touched by |
|--------|------------|
| text   | every text operator |
| done   | words already rewritten by an operator: casing and diacritics only |
| entity | entity_variant, casing, strip/drop diacritics |
| code   | entity_variant (case only) |
| date   | date_number_format (value-preserving rendering), casing, strip/drop diacritics |
| num    | nothing |
| ident  | nothing (identifiers, quoted strings) |

Every operator returns the list of edits it made ({op, from, to, kind?}); an empty list means it did not apply.
"""

from __future__ import annotations

import copy
import random
import re
from dataclasses import dataclass, field

import lexicon as L
import vn

WORD = re.compile(r"[^\W\d_]+")
LEVELS = ("light", "medium", "heavy")


@dataclass
class Seg:
    text: str
    kind: str
    meta: dict = field(default_factory=dict)


# ================================================================ dates and numbers: detection and renderings
ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV"}


def _yy(y: int) -> str:
    return f"{y % 100:02d}"


def _num(s: str) -> str:
    return s


def r_month_year(m, y):
    return [f"t{m}/{_yy(y)}", f"th{m}/{y}", f"thg {m}/{y}", f"{m}/{y}", f"{m}-{y}", f"T{m}.{y}", f"tháng {m} năm {y}",
            f"tháng {m:02d}/{y}", f"tháng {m}/{_yy(y)}", f"thg{m} {y}"]


def r_quarter_year(q, y):
    return [f"q{q}/{_yy(y)}", f"Q{q} {y}", f"Q{q}/{y}", f"quý {ROMAN[q]}/{y}", f"quí {q}/{y}", f"q{q} {y}",
            f"quý {q} năm {y}"]


def r_dmy(d, m, y):
    return [f"{d}-{m}-{y}", f"{d}.{m}.{y}", f"{d}/{m}/{_yy(y)}", f"{d:02d}/{m:02d}/{y}", f"{d}/{m}/{y}"]


def r_dm(d, m):
    return [f"{d}/{m}", f"{d:02d}/{m:02d}", f"{d}-{m}"]


def r_quarter(q):
    return [f"q{q}", f"Q{q}", f"quý {ROMAN[q]}", f"quí {q}"]


def r_month(m):
    return [f"t{m}", f"th{m}", f"thg {m}", f"tháng {m:02d}"]


def r_year(y):
    return [f"năm {_yy(y)}", f"{y}"]


def r_million(n):
    return [f"{n}tr", f"{n} củ", f"{n} tr"]


def r_billion(n):
    return [f"{n} tỉ", f"{n} tỏi", f"{n}ty"]


def r_vnd(v: int):
    out = []
    if v % 1000 == 0:
        k = v // 1000
        out += [f"{k}k", f"{k} nghìn", f"{k} ngàn", f"{v}đ"]
    elif v % 100 == 0 and v < 1_000_000:
        out += [f"{v // 1000}k{(v % 1000) // 100}", f"{v}"]
    return out


def r_brl(n):
    return [f"R${n}", f"{n} real", f"{n}brl"]


def r_percent(n):
    return [f"{n} %", f"{n} phần trăm"]


def r_plus(n, w):
    return [f">= {n} {w}", f"{n}+ {w}", f">={n} {w}"]


def r_above(n):
    return [f"> {n}", f">{n}", f"hơn {n}"]


def r_below(n):
    return [f"< {n}", f"<{n}"]


def r_top(n):
    return [f"top{n}", f"top-{n}"]


def r_hour(n):
    return [f"{n}h", f"{n} tiếng", f"{n}giờ"]


I = re.IGNORECASE
DATE_PATTERNS = [
    ("dmy", re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})/(\d{4})(?!\d)"), lambda g: r_dmy(int(g[0]), int(g[1]), int(g[2]))),
    ("month_year", re.compile(r"tháng\s*(\d{1,2})\s*(?:/|-|\s+năm\s+)\s*(\d{4})(?!\d)", I),
     lambda g: r_month_year(int(g[0]), int(g[1]))),
    ("quarter_year", re.compile(r"quý\s*([1-4])\s*(?:/|-|\s+năm\s+)\s*(\d{4})(?!\d)", I),
     lambda g: r_quarter_year(int(g[0]), int(g[1]))),
    ("month_year_bare", re.compile(r"(?<![\d/.\-])(\d{1,2})/(\d{4})(?!\d)"), lambda g: r_month_year(int(g[0]), int(g[1]))),
    ("dm", re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])"), lambda g: r_dm(int(g[0]), int(g[1]))),
    ("quarter", re.compile(r"quý\s*([1-4])(?![\d/])", I), lambda g: r_quarter(int(g[0]))),
    ("month", re.compile(r"tháng\s*(\d{1,2})(?![\d/])", I), lambda g: r_month(int(g[0]))),
    ("year", re.compile(r"năm\s+(\d{4})(?!\d)", I), lambda g: r_year(int(g[0]))),
    ("million", re.compile(r"(\d+(?:[.,]\d+)?)\s*triệu", I), lambda g: r_million(g[0])),
    ("billion", re.compile(r"(\d+(?:[.,]\d+)?)\s*tỷ", I), lambda g: r_billion(g[0])),
    ("vnd", re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{3})+)\s*(?:đồng|vnđ|đ)?(?![\w.])", I),
     lambda g: r_vnd(int(g[0].replace(".", "")))),
    ("brl", re.compile(r"(\d+(?:[.,]\d+)?)\s*BRL"), lambda g: r_brl(g[0])),
    ("percent", re.compile(r"(\d+(?:[.,]\d+)?)\s*%"), lambda g: r_percent(g[0])),
    ("plus", re.compile(r"(?:từ\s+)?(\d+)\s+([^\W\d_]+)\s+trở lên", I), lambda g: r_plus(g[0], g[1])),
    ("above", re.compile(r"trên\s+(\d+)(?![\d/.,])", I), lambda g: r_above(g[0])),
    ("below", re.compile(r"dưới\s+(\d+)(?![\d/.,])", I), lambda g: r_below(g[0])),
    ("top", re.compile(r"top\s+(\d+)(?!\d)", I), lambda g: r_top(g[0])),
    ("hour", re.compile(r"(\d+)\s+giờ", I), lambda g: r_hour(g[0])),
]
NUM = re.compile(r"\d+(?:[.,]\d+)*")


# ================================================================ segmentation
def entity_table(db_id: int) -> dict[str, list[str]]:
    return L.OLIST_ENTITIES if db_id == 1 else L.RETAIL_ENTITIES


def segment(q: str, db_id: int) -> list[Seg]:
    q = vn.nfc(q)
    owner: list[int | None] = [None] * len(q)
    spans: list[tuple[int, int, str, dict]] = []

    def claim(a: int, b: int, kind: str, meta: dict) -> None:
        if a >= b or any(owner[k] is not None for k in range(a, b)):
            return
        spans.append((a, b, kind, meta))
        for k in range(a, b):
            owner[k] = len(spans) - 1

    for m in re.finditer(r"'[^']*'|\"[^\"]*\"|`[^`]*`", q):
        claim(m.start(), m.end(), "ident", {})
    ents = entity_table(db_id)
    for name in sorted(ents, key=len, reverse=True):
        for m in re.finditer(r"(?<!\w)" + re.escape(name) + r"(?!\w)", q, re.IGNORECASE):
            claim(m.start(), m.end(), "entity", {"entity": name})
    for m in re.finditer(r"(?<![\w.])([A-Z]{2,6})(?![\w.])", q):
        claim(m.start(), m.end(), "code", {"code": m.group(1)})
    for m in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+|(?<!\w)[A-Za-z0-9]*_[A-Za-z0-9_]+(?!\w)", q):
        claim(m.start(), m.end(), "ident", {})
    for name, rx, render in DATE_PATTERNS:
        for m in rx.finditer(q):
            claim(m.start(), m.end(), "date", {"type": name, "groups": list(m.groups()), "orig": m.group(0)})
    for m in NUM.finditer(q):
        claim(m.start(), m.end(), "num", {})
    segs: list[Seg] = []
    k = 0
    while k < len(q):
        o = owner[k]
        if o is None:
            j = k
            while j < len(q) and owner[j] is None:
                j += 1
            segs.append(Seg(q[k:j], "text"))
            k = j
        else:
            a, b, kind, meta = spans[o]
            segs.append(Seg(q[a:b], kind, dict(meta)))
            k = b
    return segs


def render(segs: list[Seg]) -> str:
    s = "".join(x.text for x in segs)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


# ================================================================ helpers
def _low(w: str) -> str:
    return vn.nfc(w).lower()


def _has_code(segs: list[Seg], code: str) -> bool:
    return any(s.kind in ("code", "entity") and vn.strip_all(s.text).lower() in (code.lower(), "sao paulo", "são paulo")
               for s in segs)


def _neighbour_kind(segs: list[Seg], si: int, a: int, b: int, side: str) -> str:
    """Kind of the segment right before (side='prev') or after ('next') the span [a, b) of segment si, skipping
    whitespace; 'text' when other text is in between."""
    seg = segs[si]
    if side == "next":
        rest = seg.text[b:]
        if rest.strip():
            return "text"
        return segs[si + 1].kind if si + 1 < len(segs) else "end"
    before = seg.text[:a]
    if before.strip():
        return "text"
    return segs[si - 1].kind if si > 0 else "start"


def _next_word(segs: list[Seg], si: int, b: int) -> str:
    m = WORD.search(segs[si].text, b)
    if m and not segs[si].text[b:m.start()].strip(" "):
        return _low(m.group(0))
    return ""


def _prev_word(segs: list[Seg], si: int, a: int) -> str:
    ws = list(WORD.finditer(segs[si].text[:a]))
    if ws and not segs[si].text[ws[-1].end():a].strip(" "):
        return _low(ws[-1].group(0))
    return ""


NEAR_NUM = ("num", "date")


def _plain_set(words_: set[str]) -> set[str]:
    return {vn.strip_all(w).lower() for w in words_}


# accent-insensitive copies: an earlier operator may already have stripped the word ('mới' -> 'moi')
NEGATION_PLAIN = _plain_set(L.NEGATION)
NUMBER_PLAIN = _plain_set(L.NUMBER_WORDS - {"năm", "tỉ", "tỷ"})
DATE_UNITS_PLAIN = _plain_set(L.DATE_UNITS)
CRITICAL_PLAIN = _plain_set(L.CRITICAL)


def protected(segs: list[Seg], si: int, a: int, b: int, strict: bool) -> bool:
    """Is the word [a, b) of text segment si off-limits? strict: operators that can land on another real word.
    Compared accent-insensitively, so a word an earlier operator stripped of its diacritics stays protected."""
    w = _low(segs[si].text[a:b])
    p = vn.strip_all(w)
    if w in L.NEGATION or p in NEGATION_PLAIN:
        return True
    if w in L.NUMBER_WORDS or p in NUMBER_PLAIN or p in ("ti", "ty"):
        if p in ("ti", "ty") and vn.strip_all(_next_word(segs, si, b)) in ("le", "trong"):
            pass
        elif p != "nam":
            return True
    if p in DATE_UNITS_PLAIN and (_neighbour_kind(segs, si, a, b, "next") in NEAR_NUM
                                  or _neighbour_kind(segs, si, a, b, "prev") in NEAR_NUM):
        return True
    if strict and (w in L.CRITICAL or p in CRITICAL_PLAIN or p in DATE_UNITS_PLAIN):
        return True
    return False


def words(segs: list[Seg], kinds=("text",), pred=None):
    out = []
    for si, s in enumerate(segs):
        if s.kind not in kinds:
            continue
        for m in WORD.finditer(s.text):
            if pred is None or pred(segs, si, m):
                out.append((si, m.start(), m.end()))
    return out


def replace_span(segs: list[Seg], si: int, a: int, b: int, new: str, kind: str = "done") -> None:
    seg = segs[si]
    parts = []
    if seg.text[:a]:
        parts.append(Seg(seg.text[:a], seg.kind, dict(seg.meta)))
    if new:
        parts.append(Seg(new, kind, {}))
    if seg.text[b:]:
        parts.append(Seg(seg.text[b:], seg.kind, dict(seg.meta)))
    segs[si:si + 1] = parts


def _count(level: str, rng: random.Random, light=(1, 1), medium=(1, 2), heavy=(2, 3)) -> int:
    lo, hi = {"light": light, "medium": medium, "heavy": heavy}[level]
    return rng.randint(lo, hi)


def _match_case(src: str, new: str) -> str:
    if src.isupper() and len(src) > 1:
        return new.upper()
    if src[:1].isupper() and new[:1].islower():
        return new[:1].upper() + new[1:]
    return new


# ================================================================ phrase operators
def _phrase_matches(segs: list[Seg], table: dict[str, list[str]], extra_ok=None):
    """Non-overlapping whole-word occurrences of the table's phrases in text segments, longest phrase first."""
    found = []
    for si, s in enumerate(segs):
        if s.kind != "text":
            continue
        taken = [False] * len(s.text)
        for ph in sorted(table, key=len, reverse=True):
            for m in re.finditer(r"(?<!\w)" + re.escape(ph) + r"(?!\w)", vn.nfc(s.text), re.IGNORECASE):
                if any(taken[m.start():m.end()]):
                    continue
                if extra_ok is not None and not extra_ok(segs, si, m, ph):
                    continue
                for k in range(m.start(), m.end()):
                    taken[k] = True
                found.append((si, m.start(), m.end(), ph))
    return found


def _apply_phrases(segs, rng, n, table, op, extra_ok=None, kind="done"):
    edits = []
    for _ in range(n):
        cands = _phrase_matches(segs, table, extra_ok)
        if not cands:
            break
        si, a, b, ph = rng.choice(cands)
        src = segs[si].text[a:b]
        new = rng.choice(table[ph])
        new = _match_case(src, new) if op != "english_mix" else new
        replace_span(segs, si, a, b, new, kind)
        edits.append({"op": op, "from": src, "to": new})
    return edits


def _abbrev_ok(segs, si, m, ph):
    if ph == "sản phẩm" and _has_code(segs, "SP"):
        return False
    if ph in ("không", "mình", "tháng") and (_neighbour_kind(segs, si, m.start(), m.end(), "prev") in NEAR_NUM
                                            or _neighbour_kind(segs, si, m.start(), m.end(), "next") in NEAR_NUM):
        return False
    return True


ABBREV_TABLE = dict(L.ABBREV)
ABBREV_TABLE["so với"] = ["so vs", "vs"]


def op_abbrev_teencode(segs, rng, level):
    n = _count(level, rng, light=(1, 2), medium=(2, 3), heavy=(3, 5))
    return _apply_phrases(segs, rng, n, ABBREV_TABLE, "abbrev_teencode", _abbrev_ok)


def _english_ok(segs, si, m, ph):
    return True


def op_english_mix(segs, rng, level):
    n = _count(level, rng, light=(1, 1), medium=(1, 2), heavy=(2, 3))
    return _apply_phrases(segs, rng, n, L.ENGLISH, "english_mix", _english_ok)


def _drop_ok(segs, si, m, ph):
    if ph in L.DROP_BEFORE_DATE:
        return _neighbour_kind(segs, si, m.start(), m.end(), "next") == "date"
    if ph in L.DROP_BEFORE_ENTITY:
        return _neighbour_kind(segs, si, m.start(), m.end(), "next") in ("entity", "code")
    if ph in ("có", "được") and _prev_word(segs, si, m.start()) in L.NEGATION:
        return False
    return True


DROP_TABLE = {p: [""] for p in L.DROPPABLE + L.DROP_BEFORE_DATE + L.DROP_BEFORE_ENTITY}


def op_telegraphic(segs, rng, level):
    n = _count(level, rng, light=(1, 2), medium=(2, 3), heavy=(3, 6))
    total_words = len(words(segs, kinds=("text", "done", "entity", "date")))
    edits = []
    for _ in range(n):
        if total_words - len(edits) <= 3:
            break
        e = _apply_phrases(segs, rng, 1, DROP_TABLE, "telegraphic", _drop_ok, kind="done")
        if not e:
            break
        e[0]["to"] = ""
        edits += e
    return edits


# ================================================================ entity, date and number operators
def op_entity_variant(segs, rng, level):
    cands = [k for k, s in enumerate(segs) if s.kind in ("entity", "code")]
    if not cands:
        return []
    n = 1 if level == "light" else len(cands) if level == "heavy" else min(2, len(cands))
    edits = []
    for k in rng.sample(cands, min(n, len(cands))):
        s = segs[k]
        if s.kind == "code":
            opts = [s.text.lower()]
        else:
            opts = [v for v in entity_table_any(s.meta.get("entity", s.text)) if v != s.text]
        opts = [o for o in opts if o != s.text]
        if not opts:
            continue
        new = rng.choice(opts)
        edits.append({"op": "entity_variant", "from": s.text, "to": new})
        s.text = new
        s.meta["varied"] = True
    return edits


def entity_table_any(name: str) -> list[str]:
    for tab in (L.OLIST_ENTITIES, L.RETAIL_ENTITIES):
        for k, v in tab.items():
            if k.lower() == name.lower():
                return v
    return []


RENDER = {name: render_fn for name, _, render_fn in DATE_PATTERNS}


def op_date_number_format(segs, rng, level):
    cands = []
    for k, s in enumerate(segs):
        if s.kind == "date" and not s.meta.get("rendered"):
            opts = [o for o in RENDER[s.meta["type"]](s.meta["groups"]) if o.lower() != s.text.lower()]
            if opts:
                cands.append((k, opts))
    if not cands:
        return []
    n = 1 if level != "heavy" else len(cands)
    edits = []
    for k, opts in rng.sample(cands, min(n, len(cands))):
        s = segs[k]
        new = rng.choice(opts)
        edits.append({"op": "date_number_format", "from": s.text, "to": new, "kind": s.meta["type"]})
        s.text = new
        s.meta["rendered"] = True
    return edits


# ================================================================ letter-level operators on free text
def _strict_pred(min_len=2):
    def pred(segs, si, m):
        return len(m.group(0)) >= min_len and not protected(segs, si, m.start(), m.end(), strict=True)
    return pred


def _loose_pred(segs, si, m):
    return not protected(segs, si, m.start(), m.end(), strict=False)


def _word_op(segs, rng, n, pred, fn, op, kinds=("text",)):
    edits = []
    for _ in range(n):
        cands = []
        for si, a, b in words(segs, kinds, None):
            m = WORD.match(segs[si].text, a)
            if m and m.end() == b and pred(segs, si, m):
                new = fn(segs[si].text[a:b], rng, dry=True)
                if new and new != segs[si].text[a:b]:
                    cands.append((si, a, b))
        if not cands:
            break
        si, a, b = rng.choice(cands)
        src = segs[si].text[a:b]
        new = fn(src, rng, dry=False)
        replace_span(segs, si, a, b, new)
        edits.append({"op": op, "from": src, "to": new})
    return edits


def _wrong_tone(w, rng, dry):
    t = vn.tone_of(w)
    if not t or t[1] not in ("r", "x", "j"):
        return None
    other = [x for x in ("r", "x", "j") if x != t[1]]
    return vn.set_tone(w, other[0] if dry else rng.choice(other))


def op_wrong_tone(segs, rng, level):
    return _word_op(segs, rng, _count(level, rng, (1, 1), (1, 2), (2, 2)), _strict_pred(2), _wrong_tone, "wrong_tone")


def _telex(w, rng, dry):
    return vn.to_telex(w) if vn.has_marks(w) else None


def _vni(w, rng, dry):
    return vn.to_vni(w) if vn.has_marks(w) else None


def _not_number_word(segs, si, m):
    """Telex/VNI residue may hit a negation ('khoong' still reads 'không') but never a number word."""
    w = _low(m.group(0))
    return w in L.NEGATION or (w not in L.NUMBER_WORDS and not protected(segs, si, m.start(), m.end(), strict=False))


def op_telex_residue(segs, rng, level):
    return _word_op(segs, rng, _count(level, rng, (1, 1), (1, 2), (2, 3)), _not_number_word, _telex, "telex_residue")


def op_vni_residue(segs, rng, level):
    return _word_op(segs, rng, _count(level, rng, (1, 1), (1, 1), (1, 2)), _not_number_word, _vni, "vni_residue")


CONSONANTS = set("bcdfghjklmnpqrstvwxz")


def _keyboard(w, rng, dry):
    pos = [k for k, c in enumerate(w) if k > 0 and c.lower() in CONSONANTS]  # a first-letter slip hides the word
    if not pos:
        return None
    k = pos[0] if dry else rng.choice(pos)
    c = w[k]
    near = vn.NEIGHBOURS.get(c.lower(), "")
    if not near:
        return None
    outs = [w[:k] + (x.upper() if c.isupper() else x) + w[k + 1:] for x in near]
    outs = [o for o in outs if not vn.is_syllable(o)]  # a slip that makes another syllable could be another word
    if not outs:
        return None
    return outs[0] if dry else rng.choice(outs)


def op_keyboard_typo(segs, rng, level):
    return _word_op(segs, rng, _count(level, rng, (1, 1), (1, 2), (1, 2)), _strict_pred(3), _keyboard, "keyboard_typo")


def _letter_edits(w: str) -> list[tuple[str, str]]:
    out = []
    if len(w) >= 4:
        out += [("drop", w[:k] + w[k + 1:]) for k in range(1, len(w))]
    if len(w) >= 2:
        out += [("double", w[:k + 1] + w[k] + w[k + 1:]) for k in range(len(w))]
    if len(w) >= 3:
        out += [("swap", w[:k] + w[k + 1] + w[k] + w[k + 2:]) for k in range(1, len(w) - 1) if w[k] != w[k + 1]]
    # the result must not be another possible syllable ('bang' -> 'ban', 'ngày' -> 'này' are not typos but other words)
    return [(kind, o) for kind, o in out if o != w and not vn.is_syllable(o)]


def _letter_edit(w, rng, dry):
    opts = _letter_edits(w)
    if not opts:
        return None
    if dry:
        return opts[0][1]
    kinds = sorted({k for k, _ in opts})
    kind = rng.choice(kinds)
    return rng.choice([o for k, o in opts if k == kind])


def op_letter_edit(segs, rng, level):
    return _word_op(segs, rng, _count(level, rng, (1, 1), (1, 2), (1, 2)), _strict_pred(3), _letter_edit, "letter_edit")


PHONETIC_I_Y = re.compile(r"^(k|l|m|t|h|s|qu|ph|v|n|b|d|tr|ch)([iy])$")


def _phonetic(w, rng, dry):
    low = _low(w)
    base = vn.strip_all(low)
    if base == "nam":  # 'năm' -> 'lăm' would write a number word
        return None
    opts = []
    if low.startswith("tr"):
        opts.append("ch" + w[2:])
    elif low.startswith("ch"):
        opts.append("tr" + w[2:])
    if low.startswith("s") and not low.startswith("sh"):
        opts.append("x" + w[1:])
    elif low.startswith("x"):
        opts.append("s" + w[1:])
    if low.startswith("gi") and len(low) > 2:
        opts.append("d" + w[2:])
    elif low.startswith("r"):
        opts.append("d" + w[1:])
    elif low.startswith("v"):
        opts.append("d" + w[1:])
    elif low.startswith("d") and len(low) > 1 and vn.decompose(low[1])[:2] == ("u", "+"):
        opts.append("gi" + w[1:])
    if low.startswith("l"):
        opts.append("n" + w[1:])
    elif low.startswith("n") and not low.startswith(("ng", "nh")):
        opts.append("l" + w[1:])
    m = PHONETIC_I_Y.match(base)
    if m:
        k = len(m.group(1))
        b, sh, t = vn.decompose(w[k])
        nb = "y" if b.lower() == "i" else "i"
        opts.append(w[:k] + vn.compose(nb.upper() if b.isupper() else nb, sh, t))
    opts = [o if not w[:1].isupper() else o[:1].upper() + o[1:] for o in opts]
    opts = [o for o in opts if o != w and _low(o) not in L.NUMBER_WORDS and _low(o) not in L.NEGATION]
    if not opts:
        return None
    return opts[0] if dry else rng.choice(opts)


def op_phonetic(segs, rng, level):
    return _word_op(segs, rng, _count(level, rng, (1, 1), (1, 2), (2, 3)), _strict_pred(2), _phonetic, "phonetic")


COMPOUNDS = ["doanh thu", "đơn hàng", "khách hàng", "bao nhiêu", "trung bình", "thanh toán", "danh mục", "sản phẩm",
             "đánh giá", "vận chuyển", "người bán", "tỉ lệ", "tỷ lệ", "giao hàng", "thời gian", "hình thức", "phiếu hỗ",
             "hỗ trợ", "tài khoản", "nhân viên", "thành phố", "hóa đơn", "hoá đơn", "số lượng", "trạng thái", "so sánh",
             "phân bố", "giá trị"]


def op_merge_split(segs, rng, level):
    edits = []
    n = _count(level, rng, (1, 1), (1, 2), (2, 2))
    for _ in range(n):
        merges, pref = [], []
        for si, s in enumerate(segs):
            if s.kind != "text":
                continue
            for m in re.finditer(r"(?=([^\W\d_]+) ([^\W\d_]+))", s.text):
                a = m.start()
                w1, w2 = m.group(1), m.group(2)
                if a > 0 and (s.text[a - 1].isalpha()):
                    continue
                b = a + len(w1) + 1 + len(w2)
                if _low(w1) in L.NEGATION or _low(w2) in L.NEGATION:
                    continue
                merges.append((si, a, b, w1 + w2))
                if _low(f"{w1} {w2}") in COMPOUNDS:
                    pref.append((si, a, b, w1 + w2))
        splits = []
        for si, a, b in words(segs, ("text",), None):
            w = segs[si].text[a:b]
            if len(w) >= 5 and not protected(segs, si, a, b, strict=True):
                splits.append((si, a, b, w))
        choice = None
        if (pref or merges) and (not splits or rng.random() < 0.75):
            choice = ("merge", rng.choice(pref or merges))
        elif splits:
            choice = ("split", rng.choice(splits))
        if choice is None:
            break
        kind, (si, a, b, x) = choice
        src = segs[si].text[a:b]
        if kind == "merge":
            new = x
        else:
            k = rng.randrange(2, len(x) - 1)
            new = x[:k] + " " + x[k:]
        replace_span(segs, si, a, b, new)
        edits.append({"op": "merge_split", "from": src, "to": new, "kind": kind})
    return edits


# ================================================================ whole-question operators
MARK_KINDS = ("text", "done", "entity", "date")


def op_strip_diacritics(segs, rng, level):
    edits = []
    for s in segs:
        if s.kind in MARK_KINDS:
            new = vn.strip_all(s.text)
            if new != s.text:
                edits.append({"op": "strip_diacritics", "from": s.text, "to": new})
                s.text = new
    if not edits:
        return []
    return [{"op": "strip_diacritics", "from": "*", "to": "*", "segments": len(edits)}]


def op_drop_some_diacritics(segs, rng, level):
    p = {"light": 0.35, "medium": 0.5, "heavy": 0.65}[level]
    cands = [(si, a, b) for si, a, b in words(segs, MARK_KINDS, None) if vn.has_marks(segs[si].text[a:b])]
    if len(cands) < 2:
        return []
    k = max(1, min(len(cands) - 1, round(p * len(cands))))
    chosen = sorted(rng.sample(cands, k), reverse=True)
    edits = []
    for si, a, b in chosen:
        src = segs[si].text[a:b]
        new = vn.strip_all(src) if rng.random() < 0.7 else vn.strip_tone(src)
        if new == src:
            new = vn.strip_all(src)
        seg = segs[si]
        seg.text = seg.text[:a] + new + seg.text[b:]
        edits.append({"op": "drop_some_diacritics", "from": src, "to": new})
    return edits


CASE_KINDS = ("text", "done", "entity", "date")


def op_casing(segs, rng, level):
    modes = {"light": ["first", "one_word"], "medium": ["lower_all", "random_words", "title"],
             "heavy": ["upper_all", "mixed", "random_words"]}[level]
    before = render(segs)
    mode = rng.choice(modes)
    letters_lower = all(not c.isupper() for s in segs if s.kind in CASE_KINDS for c in s.text)
    if mode == "lower_all" and letters_lower:
        mode = "random_words"
    if mode == "first":
        for s in segs:
            if s.kind in CASE_KINDS and s.text.strip():
                t = s.text.lstrip()
                pad = s.text[:len(s.text) - len(t)]
                if t[:1].isalpha():
                    s.text = pad + (t[0].lower() if t[0].isupper() else t[0].upper()) + t[1:]
                break
    elif mode == "lower_all":
        for s in segs:
            if s.kind in CASE_KINDS:
                s.text = s.text.lower()
    elif mode == "upper_all":
        for s in segs:
            if s.kind in CASE_KINDS:
                s.text = s.text.upper()
    elif mode == "title":
        for s in segs:
            if s.kind in CASE_KINDS:
                s.text = WORD.sub(lambda m: m.group(0)[:1].upper() + m.group(0)[1:], s.text)
    else:
        ws = words(segs, CASE_KINDS, None)
        if not ws:
            return []
        n = 1 if mode == "one_word" else min(len(ws), rng.randint(2, 3))
        for si, a, b in sorted(rng.sample(ws, min(n, len(ws))), reverse=True):
            w = segs[si].text[a:b]
            if mode == "mixed":
                new = "".join(c.upper() if rng.random() < 0.5 else c.lower() for c in w)
                if new == w:
                    new = w.swapcase()
            else:
                new = w.upper() if not w.isupper() else w.lower()
            segs[si].text = segs[si].text[:a] + new + segs[si].text[b:]
    after = render(segs)
    return [{"op": "casing", "from": "*", "to": "*", "kind": mode}] if after != before else []


def op_trailing_junk(segs, rng, level):
    n = 1 if level != "heavy" else rng.randint(1, 2)
    picks = rng.sample(L.JUNK, n)
    junk = "".join(picks)
    if segs and segs[-1].kind in ("text", "done") and segs[-1].text.rstrip().endswith("?") and rng.random() < 0.5:
        segs[-1].text = segs[-1].text.rstrip()[:-1]
    segs.append(Seg(junk, "done"))
    return [{"op": "trailing_junk", "from": "", "to": junk}]


# ================================================================ registry
OPS = {
    "english_mix": op_english_mix,
    "abbrev_teencode": op_abbrev_teencode,
    "telegraphic": op_telegraphic,
    "date_number_format": op_date_number_format,
    "entity_variant": op_entity_variant,
    "phonetic": op_phonetic,
    "wrong_tone": op_wrong_tone,
    "telex_residue": op_telex_residue,
    "vni_residue": op_vni_residue,
    "drop_some_diacritics": op_drop_some_diacritics,
    "strip_diacritics": op_strip_diacritics,
    "merge_split": op_merge_split,
    "keyboard_typo": op_keyboard_typo,
    "letter_edit": op_letter_edit,
    "casing": op_casing,
    "trailing_junk": op_trailing_junk,
}
ORDER = list(OPS)  # application order
EXCLUSIVE = [{"strip_diacritics", "drop_some_diacritics"}, {"strip_diacritics", "wrong_tone"},
             {"strip_diacritics", "telex_residue"}, {"strip_diacritics", "vni_residue"}, {"telex_residue", "vni_residue"}]
# surface tags of SCHEMA.md that each operator adds to the copied item
TAG_OF = {"strip_diacritics": "no_diacritics", "drop_some_diacritics": "typo", "wrong_tone": "typo",
          "telex_residue": "typo", "vni_residue": "typo", "keyboard_typo": "typo", "letter_edit": "typo",
          "merge_split": "typo", "phonetic": "typo", "abbrev_teencode": "slang", "telegraphic": "slang",
          "trailing_junk": "slang", "english_mix": "mixed_lang", "casing": None, "entity_variant": "typo",
          "date_number_format": None}


def compatible(ops: list[str]) -> bool:
    s = set(ops)
    return not any(pair <= s for pair in EXCLUSIVE)


def apply_ops(q: str, db_id: int, ops: list[str], level: str, rng: random.Random) -> tuple[str, list[dict], list[str]]:
    """Apply the operators in ORDER; returns (noisy text, edits, operators that changed something)."""
    segs = segment(q, db_id)
    edits, used = [], []
    for name in ORDER:
        if name not in ops:
            continue
        e = OPS[name](segs, rng, level)
        if e:
            edits += e
            used.append(name)
    return render(segs), edits, used


def applicable(q: str, db_id: int, level: str, seed: int) -> list[str]:
    out = []
    for name in ORDER:
        segs = segment(q, db_id)
        if OPS[name](copy.deepcopy(segs), random.Random(seed), level):
            out.append(name)
    return out
