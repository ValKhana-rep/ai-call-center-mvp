"""S1-4c G2 stage 1: the mask for a held callback name and number (condition c).

The held values are masked in every kept turn, also the earlier ones, in the tool arguments, the
ticket text and the summaries (the caller of this module decides where). The rules:

- A name is masked as a WHOLE word, case-insensitively. "Grace" does not break "graceful",
  "disgrace" or "Gracey". Its letters may be spelled out with one to three separator characters
  (spaces, dots, commas or hyphens) between two letters, and nothing else.
- The parts of a name of up to four words are masked as whole words too (three letters or more).
  Limitation L-95: a part that is also a common word is not
  masked as a part, so "Will" of "Will Smith" stays readable, while for "May Jones" every "may" is
  masked (a date reading of "May" next to a digit is still kept).
- A month name ("May") next to a digit is a date ("May 3", "3 May 2027") and is left alone. A name
  next to a currency sign, or joined to an id by a hyphen, slash or at-sign ("HD-00123",
  "TKT-GRACE-1"), is left alone too. A plain word that equals a name ("you may call") is masked:
  over-masking is the safe direction.
- The number is masked in every grouping: digits with spaces, hyphens, dots, brackets or a plus
  sign between them, the digit words (``oh`` for zero), and ``double`` / ``triple`` before a digit
  word. The leading plus is optional. A number inside a longer id (``HD-07700900123``) is left
  alone.
- A held value that is split over neighbouring turns is masked in each part. The cross-turn
  matching is ``transcript._view_matches``, reused here instead of a second engine.
- Only the placeholder ``[redacted:code]`` is written (a kind the stored transcript already
  accepts). The transcript's other rules (booking references, digit runs) are NOT applied here, so
  ticket ids, dates and prices are never changed by this module.

Limitations:

- **L-90** A held number is also masked in its other national or international form only for UK
  numbers (0... and +44...). For every other country, only the form the caller gave is masked: with
  +1 555 010 1234 held, 555 010 1234 stays readable. A UK number held in the 0044 form is masked
  only in that form. The transcript's general digit rules still apply.
- **L-94** A repeat word ("double", "triple", "treble") is matched loosely over a run of two or
  more equal digits, so other digits can be masked too: "double five one two three four" is masked
  for a held 5551234, and "room two double zero" for 2000000. The opposite also happens: in "five
  double five one two three four" the first "five" stays readable.

Anything that cannot be matched raises :class:`MaskError` (no value in the message). The caller
then drops the turn; it never returns the text unmasked.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from itertools import pairwise
from typing import Final

from receptionist.guest_context import PLACEHOLDER
from receptionist.secrets import Secret
from receptionist.transcript import IssuedCodes, _view_matches

KIND: Final = "code"
# Separators are bounded: no run of separators can make the matcher backtrack (the mask runs on the
# call's event loop). A spelled name has one to three separator characters between two letters; a
# number has at most four characters of separator between two digit tokens.
_SPELL_SEP: Final = r"[ .,\-]{1,3}"
_GAP: Final = r"[\s,.\-()+/]{0,4}"
_PARTS_SPLIT: Final = re.compile(r"[\s'\u2019\u2018\u02bc.\-]+")
# Parts of a name that are also very common words are NOT masked as parts (a written limitation: a
# transcript would lose these words everywhere). The full name is still masked.
COMMON_PART_WORDS: Final = frozenset(
    {
        "the",
        "and",
        "for",
        "are",
        "but",
        "not",
        "you",
        "all",
        "can",
        "her",
        "was",
        "one",
        "our",
        "out",
        "day",
        "get",
        "has",
        "him",
        "his",
        "how",
        "its",
        "new",
        "now",
        "old",
        "see",
        "two",
        "way",
        "who",
        "did",
        "use",
        "man",
        "any",
        "with",
        "have",
        "this",
        "that",
        "from",
        "they",
        "will",
        "your",
        "what",
        "when",
        "make",
        "like",
        "time",
        "just",
        "know",
        "take",
        "into",
        "year",
        "good",
        "some",
        "could",
        "them",
        "than",
        "then",
        "only",
        "come",
        "over",
        "also",
        "back",
        "after",
        "work",
        "first",
        "well",
        "even",
        "want",
        "because",
        "these",
        "give",
        "most",
        "yes",
        "no",
        "hello",
        "thank",
        "thanks",
        "please",
        "sorry",
        "call",
        # hotel and phone words (P-388)
        "ask",
        "desk",
        "front",
        "guest",
        "hotel",
        "mobile",
        "number",
        "phone",
        "reception",
        "resort",
        "room",
        "rooms",
        "suite",
        "telephone",
        "villa",
    }
)
_APOSTROPHE: Final = "['\u2019\u2018\u02bc]"
# A name is not part of an id or a price: no currency sign before it, no hyphen, slash or at-sign
# joining it to a letter or digit. A month name (below) is also not a date when a digit is next to
# it.
_NAME_BEFORE: Final = r"(?<![\w$\u00a3\u20ac#/\-@])"
_NAME_AFTER: Final = r"(?![\w\u0300-\u036f])(?![-/#@]\w)"
_MONTH_BEFORE: Final = r"(?<!\d\s)(?<!\d\s\s)(?<!\d)"
_MONTH_AFTER: Final = r"(?!\s*\d)"
_MONTHS: Final = frozenset(
    {
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
        "jan",
        "feb",
        "mar",
        "apr",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
    }
)
_NUMBER_BEFORE: Final = r"(?<![A-Za-z0-9#/\-$\u00a3\u20ac])"
_NUMBER_AFTER: Final = r"(?![A-Za-z0-9])"
_WORDS: Final[dict[str, tuple[str, ...]]] = {
    "0": ("zero", "oh"),
    "1": ("one",),
    "2": ("two",),
    "3": ("three",),
    "4": ("four",),
    "5": ("five",),
    "6": ("six",),
    "7": ("seven",),
    "8": ("eight",),
    "9": ("nine",),
}
_REPEATS: Final = ("double", "triple", "treble")


# P-446, for the texts the model writes while the window is open. A date (with a time behind it) is
# never part of a run. A run is 7 or more digits with spaces, dots, hyphens, brackets or a leading
# plus, not joined to a letter (a booking reference) and not behind a currency sign. Two or three
# groups of the same length (3 or 4), one space apart, are read as room numbers.
_DATE: Final = re.compile(
    r"(?<![\d+])(?:(?:19|20)\d\d([-.])(?:0?[1-9]|1[0-2])\1(?:0?[1-9]|[12]\d|3[01])"
    r"|(?:0?[1-9]|[12]\d|3[01])([-/.])(?:0?[1-9]|1[0-2])\2(?:19|20)\d\d)(?!\d)"
    r"(?:[ T]\d{1,2}:\d\d(?::\d\d)?)?"
)
_PHONE_RUN: Final = re.compile(
    r"(?<![A-Za-z0-9$\u00a3\u20ac])(?<![A-Za-z0-9]-)\+?\(?\d(?:[ .()\-]{0,3}\d){6,}"
)
_ROOMS: Final = re.compile(r"[1-9]\d\d(?: [1-9]\d\d){1,2}|[1-9]\d{3}(?: [1-9]\d{3}){1,2}")


def hide_phone_runs(text: str) -> str:
    """``text`` without its phone-like digit runs. Digits said as words stay."""

    def hide(run: re.Match[str]) -> str:
        return run[0] if _ROOMS.fullmatch(run[0]) else PLACEHOLDER.format(kind="number")

    parts: list[str] = []
    at = 0
    for date in _DATE.finditer(text):
        parts += [_PHONE_RUN.sub(hide, text[at : date.start()]), date[0]]
        at = date.end()
    return "".join([*parts, _PHONE_RUN.sub(hide, text[at:])])


class MaskError(Exception):
    """The held values could not be masked. The message names no value."""

    def __init__(self) -> None:
        super().__init__("callback mask: not applied")


def _base(char: str) -> str:
    """The letter without its accents, lower case ("é" -> "e")."""
    return "".join(c for c in unicodedata.normalize("NFD", char) if not unicodedata.combining(c))


# The accented Latin letters by their base letter: a held "José" matches "Jose", and the reverse.
_ACCENTED: Final[dict[str, frozenset[str]]] = {}
for _code in range(0x00C0, 0x0250):
    _char = chr(_code)
    if _char.isalpha() and len(_base(_char)) == 1 and _base(_char).isalpha():
        _ACCENTED[_base(_char).lower()] = _ACCENTED.get(_base(_char).lower(), frozenset()) | {_char}


def _letter(char: str) -> str:
    if char == "'" or char == "\u2019" or char == "\u2018" or char == "\u02bc":
        return _APOSTROPHE
    if char.isspace():
        return r"\s+"
    if not char.isalpha():
        return re.escape(char)
    base = _base(char).lower()
    variants = {unicodedata.normalize("NFC", char), base, *_ACCENTED.get(base, frozenset())}
    return "[" + "".join(re.escape(v) for v in sorted(variants)) + "]"


def _plain_body(name: str) -> str:
    """The name as written: its letters (accents and both apostrophes matched), one whitespace."""
    parts: list[str] = []
    for char in unicodedata.normalize("NFC", name):
        if char.isspace():
            parts.append(r"\s")
        else:
            parts.append(_letter(char))
    return "".join(parts)


def _spelled_body(name: str) -> str | None:
    """The name spelled out letter by letter, with exactly one separator between two letters.
    ``Isa``
    spelled is ``I s a``: never ``is a``, which has no separator between the first two letters."""
    letters = [char for char in unicodedata.normalize("NFC", name) if char.isalpha()]
    if len(letters) < 2:
        return None
    return _SPELL_SEP.join(_letter(char) for char in letters)


def _whole_word(body: str, name: str) -> re.Pattern[str]:
    before, after = _NAME_BEFORE, _NAME_AFTER
    if name.strip().lower() in _MONTHS:
        before, after = before + _MONTH_BEFORE, after + _MONTH_AFTER
    return re.compile(before + "(?:" + body + ")" + after, re.IGNORECASE)


def name_pattern(name: str) -> re.Pattern[str]:
    """The whole-word, case-insensitive pattern of one held name: as written, or spelled out letter
    by
    letter. A month keeps its date reading: it is not matched next to a digit ("May 3")."""
    plain = _plain_body(name)
    spelled = _spelled_body(name)
    body = plain if spelled is None else f"{plain}|{spelled}"
    return _whole_word(body, name)


def name_parts(name: str) -> list[str]:
    """The parts of a name that are masked on their own: three letters or more, not a common
    word."""
    if len(name.split()) > 4:
        return []  # a sentence passed as a name (polish 7): its words are not parts of a name
    parts = [part for part in _PARTS_SPLIT.split(name.strip()) if part]
    return [
        part
        for part in parts
        if sum(1 for char in part if char.isalpha()) >= 3 and part.lower() not in COMMON_PART_WORDS
    ]


def _digit_word(digit: str) -> str:
    return "(?:" + "|".join(re.escape(alt) for alt in (digit, *_WORDS[digit])) + ")"


def _digit_token(digit: str) -> str:
    repeat = "(?:" + "|".join(_REPEATS) + r")[\s,.\-]{1,3}"
    return f"(?:{repeat})?{_digit_word(digit)}"


def _run_pattern(digit: str, count: int) -> str:
    """One run of ``count`` equal digits. Plain spoken digits match the full count and no fewer: a
    held "2000000" never masks "200" (polish 2). A run with a repeat word ("double five") is counted
    in tokens, not digits, so it is bounded by the run's length and must start with the repeat: that
    over-matches a repeated run (the safe direction) and cannot run away."""
    word = _digit_word(digit)
    exact = word if count == 1 else word + f"(?:{_GAP}{word}){{{count - 1}}}"
    if count == 1:
        return exact
    repeated = f"(?:{'|'.join(_REPEATS)})[\\s,.\\-]{{1,3}}{word}"
    tail = f"(?:{_GAP}{_digit_token(digit)}){{0,{count - 1}}}"
    return f"(?:{exact}|{repeated}{tail})"


def _runs_pattern(digits: str) -> str:
    runs: list[tuple[str, int]] = []
    for digit in digits:
        if runs and runs[-1][0] == digit:
            runs[-1] = (digit, runs[-1][1] + 1)
        else:
            runs.append((digit, 1))
    return _GAP.join(_run_pattern(digit, count) for digit, count in runs)


def number_pattern(number: str) -> re.Pattern[str]:
    """The pattern of one held number: digits, spoken digits, repeats, with separators, the national
    (0) form and the 00 form when it starts with 44. One bounded pattern per run of equal digits."""
    digits = number.removeprefix("+")
    if not digits.isdigit():
        raise MaskError()
    variants = [_runs_pattern(digits)]
    if digits.startswith("44"):
        rest = digits[2:]
        variants.append(_runs_pattern("0" + rest))
        variants.append(_runs_pattern("00" + digits))
        variants.append(_runs_pattern("44") + _GAP + r"\(?0\)?" + _GAP + _runs_pattern(rest))
    elif digits.startswith("0") and len(digits) - 1 >= 9:
        # polish 5: a UK national number "07700 900123" is also written "+44 7700 900123". The rule
        # is the subscriber part after the national zero (at least 9 digits); no other country.
        subscriber = digits[1:]
        variants.append(_runs_pattern("44" + subscriber))
        variants.append(_runs_pattern("0044" + subscriber))
    body = "|".join(f"(?:{variant})" for variant in dict.fromkeys(variants))
    return re.compile(_NUMBER_BEFORE + r"\+?(?:" + body + ")" + _NUMBER_AFTER, re.IGNORECASE)


class HeldValues(IssuedCodes):
    """The held name and number, as the patterns the cross-turn matcher uses. Built once; the values
    are read only here (:meth:`patterns` returns compiled patterns, never a value)."""

    def __init__(self, *, names: Sequence[Secret] = (), numbers: Sequence[Secret] = ()) -> None:
        super().__init__()
        patterns: list[re.Pattern[str]] = []
        try:
            for name in names:
                patterns.append(name_pattern(name.reveal()))
                patterns.extend(name_pattern(part) for part in name_parts(name.reveal()))
            for number in numbers:
                patterns.append(number_pattern(number.reveal()))
        except MaskError:
            raise
        except Exception as exc:  # any other failure is a masking failure, named by class only
            raise MaskError() from exc
        self._patterns = patterns

    def patterns(self) -> list[re.Pattern[str]]:
        return list(self._patterns)

    def __repr__(self) -> str:
        return f"HeldValues(patterns={len(self._patterns)})"


def _check_views(texts: Sequence[str], views: Sequence[Sequence[int]]) -> None:
    for view in views:
        if not view:
            raise MaskError()
        if any(not 0 <= turn < len(texts) for turn in view):
            raise MaskError()
        if any(later <= earlier for earlier, later in pairwise(view)):
            raise MaskError()


def mask_turns(texts: Sequence[str], views: Sequence[Sequence[int]], held: HeldValues) -> list[str]:
    """Mask the held values in the turns ``texts``. ``views`` lists the runs of consecutive turns
    that
    are matched together (a value split over turns is found in its view). Raises :class:`MaskError`
    for any failure; never returns a text that is not masked."""
    try:
        _check_views(texts, views)
        ranges: list[list[tuple[int, int]]] = [[] for _ in texts]
        for view in views:
            for _kind, parts in _view_matches(list(texts), list(view), held, frozenset({"code"})):
                for turn, lo, hi in parts:
                    ranges[turn].append((lo, hi))
        masked: list[str] = []
        for text, found in zip(texts, ranges, strict=True):
            pieces: list[str] = []
            cursor = 0
            for lo, hi in _merge(found):
                pieces.append(text[cursor:lo])
                pieces.append(PLACEHOLDER.format(kind=KIND))
                cursor = hi
            pieces.append(text[cursor:])
            masked.append("".join(pieces))
        return masked
    except MaskError:
        raise
    except Exception as exc:
        raise MaskError() from exc


def _merge(found: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(found):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def mask_text(text: str, held: HeldValues) -> str:
    """One turn, masked (:func:`mask_turns` with a single view)."""
    return mask_turns([text], [[0]], held)[0]
