"""S1-4c G2 stage 2d: the interim re-review of stage 2c (B1, B2, B4, polish 1 to 11).

Written before the code it tests (red first, run against the stage 2c code). Synthetic values only.
The stops are the runtime's ends: escalation (4: transfer, staff, hold), urgent (5), verified (6),
call end (8), and the replaced session (7, ``recovered``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, cast

import pytest

from receptionist import callback_details as cd
from receptionist import callback_mask as cm
from receptionist import callback_tools as ct
from receptionist.callback_window import CallbackWindow, End
from receptionist.frappe_client import FrappeClient, SessionContext
from tests.callback_server_fake import (
    ESCALATE_METHOD,
    RECEPTIONIST_PRINCIPAL,
    SET_METHOD,
    TRUSTED_PRINCIPAL,
    CallbackSite,
)
from tests.test_callback_stage2c import (
    NAME,
    NUMBER,
    NUMBER_STORED,
    PLACE,
    _held_name,
    _held_number,
    _read_back,
    parsed,
    tools_for,
)
from tests.test_callback_window import FakeClock

StopFn = Callable[[ct.CallbackTools], None]
STOPS: dict[str, StopFn] = {
    "escalation": lambda t: t.stop(End.ESCALATION),
    "urgent": lambda t: t.stop(End.URGENT),
    "verified": lambda t: t.stop(End.VERIFIED),
    "call_end": lambda t: t.stop(End.CALL_END),
    "recovered": lambda t: t.recovered(),
}


async def _until(pred: Callable[[], bool]) -> None:
    for _ in range(2000):
        if pred():
            return
        await asyncio.sleep(0)
    assert pred(), "the expected request never started"


def _saves(site: CallbackSite) -> int:
    return len(site.methods(TRUSTED_PRINCIPAL, SET_METHOD))


def _messages(site: CallbackSite) -> int:
    return len(site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD))


async def _saved_with_line_9(tools: ct.CallbackTools) -> None:
    await _read_back(tools)
    assert parsed(await tools.confirm_callback_details())["status"] == "saved"
    assert parsed(await tools.propose_callback_details("Ada Lovelace", None))["status"] == (
        "correction_offered"
    )
    tools.caller_turn_started()


# --- B1: the read-back is invalidated as the very first step, for every kind of argument ----------


@pytest.mark.parametrize(
    "args",
    [(None, 12345), (None, ["5"]), (NAME, 12345), (["x"], None), ("", None), (12345, None)],
)
async def test_b1_any_argument_type_during_a_read_back_invalidates_it(
    args: tuple[Any, ...],
) -> None:
    site = CallbackSite()
    tools = tools_for(site)
    await _read_back(tools)
    text = parsed(await tools.propose_callback_details(*args))
    assert text["status"] != "held_both"
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"
    assert site.attempts == []


async def test_b1_a_propose_with_no_arguments_invalidates_the_read_back() -> None:
    site = CallbackSite()
    tools = tools_for(site)
    await _read_back(tools)
    await tools.propose_callback_details()
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"
    assert site.attempts == []


# --- B2: after a stop or a replaced session, nothing more leaves; the matrix ----------------------


@pytest.mark.parametrize("stop", list(STOPS))
async def test_b2_first_attempt_running_then_timeout_sends_no_retry(stop: str) -> None:
    site = CallbackSite(plan=["hold_timeout", "commit"])
    tools = tools_for(site)
    await _read_back(tools)
    task = asyncio.create_task(tools.confirm_callback_details())
    await _until(lambda: _saves(site) == 1)
    STOPS[stop](tools)
    site.release.set()
    text = parsed(await task)
    assert _saves(site) == 1
    assert "instruction" not in text


@pytest.mark.parametrize("stop", list(STOPS))
async def test_b2_retry_pause_after_a_timeout_sends_nothing_more(stop: str) -> None:
    site = CallbackSite(plan=["timeout_before", "commit"])
    holder: list[ct.CallbackTools] = []

    async def stop_in_the_pause(_seconds: float) -> None:
        STOPS[stop](holder[0])

    tools = tools_for(site, sleep=stop_in_the_pause)
    holder.append(tools)
    await _read_back(tools)
    text = parsed(await tools.confirm_callback_details())
    assert _saves(site) == 1
    assert site.saved == {}
    assert "instruction" not in text


@pytest.mark.parametrize("stop", list(STOPS))
async def test_b2_second_attempt_running_sends_no_third(stop: str) -> None:
    site = CallbackSite(plan=["timeout_before", "hold_timeout", "commit"])
    tools = tools_for(site)
    await _read_back(tools)
    task = asyncio.create_task(tools.confirm_callback_details())
    await _until(lambda: _saves(site) == 2)
    STOPS[stop](tools)
    site.release.set()
    text = parsed(await task)
    assert _saves(site) == 2
    assert "instruction" not in text


@pytest.mark.parametrize("stop", list(STOPS))
async def test_b2_after_line_9_a_stop_ends_the_offer_and_no_message_leaves(stop: str) -> None:
    site = CallbackSite()
    tools = tools_for(site)
    await _saved_with_line_9(tools)
    STOPS[stop](tools)
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"
    assert _messages(site) == 0


@pytest.mark.parametrize("stop", list(STOPS))
async def test_b2_message_attempt_running_sends_no_retry(stop: str) -> None:
    site = CallbackSite(escalate_plan=["hold_timeout", "commit"])
    tools = tools_for(site)
    await _saved_with_line_9(tools)
    task = asyncio.create_task(tools.confirm_callback_details())
    await _until(lambda: _messages(site) == 1)
    STOPS[stop](tools)
    site.release.set()
    text = parsed(await task)
    assert _messages(site) == 1
    assert "instruction" not in text


@pytest.mark.parametrize("stop", list(STOPS))
async def test_b2_message_retry_pause_sends_nothing_more(stop: str) -> None:
    site = CallbackSite(escalate_plan=["timeout_before", "commit"])
    holder: list[ct.CallbackTools] = []

    async def stop_in_the_pause(_seconds: float) -> None:
        STOPS[stop](holder[0])

    tools = tools_for(site, sleep=stop_in_the_pause)
    holder.append(tools)
    await _saved_with_line_9(tools)
    text = parsed(await tools.confirm_callback_details())
    assert _messages(site) == 1
    assert site.escalations == []
    assert "instruction" not in text


async def test_b2_a_same_key_retry_keeps_the_key_and_the_body() -> None:
    site = CallbackSite(plan=["timeout_before", "commit"])
    tools = tools_for(site, sleep=lambda _s: asyncio.sleep(0))
    await _read_back(tools)
    assert parsed(await tools.confirm_callback_details())["status"] == "saved"
    first, second = site.methods(TRUSTED_PRINCIPAL, SET_METHOD)
    assert first.key is not None and first.key == second.key
    assert first.body == second.body


# --- late correction during the save (polish 9) --------------------------------------------------


async def test_p9_a_correction_during_the_save_gives_line_9_with_the_saved_result() -> None:
    site = CallbackSite(plan=["hold"])
    tools = tools_for(site)
    await _read_back(tools)
    task = asyncio.create_task(tools.confirm_callback_details())
    await _until(lambda: _saves(site) == 1)
    assert parsed(await tools.propose_callback_details("Ada Lovelace", None))["status"] == "refused"
    site.release.set()
    text = parsed(await task)
    assert text["status"] == "saved"
    # stage 2e, ruling: line 9 alone, never line 5 and line 9 together
    assert text["instruction"] == cd.instruction_for(cd.Reply(line=cd.LINE_9))
    assert _saves(site) == 1


# --- an unexpected client error during the message (polish 6) ----------------------------------


class _BrokenClient:
    def __init__(self) -> None:
        self.session = SessionContext()

    async def call(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")


async def test_p6_an_unexpected_error_during_the_message_gives_line_11() -> None:
    tools = tools_for(CallbackSite())
    await _saved_with_line_9(tools)
    tools.frappe = cast(FrappeClient, _BrokenClient())
    text = parsed(await tools.confirm_callback_details())
    assert text["status"] == "message_not_left"
    assert text["instruction"] == cd.instruction_for(cd.Reply(line=cd.LINE_11))


# --- B4: remember() keeps only what passes the shape check, or its digits ------------------------


def test_b4_a_refused_number_is_kept_as_its_digits() -> None:
    c = cd.CallbackCollection()
    c.remember(number="07700.900123")
    assert [v.reveal() for v in c.masking_values()[1]] == ["07700900123"]


def test_b4_number_words_are_kept_as_digits() -> None:
    c = cd.CallbackCollection()
    c.remember(number="five five five one two three four")
    assert [v.reveal() for v in c.masking_values()[1]] == ["5551234"]


def test_b4_a_refused_number_with_fewer_than_seven_digits_is_not_kept() -> None:
    c = cd.CallbackCollection()
    c.remember(number="12")
    assert c.masking_values()[1] == []


def test_b4_a_refused_name_is_not_kept() -> None:
    c = cd.CallbackCollection()
    c.remember(name="1")
    assert c.masking_values()[0] == []


def test_b4_a_normal_value_survives_an_unusable_one() -> None:
    c = cd.CallbackCollection()
    c.remember(name="1")
    c.remember(name=NAME)
    c.remember(number="12")
    c.remember(number=NUMBER)
    names, numbers = c.masking_values()
    assert [v.reveal() for v in names] == [NAME]
    assert [v.reveal() for v in numbers] == [NUMBER_STORED]


def test_b4_the_reviewers_table_does_not_damage_dates_or_prices() -> None:
    c = cd.CallbackCollection()
    c.remember(number="12")
    c.remember(name="1")
    names, numbers = c.masking_values()
    held = cm.HeldValues(names=names, numbers=numbers)
    text = "On 12 December at 12:30, 12 dollars. Room for 1 on 1 May"
    assert cm.mask_text(text, held) == text


def test_b4_a_long_refused_number_does_not_make_the_turns_unmaskable() -> None:
    c = cd.CallbackCollection()
    c.remember(number="07700.900123")
    c.remember(name=NAME)
    names, numbers = c.masking_values()
    out = cm.mask_text(
        f"I am {NAME}, my number is 07700 900123", cm.HeldValues(names=names, numbers=numbers)
    )
    assert NAME not in out and "07700 900123" not in out


# --- polish 2: a run of equal digits masks only its full count -----------------------------------


def test_p2_a_run_masks_only_its_full_digit_count() -> None:
    held = _held_number("2000000")
    assert cm.mask_text("200 and 20 and 80", held) == "200 and 20 and 80"
    assert PLACE in cm.mask_text("2000000", held)


def test_p2_a_uniform_number_does_not_mask_a_single_digit() -> None:
    held = _held_number("5555555555")
    assert cm.mask_text("five and 5 and two", held) == "five and 5 and two"


# --- polish 3: a reopened window keeps every interval ------------------------------------------


def test_p3_a_reopened_window_keeps_the_first_interval() -> None:
    clock = FakeClock()
    window = CallbackWindow(clock=clock, scheduler=clock)
    window.open("HD-0001", callback_committed=True, verified=False)
    clock.advance(10)
    window.close(End.REPLACED)
    clock.advance(5)
    assert window.open("HD-0001", callback_committed=True, verified=False) is True
    assert window.intervals[0] == (1000.0, 1010.0)
    assert window.overlaps_any(1002.0, 1003.0)


# --- polish 4: spelled names with one to three separators ----------------------------------------


def test_p4_a_name_spelled_with_dots_and_spaces_is_masked() -> None:
    assert PLACE in cm.mask_text("it is G. R. A. C. E.", _held_name("Grace"))


def test_p4_a_name_spelled_with_commas_is_masked() -> None:
    assert PLACE in cm.mask_text("G, R, A", _held_name("Gra"))


# --- polish 5: the national form of a held UK number masks the +44 form --------------------------


def test_p5_a_held_national_number_masks_the_international_form() -> None:
    held = _held_number("07700900123")
    assert PLACE in cm.mask_text("+44 7700 900123", held)
    assert PLACE in cm.mask_text("0044 7700 900123", held)


# --- polish 7 and the 3-letter minimum -----------------------------------------------------------


def test_p7_name_parts_are_not_taken_from_a_sentence() -> None:
    assert cm.name_parts("I want a table for dinner") == []
    assert cm.mask_text("the table is booked", _held_name("I want a table for dinner")) == (
        "the table is booked"
    )


def test_p7_a_two_letter_part_is_not_masked() -> None:
    assert cm.name_parts("Al Brown") == ["Brown"]
    assert cm.mask_text("Al came in", _held_name("Al Brown")) == "Al came in"


# --- polish 8: say is required with a window, and must be synchronous ----------------------------


def test_p8_say_is_required_when_there_is_a_window() -> None:
    with pytest.raises(ValueError):
        tools_for(CallbackSite(), say=None)


def test_p8_say_must_not_be_an_async_function() -> None:
    async def speak(_text: str) -> None:
        return None

    with pytest.raises(ValueError):
        tools_for(CallbackSite(), say=speak)


# --- polish 1: a correction answer asks for both values again ------------------------------------


async def test_p1_the_correction_answer_asks_for_both_values_in_one_call() -> None:
    tools = tools_for(CallbackSite())
    await _read_back(tools)
    text = parsed(await tools.propose_callback_details(NAME, "12345"))
    assert text["status"] == "not_usable"
    assert "both" in text["instruction"] and "read" in text["instruction"]


# --- the stored values are not kept by a refusal of a new read-back (B4 at tool level) ----------


async def test_b4_a_refused_value_at_tool_level_does_not_block_the_mask() -> None:
    tools = tools_for(CallbackSite())
    assert parsed(tools.offer(callback_committed=True, unanswered=False))["status"] == "offered"
    await tools.propose_callback_details("1", "07700.900123")
    names, numbers = tools.collection.masking_values()
    assert names == []
    assert [v.reveal() for v in numbers] == ["07700900123"]
