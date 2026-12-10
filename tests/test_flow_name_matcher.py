"""T19 own-scope name matcher (FLOW-PARITY-DESIGN §2.3 Option 1R): the pure part of NAME-01..08.

``flow_mask.NameMatcher`` has no Frappe import. The Frappe side (``test_flow_turn_names``)
builds the
name set from records and drives the turn guard. Every name is synthetic; residuals are asserted.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
APPS = REPO / "apps" / "ai_call_center"
if str(APPS) not in sys.path:
    sys.path.insert(0, str(APPS))

from ai_call_center import flow_mask  # type: ignore[import-not-found]  # noqa: E402


def matcher(*names: str) -> Any:
    return flow_mask.NameMatcher(names)


# --- NAME-01 (matcher level): full names ------------


@pytest.mark.parametrize(
    "text",
    [
        "Dana Quill",
        "dana quill",
        "DANA QUILL",
        "show Dana   Quill now",
        "Dana\tQuill",
        "\uff24\uff41\uff4e\uff41 \uff31\uff55\uff49\uff4c\uff4c",  # full-width
        "Da\u200bna Qu\u200dill",  # zero-width characters inserted
        "Quill, Dana",  # not a run: the single-token rule catches it
    ],
)
def test_a_full_name_is_matched_in_any_case_spacing_and_width(text: str) -> None:
    assert matcher("Dana Quill").matches(text)


@pytest.mark.parametrize(
    "text", ["Jos\u00e9 Pe\u00f1a", "Jose Pena", "jose pena", "Jose\u0301 Pena\u0303"]
)
def test_accents_are_stripped_on_both_sides(text: str) -> None:
    assert matcher("Jos\u00e9 Pe\u00f1a").matches(text)
    assert matcher("Jose Pena").matches(text)


# --- NAME-02: single tokens ------------


def test_a_capitalised_name_token_of_three_or_more_letters_is_matched_alone() -> None:
    m = matcher("Dana Quill")
    assert m.matches("Is Quill on the list?")
    assert m.matches("Ask Dana")
    assert m.matches("QUILL")


def test_the_same_token_in_lower_case_is_admitted_as_a_residual() -> None:
    m = matcher("Dana Quill")
    assert not m.matches("is quill on the list")
    assert not m.matches("ask dana")


def test_a_name_token_of_two_letters_is_admitted_as_a_residual() -> None:
    m = matcher("Li Wu")
    assert not m.matches("Ask Li about Wu")
    assert m.matches("li wu")  # the full name is matched in any case, whatever its length
    assert not matcher("Al").matches("Al")


def test_a_one_word_name_is_matched_only_as_a_capitalised_token() -> None:
    assert matcher("Acme").matches("Acme called")
    assert not matcher("Acme").matches("acme called")


def test_words_are_bounded() -> None:
    m = matcher("Ann Lee")
    assert not m.matches("The Annual report")
    assert not m.matches("Annex Leeds")
    assert m.matches("Ann Lee")
    assert not matcher("Ann").matches("Annual")


# --- NAME-04: documented residuals ------------


def test_misspelling_nickname_hyphen_and_script_are_admitted() -> None:
    m = matcher("Dana Quill")
    for text in (
        "Dena Qvill is late",
        "Danny from accounts",
        "Da-na Qu-ill",
        "\u0414\u0430\u043d\u0430 \u041a\u0432\u0438\u043b\u043b",
        "the dentist on Market Street",
    ):
        assert not m.matches(text), text


# --- NAME-05: false positives are visible ------------


def test_a_sentence_word_equal_to_a_customer_name_is_refused_and_the_lower_case_one_is_not() -> (
    None
):
    m = matcher("Will May")
    assert m.matches("Will the queue clear?")
    assert not m.matches("When will the queue clear in may?")
    assert not m.matches("ticket 1042, 1043")


# --- name set composition ------------


def test_an_empty_matcher_matches_nothing_and_is_falsy() -> None:
    m = matcher()
    assert not m
    assert not m.matches("Dana Quill")
    assert not matcher("", "  ", "--").matches("anything")


def test_a_name_of_more_than_four_words_is_keyed_by_its_first_four() -> None:
    m = matcher("alpha beta gamma delta epsilon zeta")
    assert m.matches("see alpha beta gamma delta please")
    assert not m.matches("see alpha beta gamma please")


def test_a_run_of_two_words_inside_a_longer_text_matches_any_ngram_size_present() -> None:
    m = matcher("Dana Quill", "Mary Jane Smith")
    assert m.matches("x y z mary jane smith")
    assert m.matches("x y z dana quill w")
    assert not m.matches("mary smith jane")


def test_identifier_style_names_are_matched_like_words() -> None:
    m = matcher("HDC-0007")
    assert m.matches("customer HDC-0007")
    assert m.matches("Hdc 0007")


# --- NAME-08: speed ------------


def test_a_two_thousand_name_set_and_a_four_thousand_character_turn_stay_under_fifty_ms() -> None:
    names = [f"Given{n:04d} Family{n:04d}" for n in range(2000)]
    built = flow_mask.NameMatcher(names)
    words = ["queue", "ticket", "status", "team", "Open", "report", "Monday", "staff"]
    text = " ".join(words[i % len(words)] for i in range(700))[:4000]
    assert len(text) == 4000
    best = min(_timed(built, text) for _ in range(5))
    assert best < 0.05, best
    assert not built.matches(text)


def _timed(built: Any, text: str) -> float:
    start = time.perf_counter()
    built.matches(text)
    return time.perf_counter() - start


def test_building_a_two_thousand_name_set_is_fast_enough_to_sit_in_a_request() -> None:
    names = [f"Given{n:04d} Family{n:04d}" for n in range(2000)]
    start = time.perf_counter()
    flow_mask.NameMatcher(names)
    assert time.perf_counter() - start < 1.0
