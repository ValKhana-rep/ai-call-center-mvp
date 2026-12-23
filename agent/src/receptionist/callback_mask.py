"""S1-4c G2 stage 1: the mask for a held callback name and number (condition c).

The held values are masked in every kept turn, also the earlier ones, in the tool arguments, the
ticket text and the summaries (the caller of this module decides where). The rules:

- A name is masked as a WHOLE word, case-insensitively. "Grace" does not break "graceful",
  "disgrace" or "Gracey". Its letters may be split by spaces, dots or hyphens.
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
MAX_COMPOSITIONS: Final = 256
_NAME_SEP: Final = r"[\s,.\-]*"
_NUMBER_SEP: Final = r"[\s,.\-()+]*"
_APOSTROPHE: Final = "['\u2019\u2018\u02bc]"
# A name is not part of an id or a price: no currency sign before it, no hyphen, slash or at-sign
# joining it to a letter or digit. A month name (below) is also not a date when a digit is next to
# it.
_NAME_BEFORE: Final = r"(?<![\w$\u00a3\u20ac#/\-@.])"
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
_REPEAT_WORDS: Final = ("double", "triple")
_REPEAT_LENGTH: Final = {"double": 2, "triple": 3}


class MaskError(Exception):
    """The held values could not be masked. The message names no value."""

    def __init__(self) -> None:
        super().__init__("callback mask: not applied")


def _digit_token(digit: str) -> str:
    alternatives = (digit, *_WORDS[digit])
    return "(?:" + "|".join(re.escape(alt) for alt in alternatives) + ")"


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


def _name_body(name: str) -> str:
    text = unicodedata.normalize("NFC", name)
    return _NAME_SEP.join(_letter(char) for char in text)


def name_pattern(name: str) -> re.Pattern[str]:
    """The whole-word, case-insensitive pattern of one held name. A month keeps its date reading:
    it is not matched next to a digit ("May 3", "3 May 2027"). Any other name is matched next to a
    digit too, so a name spoken just before a number is still masked."""
    before, after = _NAME_BEFORE, _NAME_AFTER
    if name.strip().lower() in _MONTHS:
        before, after = before + _MONTH_BEFORE, after + _MONTH_AFTER
    return re.compile(before + "(?:" + _name_body(name) + ")" + after, re.IGNORECASE)


def _compositions(digits: str) -> list[list[tuple[str, int]]]:
    """Every way to say ``digits`` as single digits and ``double`` / ``triple`` repeats (each repeat
    covers equal digits). More than :data:`MAX_COMPOSITIONS` raises :class:`MaskError`."""
    results: list[list[tuple[str, int]]] = []

    def walk(position: int, so_far: list[tuple[str, int]]) -> None:
        if len(results) > MAX_COMPOSITIONS:
            raise MaskError()
        if position == len(digits):
            results.append(list(so_far))
            return
        for word, length in (("", 1), ("double", 2), ("triple", 3)):
            end = position + length
            if end > len(digits):
                continue
            if len(set(digits[position:end])) != 1:
                continue
            walk(end, [*so_far, (word, length)])

    walk(0, [])
    return results


def number_pattern(number: str) -> re.Pattern[str]:
    """The pattern of one held number in every grouping and spoken form (the plus is optional)."""
    digits = number.removeprefix("+")
    if not digits.isdigit():
        raise MaskError()
    alternatives: list[str] = []
    for composition in _compositions(digits):
        tokens: list[str] = []
        position = 0
        for word, length in composition:
            digit = digits[position]
            if word:
                tokens.append(f"{word}[\\s,.\\-]+{_digit_token(digit)}")
            else:
                tokens.append(_digit_token(digit))
            position += length
        alternatives.append(_NUMBER_SEP.join(tokens))
    body = "|".join(f"(?:{alt})" for alt in dict.fromkeys(alternatives))
    return re.compile(_NUMBER_BEFORE + r"\+?(?:" + body + ")" + _NUMBER_AFTER)


class HeldValues(IssuedCodes):
    """The held name and number, as the patterns the cross-turn matcher uses. Built once; the values
    are read only here (:meth:`patterns` returns compiled patterns, never a value)."""

    def __init__(self, *, names: Sequence[Secret] = (), numbers: Sequence[Secret] = ()) -> None:
        super().__init__()
        patterns: list[re.Pattern[str]] = []
        try:
            for name in names:
                patterns.append(name_pattern(name.reveal()))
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
