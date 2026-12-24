"""S1-4c G2 stage 1: the mask for a held name and number (condition c).

Whole words, case-insensitive for a name; the number in every grouping, spoken forms included, also
split over neighbouring turns. Ticket ids, dates and prices are never touched. A failure raises
``MaskError`` (the caller then drops the turn). Pure: no LiveKit, no Frappe.
"""

from __future__ import annotations

import random
import re

import pytest

from receptionist import callback_mask as cm
from receptionist.callback_mask import HeldValues, MaskError, mask_text, mask_turns
from receptionist.secrets import Secret

PLACE = "[redacted:code]"
NAME = "Grace"
NUMBER = "07700900123"  # the stored form of the caller's number (made up)


def held(name: str | None = NAME, number: str | None = NUMBER) -> HeldValues:
    return HeldValues(
        names=[Secret(name)] if name is not None else [],
        numbers=[Secret(number)] if number is not None else [],
    )


# -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["My name is Grace.", "grace", "GRACE, thanks", "Grace's card", "Hi Grace"],
)
def test_a_held_name_is_masked_as_a_whole_word_in_any_case(text: str) -> None:
    out = mask_text(text, held())
    assert "race" not in out.lower()
    assert PLACE in out


@pytest.mark.parametrize("text", ["graceful day", "disgrace", "Gracey", "graces"])
def test_a_held_name_does_not_break_other_words(text: str) -> None:
    assert mask_text(text, held()) == text


def test_may_as_a_name_does_not_break_maybe_or_mayfair() -> None:
    h = held("May", None)
    assert mask_text("maybe later", h) == "maybe later"
    assert mask_text("Mayfair is nice", h) == "Mayfair is nice"


def test_may_as_a_month_is_a_date_and_is_not_masked() -> None:
    """Rule: a held name next to a digit (with at most a space between) is a date, a time, a price
    or part of an id. It is left alone. The spec says dates are never touched."""
    h = held("May", None)
    for text in ("May 3", "3 May 2027", "in May 2027", "on 5 May", "May 2027-01-05"):
        assert mask_text(text, h) == text, text


def test_may_as_a_plain_word_is_masked_as_the_safe_direction() -> None:
    """Over-masking is the safe direction: 'you may call' loses one word, and nothing else."""
    h = held("May", None)
    assert mask_text("you may call me", h) == f"you {PLACE} call me"


def test_ticket_ids_dates_and_prices_are_not_touched() -> None:
    text = "Ticket HD-00123 for 5 January, price £120, code HD-TKT-0456 on 2027-01-05"
    assert mask_text(text, held("HD", None)) == text
    assert mask_text(text, held("January", None)) == text
    assert mask_text("costs £120 and $15", held("Grace", None)) == "costs £120 and $15"


def test_a_name_inside_an_id_is_not_masked() -> None:
    assert mask_text("ref TKT-GRACE-1 open", held()) == "ref TKT-GRACE-1 open"


# -------------------------------------------------------------------------------------------------

GROUPINGS = [
    "07700900123",
    "07700 900123",
    "07700-900-123",
    "(07700) 900 123",
    "07700.900.123",
    "0770 0900 123",
    "077 00 900 123",
    "0 7 7 0 0 9 0 0 1 2 3",
]


@pytest.mark.parametrize("text", GROUPINGS)
def test_the_number_is_masked_in_every_grouping(text: str) -> None:
    out = mask_text(f"my number is {text} thanks", held(None))
    assert PLACE in out
    assert "900" not in out and "0770" not in out


def test_the_stored_plus_form_matches_the_spoken_international_number() -> None:
    h = held(None, "+447700900123")
    for text in ("+44 7700 900123", "+44 (7700) 900-123", "+44 7700900123", "447700900123"):
        out = mask_text(f"call {text} now", h)
        assert PLACE in out and "7700" not in out, text


SPOKEN = [
    "zero seven seven oh oh nine zero oh one two three",
    "zero double seven oh oh nine zero oh one two three",
    "oh seven seven oh oh nine oh oh one two three",
    "zero-seven-seven-oh-oh-nine-zero-oh-one-two-three",
]


@pytest.mark.parametrize("spoken", SPOKEN)
def test_the_number_is_masked_when_spoken(spoken: str) -> None:
    out = mask_text(f"it is {spoken} okay", held(None))
    assert PLACE in out and "seven" not in out


def test_double_five_and_triple_are_masked() -> None:
    h = held(None, "5555")
    assert mask_text("it is double five double five", h) == f"it is {PLACE}"
    assert mask_text("triple five five", h) == f"{PLACE}"
    assert mask_text("five five five five", h) == f"{PLACE}"


def test_double_is_not_a_digit_on_its_own() -> None:
    h = held(None, "1234567")
    assert mask_text("double the time", h) == "double the time"


def test_a_number_split_over_neighbouring_turns_is_masked_in_each_part() -> None:
    texts = ["my number is 0770", "0900 123 thanks"]
    out = mask_turns(texts, [[0, 1]], held(None))
    assert PLACE in out[0]
    assert "0770" not in "".join(out) and "0900" not in "".join(out)
    assert "thanks" in out[1]


def test_a_number_split_over_three_turns_with_a_spoken_part_is_masked() -> None:
    texts = ["it is oh seven seven", "oh oh nine", "zero oh one two three"]
    out = mask_turns(texts, [[0, 1, 2]], held(None))
    assert "seven" not in "".join(out) and "nine" not in "".join(out)


def test_a_number_inside_a_ticket_id_is_not_masked() -> None:
    assert mask_text("ticket HD-07700900123", held(None)) == "ticket HD-07700900123"


# -------------------------------------------------------------------------------------------------


def test_fifteen_equal_digits_are_masked_in_bounded_time() -> None:
    # S1-4c G2 stage 2c, polish 3: the run is built per held count, so a long run of equal digits
    # is no longer refused. It was MaskError before; this asserts the redaction instead.
    # stage 2d, polish 11: the full count goes, a shorter run stays
    out = mask_text("five " * 15, held(None, "555555555555555"))
    assert out.strip() == "[redacted:code]"
    short = "five " * 14
    assert mask_text(short.strip(), held(None, "555555555555555")) == short.strip()


def test_masking_failure_raises_and_names_no_value() -> None:
    with pytest.raises(MaskError) as caught:
        mask_turns(["x"], [[0, 0]], held("Grace", None))  # a view naming a turn twice is malformed
    assert "Grace" not in str(caught.value) and "Grace" not in repr(caught.value)


def test_held_values_show_nothing_in_any_surface() -> None:
    h = held()
    for surface in (repr(h), str(h), f"{h}"):
        assert NAME not in surface and NUMBER not in surface and "7700" not in surface


# -------------------------------------------------------------------------------------------------

SAFE = [
    "2027-01-05",
    "HD-00123",
    "TKT-0456",
    "£120",
    "$15",
    "May 3",
    "3 May 2027",
    "in May 2027",
    "graceful",
    "disgrace",
    "maybe",
    "Mayfair",
    "the price is",
    "thanks",
    "yes please",
]


@pytest.mark.parametrize("seed", range(150))
def test_safe_text_comes_back_unchanged(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 (seeded, test data only)
    words = [rng.choice(SAFE) for _ in range(rng.randint(1, 8))]
    text = " ".join(words)
    h = held("May", None)  # a name that is also a month: the date rule must hold for every order
    assert mask_text(text, h) == text


@pytest.mark.parametrize("seed", range(150))
def test_a_held_name_and_number_are_masked_wherever_they_sit(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 (seeded, test data only)
    spoken_number = rng.choice(GROUPINGS + SPOKEN)
    pieces = [rng.choice(SAFE) for _ in range(rng.randint(0, 4))]
    pieces.insert(rng.randint(0, len(pieces)), rng.choice(["Grace", "GRACE", "grace"]))
    pieces.insert(rng.randint(0, len(pieces)), spoken_number)
    rng.shuffle(pieces)
    text = " ".join(pieces)
    out = mask_text(text, held())
    assert re.search(r"(?<![A-Za-z])grace(?![A-Za-z])", out, re.IGNORECASE) is None
    assert "0770" not in out and "seven" not in out
    for piece in pieces:  # the words that are neither the name nor the number stay as they were
        if piece in SAFE:
            assert piece in out


def test_the_placeholder_is_one_of_the_stored_redaction_kinds() -> None:
    kind = cm.KIND
    assert kind == "code"
    assert f"[redacted:{cm.KIND}]" == PLACE


# -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("held_name", "said"),
    [
        ("José", "my name is Jose"),
        ("José", "my name is JOSÉ"),
        ("Jose", "my name is José"),
        ("Núñez", "it is Nunez"),
        ("Nunez", "it is Núñez"),
        ("Zoë", "it is Zoe"),
        ("Zoe", "it is Zoë"),
        (
            "Jose\u0301",
            "it is José",
        ),  # a decomposed accent in the held value, a precomposed one said
        ("O'Brien", "it is O\u2019Brien"),  # a curly apostrophe said
        ("O\u2019Brien", "it is O'Brien"),
    ],
)
def test_a_name_matches_with_and_without_accents_and_both_apostrophes(
    held_name: str, said: str
) -> None:
    out = mask_text(said, held(held_name, None))
    assert PLACE in out, (held_name, said)


@pytest.mark.parametrize(
    ("held_name", "text"),
    [
        ("José", "Josephine is here"),  # not inside another word
        ("Jose", "Josefina called"),
        ("Zoe", "Zoella wrote"),
    ],
)
def test_an_accent_match_is_still_a_whole_word(held_name: str, text: str) -> None:
    assert mask_text(text, held(held_name, None)) == text
