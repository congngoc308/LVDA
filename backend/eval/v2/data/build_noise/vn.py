"""Vietnamese orthography helpers for the noise generator: tone and vowel marks, Telex and VNI keystrokes, keyboard.

Eval data only: nothing here is used by the LVDA pipeline.
"""

from __future__ import annotations

import re
import unicodedata

# combining marks
TONES = {"\u0301": "s", "\u0300": "f", "\u0309": "r", "\u0303": "x", "\u0323": "j"}  # sắc huyền hỏi ngã nặng
TONE_MARK = {v: k for k, v in TONES.items()}
SHAPES = {"\u0302": "^", "\u0306": "(", "\u031b": "+"}  # circumflex â ê ô, breve ă, horn ơ ư
SHAPE_MARK = {v: k for k, v in SHAPES.items()}
VOWELS = set("aeiouyAEIOUY")


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def decompose(ch: str) -> tuple[str, str | None, str | None]:
    """(base letter, shape '^' '(' '+' or None, tone 's' 'f' 'r' 'x' 'j' or None). 'đ' is base 'd' with shape '-'."""
    if ch in "đĐ":
        return ("d" if ch == "đ" else "D"), "-", None
    d = unicodedata.normalize("NFD", ch)
    base, shape, tone = d[0], None, None
    for m in d[1:]:
        if m in TONES:
            tone = TONES[m]
        elif m in SHAPES:
            shape = SHAPES[m]
    return base, shape, tone


def compose(base: str, shape: str | None, tone: str | None) -> str:
    if shape == "-":
        return "đ" if base == "d" else "Đ"
    s = base + (SHAPE_MARK[shape] if shape else "") + (TONE_MARK[tone] if tone else "")
    return nfc(s)


def has_marks(word: str) -> bool:
    return any(decompose(c)[1] or decompose(c)[2] for c in word)


def strip_all(text: str) -> str:
    """Remove every diacritic (tone and vowel shape), đ → d."""
    return "".join(decompose(c)[0] if c.isalpha() else c for c in text)


def strip_tone(word: str) -> str:
    """Remove the tone mark only (keep â, ơ, ư, đ ...)."""
    out = []
    for c in word:
        if c.isalpha():
            b, sh, _ = decompose(c)
            out.append(compose(b, sh, None))
        else:
            out.append(c)
    return "".join(out)


def tone_of(word: str) -> tuple[int, str] | None:
    for k, c in enumerate(word):
        if c.isalpha():
            t = decompose(c)[2]
            if t:
                return k, t
    return None


def set_tone(word: str, tone: str | None) -> str:
    """Change the tone of the vowel that carries it (word must have a tone)."""
    pos = tone_of(word)
    if pos is None:
        return word
    k, _ = pos
    b, sh, _ = decompose(word[k])
    return word[:k] + compose(b, sh, tone) + word[k + 1:]


# ---------------------------------------------------------------- Telex / VNI keystroke residue
TELEX_SHAPE = {("a", "^"): "aa", ("e", "^"): "ee", ("o", "^"): "oo", ("a", "("): "aw", ("o", "+"): "ow", ("u", "+"): "uw",
               ("d", "-"): "dd"}
VNI_SHAPE = {"^": "6", "(": "8", "+": "7", "-": "9"}
VNI_TONE = {"s": "1", "f": "2", "r": "3", "x": "4", "j": "5"}


def _case(src: str, out: str) -> str:
    """Keystrokes for one letter, in the case the letter was typed."""
    return out.upper() if src.isupper() else out


def to_telex(word: str) -> str:
    """Keystrokes of a Telex typist whose IME did not convert: 'tháng' → 'thangs', 'năm' → 'nawm', 'được' → 'dduowcj'."""
    out, tone = [], None
    low = word.lower()
    k = 0
    while k < len(word):
        c = word[k]
        b, sh, t = decompose(c)
        tone = tone or t
        # 'ươ' is typed 'uow' by most Telex users
        if low[k:k + 2] in ("ươ",) or (decompose(low[k])[:2] == ("u", "+") and k + 1 < len(word)
                                       and decompose(low[k + 1])[:2] == ("o", "+")):
            t2 = decompose(word[k + 1])[2]
            tone = tone or t2
            out.append(_case(c, "u") + _case(word[k + 1], "o") + "w")
            k += 2
            continue
        if sh:
            out.append(_case(c, TELEX_SHAPE.get((b.lower(), sh), b.lower())))
        else:
            out.append(b)
        k += 1
    s = "".join(out)
    return s + ({"s": "s", "f": "f", "r": "r", "x": "x", "j": "j"}[tone] if tone else "")


def to_vni(word: str) -> str:
    """Keystrokes of a VNI typist whose IME did not convert: digits right after the marked letter ('tháng' → 'tha1ng')."""
    out = []
    for c in word:
        b, sh, t = decompose(c)
        out.append(b)
        if sh:
            out.append(VNI_SHAPE[sh])
        if t:
            out.append(VNI_TONE[t])
    return "".join(out)


# ---------------------------------------------------------------- QWERTY neighbours (letters only)
_ROWS = ["qwertyuiop", "asdfghjkl", "zxcvbnm"]
NEIGHBOURS: dict[str, str] = {}
for r, row in enumerate(_ROWS):
    for c, ch in enumerate(row):
        near = set()
        for dr in (-1, 0, 1):
            rr = r + dr
            if 0 <= rr < len(_ROWS):
                for dc in (-1, 0, 1):
                    cc = c + dc + (0 if dr == 0 else (0 if dr < 0 else -0))
                    if 0 <= cc < len(_ROWS[rr]) and (rr, cc) != (r, c):
                        near.add(_ROWS[rr][cc])
        NEIGHBOURS[ch] = "".join(sorted(near))


# ---------------------------------------------------------------- Vietnamese syllable shape (accent-insensitive)
# onset + vowel nucleus + optional coda, on the plain form. Loose on purpose: anything that could be a real syllable
# passes, so a typo that still passes is treated as a possible other word and not used.
_ONSET = r"(?:ngh|ng|gh|gi|kh|nh|ph|qu|th|tr|ch|[bcdghklmnprstvx])?"
_NUCLEUS = (r"(?:oai|oay|oao|oeo|uay|uoi|uou|uya|uye|uyu|ieu|yeu|ai|ao|au|ay|eo|eu|ia|ie|iu|oa|oe|oi|oo|ua|ue|ui|uo|uu|"
            r"uy|ya|ye|a|e|i|o|u|y)")
_CODA = r"(?:ch|ng|nh|[cmnpt])?"
SYLLABLE = re.compile(rf"^{_ONSET}{_NUCLEUS}{_CODA}$")


def is_syllable(word: str) -> bool:
    return bool(SYLLABLE.match(strip_all(nfc(word)).lower()))
