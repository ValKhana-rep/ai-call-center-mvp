"""S1-4c G2 stage 2c: the interim review's blockers (B1 to B3), the polish points and the window
interface.

Written before the code it tests (red first). Synthetic values only. The mask cases are
time-bounded:
the mask runs on the call's event loop, so a runaway pattern must fail here, not freeze a call.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, cast

from receptionist import callback_details as cd
from receptionist import callback_mask as cm
from receptionist import callback_tools as ct
from receptionist.callback_window import BACKSTOP_S, LIMIT_TOTAL_S, CallbackWindow, End
from receptionist.contract import CallOutcome
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.secrets import Secret
from receptionist.tools import KeyLedger
from tests.callback_server_fake import (
    BASE_URL,
    ESCALATE_METHOD,
    RECEPTIONIST_PRINCIPAL,
    SET_METHOD,
    TRUSTED_PRINCIPAL,
    CallbackSite,
    receptionist_credential,
    trusted_credential,
)
from tests.test_callback_window import FakeClock

TICKET = "HD-TKT-0001"
NAME = "Ilse Varga"  # made up
NUMBER = "+44 7700 900777"  # made up
NUMBER_STORED = "+447700900777"
PLACE = "[redacted:code]"


class _NoTimers:
    def call_later(self, delay: float, fn: Any) -> Any:
        class _Cancel:
            def cancel(self) -> None:
                return None

        return _Cancel()


def parsed(text: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(text)
    return data


def _quiet(_text: str) -> None:
    return None  # the line that a time limit speaks: not checked here


def tools_for(
    site: CallbackSite,
    *,
    trusted: FrappeClient | None = None,
    sleep: Any = None,
    window: CallbackWindow | None = None,
    say: Any = _quiet,
    message_budget_s: float = 8.0,
) -> ct.CallbackTools:
    transport = site.transport()
    trusted_client = trusted or FrappeClient(
        BASE_URL,
        trusted_credential(),
        session=SessionContext(Secret("MARKER-session")),
        transport=transport,
    )
    frappe = FrappeClient(
        BASE_URL,
        receptionist_credential(),
        session=SessionContext(Secret("MARKER-session")),
        transport=transport,
    )

    async def no_sleep(_seconds: float) -> None:
        return None

    return ct.CallbackTools(
        trusted=trusted_client,
        frappe=frappe,
        ledger=KeyLedger(),
        ticket_id=TICKET,
        window=window or CallbackWindow(clock=lambda: 0.0, scheduler=_NoTimers()),
        message_budget_s=message_budget_s,
        sleep=sleep or no_sleep,
        backoff_s=0.0,
        say=say,
    )


async def _read_back(tools: ct.CallbackTools) -> None:
    assert parsed(tools.offer(callback_committed=True, unanswered=False))["status"] == "offered"
    assert parsed(await tools.propose_callback_details(NAME, NUMBER))["status"] == "held_both"
    tools.caller_turn_started()


def _offered() -> cd.CallbackCollection:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    return c


def _confirmed() -> cd.CallbackCollection:
    c = _offered()
    c.propose(name=NAME, number=NUMBER)
    c.caller_turn_started()
    assert c.confirm().refused is None
    return c


# --- B1: a value the caller rejects is never saved on the old read-back ---------------------------


def test_b1_a_rejected_correction_drops_both_values_and_confirm_is_refused() -> None:
    c = _offered()
    c.propose(name=NAME, number=NUMBER)
    c.caller_turn_started()
    reply = c.propose(number="12345")  # "no, it's 12345": five digits, not a number
    assert reply.which == "number"
    assert c.state is cd.State.CORRECTING
    assert c.held() == (None, None)
    assert c.confirm().refused == "no_readback"


def test_b1_the_old_name_alone_is_not_a_read_back() -> None:
    c = _offered()
    c.propose(name=NAME, number=NUMBER)
    c.caller_turn_started()
    c.propose(number="12345")
    assert c.propose(name=NAME).line == cd.LINE_2  # the number is asked again
    c.caller_turn_started()
    assert c.confirm().refused == "no_readback"


def test_b1_a_new_read_back_needs_a_turn_that_started_after_it() -> None:
    c = _offered()
    c.propose(name=NAME, number=NUMBER)
    c.caller_turn_started()
    c.propose(number="12345")
    c.propose(name=NAME, number="+44 7700 900124")  # the new read-back
    assert c.confirm().refused == "same_turn"
    c.caller_turn_started()
    assert c.confirm().refused is None
    held_number = c.held()[1]
    assert held_number is not None and held_number.reveal() == "+447700900124"


# --- the later yes: a turn counts only if it STARTED after the read-back --------------------------


def test_a_read_back_is_confirmed_only_by_a_turn_that_started_after_it() -> None:
    c = _offered()
    c.caller_turn_started()  # the turn that gave the number starts...
    c.propose(name=NAME, number=NUMBER)  # ...and the read-back comes after it started
    assert c.confirm().refused == "same_turn"
    c.caller_turn_started()  # the caller's yes starts after the read-back
    assert c.confirm().refused is None


def test_a_turn_that_ends_after_the_read_back_but_started_before_it_is_not_the_yes() -> None:
    c = _offered()
    c.caller_turn_started()  # the turn that gave the number: its final transcript arrives late
    c.propose(name=NAME, number=NUMBER)
    assert c.confirm().refused == "same_turn"


# --- B2 (the collection side): a stop is final ----------------------------------------------------


def test_b2_a_give_up_by_time_says_line_7_and_closes() -> None:
    c = _offered()
    c.propose(name=NAME)
    reply = c.give_up_by_time()
    assert reply.line == cd.LINE_7 and reply.promise is False
    assert c.result is cd.Result.GIVEN_UP
    assert c.propose(name=NAME).refused == "closed"


def test_a_time_limit_during_a_send_says_nothing_the_save_decides() -> None:
    c = _confirmed()
    c.begin_send()
    reply = c.give_up_by_time()
    assert reply.line is None and reply.refused == "sent"
    assert c.state is cd.State.SENDING


# --- decline after line 9: no message, and no later stray confirm ---------------------------------


def test_decline_after_line_9_closes_the_message_and_gives_line_6() -> None:
    c = _confirmed()
    c.begin_send()
    c.sent("committed")
    assert c.propose(name="Ada Lovelace").line == cd.LINE_9
    reply = c.decline_message()
    assert reply.line == cd.LINE_6 and reply.promise is False
    c.caller_turn_started()
    assert c.confirm_message().refused is not None
    assert c.propose(name="Ada Lovelace").refused == "sent"


# --- polish 7 and 9 and 10 (collection side) ------------------------------------------------------


def test_p7_a_value_passed_when_refused_is_still_remembered_for_the_mask() -> None:
    c = cd.CallbackCollection()  # not offered: a refused step
    c.remember(name=NAME, number=None)
    names, _ = c.masking_values()
    assert [v.reveal() for v in names] == [NAME]


def test_p10_a_session_that_ended_before_the_send_is_8a() -> None:
    c = _confirmed()
    c.begin_send()
    assert c.sent("session_ended", maybe_landed=False).line == cd.LINE_8A


def test_p10_a_session_that_ended_after_an_attempt_is_8b() -> None:
    c = _confirmed()
    c.begin_send()
    assert c.sent("session_ended", maybe_landed=True).line == cd.LINE_8B


# --- B2 (the tool side): a stop during the retry pause sends nothing more -------------------------


async def test_b2_a_stop_during_the_retry_pause_sends_nothing_more() -> None:
    site = CallbackSite(plan=["in_progress", "commit"])
    holder: list[ct.CallbackTools] = []

    async def stop_during_the_pause(_seconds: float) -> None:
        holder[0].stop()  # an emergency arrives during the pause

    tools = tools_for(site, sleep=stop_during_the_pause)
    holder.append(tools)
    await _read_back(tools)
    assert parsed(await tools.confirm_callback_details())["status"] == "stopped"
    assert len(site.methods(TRUSTED_PRINCIPAL, SET_METHOD)) == 1
    assert site.saved == {}


async def test_b1_a_rejected_correction_in_the_tool_refuses_the_confirm() -> None:
    site = CallbackSite()
    tools = tools_for(site)
    await _read_back(tools)
    assert parsed(await tools.propose_callback_details(None, "12345"))["status"] == "not_usable"
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"
    assert site.attempts == []


async def test_p10_a_session_that_ended_before_the_first_send_is_8a_and_sends_nothing() -> None:
    site = CallbackSite()
    trusted = FrappeClient(
        BASE_URL,
        trusted_credential(),
        session=SessionContext(Secret("MARKER-session")),
        transport=site.transport(),
    )
    trusted.session.end()
    tools = tools_for(site, trusted=trusted)
    await _read_back(tools)
    reply = parsed(await tools.confirm_callback_details())
    assert reply["instruction"] == cd.instruction_for(cd.Reply(line=cd.LINE_8A))
    assert site.attempts == []


class _BrokenClient:
    """A trusted client whose call fails for a reason the client does not report (polish 5)."""

    def __init__(self) -> None:
        self.session = SessionContext()

    async def call(self, *args: Any, **kwargs: Any) -> CallOutcome:
        raise RuntimeError("boom")


async def test_p5_an_unexpected_error_in_the_client_is_unknown_and_gives_8b() -> None:
    tools = tools_for(CallbackSite(), trusted=cast(FrappeClient, _BrokenClient()))
    await _read_back(tools)
    reply = parsed(await tools.confirm_callback_details())
    assert reply["status"] == "not_saved"
    assert reply["instruction"] == cd.instruction_for(cd.Reply(line=cd.LINE_8B))
    assert tools.collection.state is cd.State.CLOSED
    assert tools.collection.result is cd.Result.NOT_SAVED


async def test_p6_decline_after_line_9_sends_no_message_and_gives_line_6() -> None:
    site = CallbackSite()
    tools = tools_for(site)
    await _read_back(tools)
    assert parsed(await tools.confirm_callback_details())["status"] == "saved"
    assert parsed(await tools.propose_callback_details("Ada Lovelace", None))["status"] == (
        "correction_offered"
    )
    tools.caller_turn_started()
    reply = parsed(tools.decline_callback_details())
    instruction = cd.instruction_for(cd.Reply(line=cd.LINE_6))
    assert reply == {"status": "declined", "instruction": instruction}
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"
    assert site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD) == []


async def test_p7_a_value_said_after_the_window_closed_is_remembered_for_the_mask() -> None:
    tools = tools_for(CallbackSite())
    assert parsed(tools.offer(callback_committed=True, unanswered=False))["status"] == "offered"
    assert tools.window is not None
    tools.window.close(End.ESCALATION)
    assert parsed(await tools.propose_callback_details(NAME, None))["status"] == "refused"
    names, _ = tools.collection.masking_values()
    assert [v.reveal() for v in names] == [NAME]


async def test_p9_a_whole_number_is_refused_because_it_loses_its_leading_zero() -> None:
    tools = tools_for(CallbackSite())
    assert parsed(tools.offer(callback_committed=True, unanswered=False))["status"] == "offered"
    text = await tools.propose_callback_details(NAME, 7700900123)  # type: ignore[arg-type]
    assert parsed(text)["status"] == "invalid_arguments"
    assert "7700900123" not in text


# --- the window interface for stage 3 -------------------------------------------------------------


async def test_interface_a_time_limit_says_line_7_once_through_say() -> None:
    clock = FakeClock()
    said: list[str] = []
    tools = tools_for(
        CallbackSite(),
        window=CallbackWindow(clock=clock, scheduler=clock),
        say=said.append,
    )
    assert parsed(tools.offer(callback_committed=True, unanswered=False))["status"] == "offered"
    await tools.propose_callback_details(NAME, None)
    clock.advance(90)
    assert said == [cd.instruction_for(cd.Reply(line=cd.LINE_7))]
    assert tools.collection.result is cd.Result.GIVEN_UP
    assert parsed(await tools.propose_callback_details(NAME, None))["status"] == "refused"


async def test_interface_a_time_limit_during_a_send_says_nothing() -> None:
    clock = FakeClock()
    said: list[str] = []
    site = CallbackSite(plan=["hold"])
    tools = tools_for(site, window=CallbackWindow(clock=clock, scheduler=clock), say=said.append)
    await _read_back(tools)
    task = asyncio.create_task(tools.confirm_callback_details())
    for _ in range(1000):
        if site.methods(TRUSTED_PRINCIPAL, SET_METHOD):
            break
        await asyncio.sleep(0)
    assert tools.window is not None and tools.window.is_open
    clock.advance(LIMIT_TOTAL_S + BACKSTOP_S)  # past the total limit: it really fires here
    assert tools.window.is_open is False and tools.window.end is End.TIME_LIMIT
    assert said == []
    site.release.set()
    assert parsed(await task)["status"] == "saved"


async def test_interface_recovered_closes_as_replaced_and_allows_one_new_offer() -> None:
    clock = FakeClock()
    window = CallbackWindow(clock=clock, scheduler=clock)
    tools = tools_for(CallbackSite(), window=window)
    assert parsed(tools.offer(callback_committed=True, unanswered=False))["status"] == "offered"
    await tools.propose_callback_details(NAME, None)
    tools.recovered()
    assert window.is_open is False and window.end is End.REPLACED
    assert tools.collection.state is cd.State.IDLE
    assert parsed(tools.offer(callback_committed=True, unanswered=True))["status"] == "offered"


async def test_interface_stop_closes_the_window_with_the_given_end() -> None:
    clock = FakeClock()
    window = CallbackWindow(clock=clock, scheduler=clock)
    tools = tools_for(CallbackSite(), window=window)
    tools.offer(callback_committed=True, unanswered=False)
    tools.stop(End.URGENT)
    assert window.is_open is False and window.end is End.URGENT
    assert tools.collection.result is cd.Result.STOPPED


async def test_interface_a_caller_turn_reaches_the_window_and_waits_for_it() -> None:
    clock = FakeClock()
    window = CallbackWindow(clock=clock, scheduler=clock)
    tools = tools_for(CallbackSite(), window=window)
    tools.offer(callback_committed=True, unanswered=False)
    tools.caller_turn_started()
    clock.advance(90)
    assert window.is_open  # the caller is still speaking: the limit waits for the turn
    tools.caller_turn_ended()
    assert window.is_open is False and window.end is End.TIME_LIMIT


# --- B3 and the mask: the name and the number, time-bounded ---------------------------------------


def _held_name(name: str) -> cm.HeldValues:
    return cm.HeldValues(names=[Secret(name)])


def _held_number(number: str) -> cm.HeldValues:
    return cm.HeldValues(numbers=[Secret(number)])


def test_b3_a_name_does_not_break_a_phrase_that_only_looks_like_its_spelling() -> None:
    assert cm.mask_text("This is a test", _held_name("Isa")) == "This is a test"
    assert cm.mask_text("I will be in a meeting", _held_name("Ina")) == "I will be in a meeting"
    assert cm.mask_text("it was as a favour", _held_name("Asa")) == "it was as a favour"


def test_b3_the_spelled_form_of_a_name_is_masked() -> None:
    assert PLACE in cm.mask_text("my name is I s a, thanks", _held_name("Isa"))
    assert PLACE in cm.mask_text("I-s-a", _held_name("Isa"))
    assert PLACE in cm.mask_text("it is Isa", _held_name("Isa"))


def test_b3_a_plain_multi_word_name_and_its_spelled_form_are_masked() -> None:
    assert PLACE in cm.mask_text("my name is Mary Ann Lee.", _held_name("Mary Ann Lee"))
    assert PLACE in cm.mask_text("M a r y A n n L e e", _held_name("Mary Ann Lee"))


def _timed(limit_s: float, run: Any) -> None:
    started = time.perf_counter()
    run()
    elapsed = time.perf_counter() - started
    assert elapsed < limit_s, f"{elapsed:.2f} s is over the {limit_s} s limit"


def test_b3_time_bound_the_reviewers_spaces_after_a_name() -> None:
    held = _held_name("Mary Ann Lee")
    text = "Mary" + " " * 3000 + "x"
    _timed(1.0, lambda: cm.mask_text(text, held))


def test_b3_time_bound_the_reviewers_hyphens_inside_a_name() -> None:
    held = _held_name("A--------B")
    text = "A" + "-" * 40 + "C"
    _timed(1.0, lambda: cm.mask_text(text, held))


def test_b3_time_bound_a_long_transcript_of_near_matches() -> None:
    texts = ["I s a is a Isa in a as a Mary Ann Lee Mary x " * 3000]
    _timed(3.0, lambda: cm.mask_turns(texts, [[0]], _held_name("Isa")))
    _timed(3.0, lambda: cm.mask_turns(texts, [[0]], _held_name("Mary Ann Lee")))


def test_b3_time_bound_a_long_number_with_separators() -> None:
    _timed(3.0, lambda: cm.mask_text("0 " * 60000, _held_number("07700900123")))


# --- polish 1: parts of a name --------------------------------------------------------------------


def test_p1_a_part_of_a_name_is_masked_as_a_whole_word() -> None:
    held = _held_name("Grace Hopper")
    assert "Grace" not in cm.mask_text("Thank you, Grace.", held)
    assert "Hopper" not in cm.mask_text("Ms Hopper", held)
    assert "graceful" in cm.mask_text("a graceful speech", held)


def test_p1_a_part_that_is_a_common_word_stays_a_written_limitation() -> None:
    out = cm.mask_text("I will call Jones.", _held_name("Will Jones"))
    assert "will" in out and "Jones" not in out


# --- polish 2: the number in more spoken and written forms ----------------------------------------


def test_p2_capitalised_spoken_digits_are_masked() -> None:
    held = _held_number("+447700900123")
    assert PLACE in cm.mask_text("Four four seven seven oh oh nine zero oh one two three", held)
    assert PLACE in cm.mask_text("Double five double five", _held_number("5555"))


def test_p2_treble_is_a_repeat() -> None:
    assert PLACE in cm.mask_text("treble five five", _held_number("5555"))


def test_p2_the_national_and_international_written_forms_are_masked() -> None:
    held = _held_number("+447700900123")
    for text in (
        "07700 900123",
        "0044 7700 900123",
        "+44 (0)7700 900123",
        "44/7700/900123",
    ):
        assert PLACE in cm.mask_text(text, held), text


def test_p2_a_name_straight_after_dots_is_masked() -> None:
    held = _held_name("Grace Hopper")
    assert PLACE in cm.mask_text("it is...Grace Hopper", held)
    assert PLACE in cm.mask_text("Mr.Grace Hopper", held)


# --- polish 3: ten or more equal digits are not refused -------------------------------------------


def test_p3_ten_equal_digits_build_and_are_masked() -> None:
    held = _held_number("5555555555")
    assert PLACE in cm.mask_text("five five five five five five five five five five", held)


def test_p3_fifteen_equal_digits_build() -> None:
    held = _held_number("555555555555555")
    assert PLACE in cm.mask_text("five " * 15, held)


# --- the window: one per call, and every close heard ----------------------------------------------


def test_interface_one_window_per_call_across_tickets() -> None:
    clock = FakeClock()
    window = CallbackWindow(clock=clock, scheduler=clock)
    assert window.open("HD-0001", callback_committed=True, verified=False) is True
    window.close(End.ESCALATION)
    assert window.open("HD-0002", callback_committed=True, verified=False) is False


def test_interface_a_listener_hears_every_close_once_including_a_time_limit() -> None:
    clock = FakeClock()
    window = CallbackWindow(clock=clock, scheduler=clock)
    heard: list[End] = []
    window.add_close_listener(heard.append)
    window.open("HD-0001", callback_committed=True, verified=False)
    clock.advance(90)
    window.close(End.URGENT)  # a second close: not heard
    assert heard == [End.TIME_LIMIT]
