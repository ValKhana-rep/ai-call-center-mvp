"""S1-4c G2 stage 2: the two model tools, the keyed save and the one message, against the G1 fake.

The tools run on the real FrappeClient over an httpx2 mock transport
(tests/callback_server_fake.py). The proofs: the exact key and body of every attempt, the trusted
client as the only save path, line 5
and line 9 only after ``committed``, the bounded retries, the time bound, cancellation, stop and
concurrency. Canary: one made-up name and number, searched for in every result, log record and repr.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

import pytest

from receptionist import callback_details as cd
from receptionist import callback_tools as ct
from receptionist.callback_window import CallbackWindow, End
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

TICKET = "HD-TKT-0001"
NAME = "Ilse Varga"  # made up: the canary name
NUMBER = "+44 7700 900777"  # made up: the canary number
NUMBER_STORED = "+447700900777"
CANARY = ("Varga", "Ilse", "900777", "7700 900")
UUID_HEX = re.compile(r"[0-9a-f]{32}")


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def call_later(self, delay: float, fn: Any) -> Any:  # the limits are not under test here
        class _Timer:
            def cancel(self) -> None:
                return None

        return _Timer()


def make(
    site: CallbackSite,
    *,
    budget_s: float = 8.0,
    message_budget_s: float = 8.0,
    window_open: bool = True,
    verified: bool = False,
) -> ct.CallbackTools:
    transport = site.transport()
    trusted = FrappeClient(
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
    window = CallbackWindow(clock=Clock(), scheduler=Clock())
    if window_open:
        window.open(TICKET, callback_committed=True, verified=False)
    tools = ct.CallbackTools(
        trusted=trusted,
        frappe=frappe,
        ledger=KeyLedger(),
        ticket_id=TICKET,
        window=window,
        say=lambda _text: None,  # stage 2d: a window needs a synchronous say
        may_collect=lambda: not verified,
        budget_s=budget_s,
        message_budget_s=message_budget_s,
        sleep=_no_sleep,
        backoff_s=0.0,
    )
    return tools


def win(tools: ct.CallbackTools) -> CallbackWindow:
    assert tools.window is not None
    return tools.window


async def _no_sleep(_seconds: float) -> None:
    return None


def parsed(text: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(text)
    return data


async def offered(tools: ct.CallbackTools) -> None:
    assert parsed(tools.offer(callback_committed=True, unanswered=False))["status"] == "offered"


async def held(tools: ct.CallbackTools) -> None:
    await offered(tools)
    assert parsed(await tools.propose_callback_details(NAME, NUMBER))["status"] == "held_both"


async def confirmed(tools: ct.CallbackTools) -> None:
    await held(tools)
    tools.caller_turn_started()


def no_canary(text: str) -> None:
    for value in CANARY:
        assert value not in text, value


# --------------------------------------------------------------------------------------------------


async def test_a_propose_before_line_1_is_refused_and_sends_nothing() -> None:
    site = CallbackSite()
    tools = make(site)
    result = await tools.propose_callback_details(NAME, NUMBER)
    assert parsed(result)["status"] == "refused"
    assert site.attempts == []


async def test_a_verified_caller_is_never_offered_and_never_sent() -> None:
    site = CallbackSite()
    tools = make(site, verified=True)
    assert parsed(tools.offer(callback_committed=True, unanswered=False))["status"] == "refused"
    assert parsed(await tools.propose_callback_details(NAME, NUMBER))["status"] == "refused"
    assert site.attempts == []


async def test_a_closed_window_refuses_the_values() -> None:
    site = CallbackSite()
    tools = make(site)
    await offered(tools)
    win(tools).close(End.ESCALATION)
    assert parsed(await tools.propose_callback_details(NAME, NUMBER))["status"] == "refused"
    assert site.attempts == []


async def test_line_1_and_line_1b_both_open_the_offer() -> None:
    tools = make(CallbackSite(), window_open=False)
    first = parsed(tools.offer(callback_committed=True, unanswered=False))
    assert first["instruction"].startswith(cd.LINE_1)
    assert win(tools).is_open
    other = make(CallbackSite(), window_open=False)
    assert parsed(other.offer(callback_committed=True, unanswered=True))["instruction"].startswith(
        cd.LINE_1B
    )


# --------------------------------------------------------------------------------------------------


async def test_both_values_held_say_read_back_and_carry_no_value() -> None:
    site = CallbackSite()
    tools = make(site)
    await offered(tools)
    text = await tools.propose_callback_details(NAME, NUMBER)
    reply = parsed(text)
    assert reply["status"] == "held_both"
    assert "read back" in reply["instruction"].lower()
    assert "digits" in reply["instruction"].lower()
    no_canary(text)
    assert site.attempts == []


async def test_a_name_alone_gets_line_2() -> None:
    tools = make(CallbackSite())
    await offered(tools)
    reply = parsed(await tools.propose_callback_details(NAME, None))
    assert reply["instruction"].startswith(cd.LINE_2)


async def test_a_wrong_name_is_named_by_which_and_asked_again_without_a_value() -> None:
    tools = make(CallbackSite())
    await offered(tools)
    text = await tools.propose_callback_details("ayla@example.com", None)
    reply = parsed(text)
    assert reply == {"status": "not_usable", "which": "name", "instruction": reply["instruction"]}
    assert "again" in reply["instruction"].lower()
    assert "example" not in text


async def test_a_second_wrong_value_gives_line_7_and_closes() -> None:
    site = CallbackSite()
    tools = make(site)
    await offered(tools)
    await tools.propose_callback_details("1234", None)
    reply = parsed(await tools.propose_callback_details(None, "123"))
    assert reply["instruction"].startswith(cd.LINE_7)
    assert site.attempts == []


async def test_a_whole_number_is_refused_because_it_would_lose_its_leading_zero() -> None:
    tools = make(CallbackSite())
    await offered(tools)
    text = await tools.propose_callback_details(NAME, 447700900777)  # type: ignore[arg-type]
    assert parsed(text)["status"] == "invalid_arguments"
    no_canary(text)


async def test_a_value_of_the_wrong_type_gives_a_fixed_code_and_no_value() -> None:
    tools = make(CallbackSite())
    await offered(tools)
    text = await tools.propose_callback_details(["Ilse", "Varga"], None)  # type: ignore[arg-type]
    assert parsed(text)["status"] == "invalid_arguments"
    no_canary(text)


# --------------------------------------------------------------------------------------------------


async def test_confirm_in_the_same_turn_is_refused_and_sends_nothing() -> None:
    site = CallbackSite()
    tools = make(site)
    await held(tools)
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"
    assert site.attempts == []


async def test_a_committed_save_gives_line_5_exactly_with_one_key_and_the_exact_body() -> None:
    site = CallbackSite()
    tools = make(site)
    await confirmed(tools)
    text = await tools.confirm_callback_details()
    reply = parsed(text)
    assert reply == {"status": "saved", "instruction": cd.LINE_5}
    saves = site.methods(TRUSTED_PRINCIPAL, SET_METHOD)
    assert len(saves) == 1
    assert UUID_HEX.fullmatch(saves[0].key or "")
    assert saves[0].body == {"ticket_id": TICKET, "name": NAME, "number": NUMBER_STORED}
    assert site.saved == {TICKET: saves[0].body}
    assert win(tools).is_open is False


async def test_the_save_never_goes_through_the_receptionist_client() -> None:
    site = CallbackSite()
    tools = make(site)
    await confirmed(tools)
    await tools.confirm_callback_details()
    assert site.methods(RECEPTIONIST_PRINCIPAL, SET_METHOD) == []
    assert len(site.methods(TRUSTED_PRINCIPAL, SET_METHOD)) == 1


# stage 2f: "error" (a 500) left this list: the write can remain, so it is 8b (test_callback_stage2e)
@pytest.mark.parametrize("behaviour", ["refuse", "invalid", "conflict"])
async def test_a_refused_or_failed_save_gives_line_8a_and_one_attempt(behaviour: str) -> None:
    site = CallbackSite(plan=[behaviour])
    tools = make(site)
    await confirmed(tools)
    reply = parsed(await tools.confirm_callback_details())
    assert reply["instruction"].startswith(cd.LINE_8A)
    assert reply["instruction"] == cd.instruction_for(cd.Reply(line=cd.LINE_8A))
    assert len(site.attempts) == 1
    assert site.saved == {}


async def test_a_lost_answer_after_a_commit_replays_the_key_and_gives_line_5() -> None:
    site = CallbackSite(plan=["commit_then_timeout"])
    tools = make(site)
    await confirmed(tools)
    reply = parsed(await tools.confirm_callback_details())
    assert reply == {"status": "saved", "instruction": cd.LINE_5}
    attempts = site.methods(TRUSTED_PRINCIPAL, SET_METHOD)
    assert len(attempts) == 2
    assert attempts[0].key == attempts[1].key and attempts[0].body == attempts[1].body
    assert len(site.saved) == 1


async def test_two_timeouts_before_the_commit_give_line_8b_with_the_same_key() -> None:
    site = CallbackSite(plan=["timeout_before", "timeout_before"])
    tools = make(site)
    await confirmed(tools)
    reply = parsed(await tools.confirm_callback_details())
    assert reply["instruction"].startswith(cd.LINE_8B)
    attempts = site.methods(TRUSTED_PRINCIPAL, SET_METHOD)
    assert len(attempts) == 2
    assert attempts[0].key == attempts[1].key and attempts[0].body == attempts[1].body
    assert site.saved == {}


async def test_a_retryable_refusal_after_a_timeout_may_have_landed_so_it_is_8b() -> None:
    site = CallbackSite(plan=["timeout_before", "error"])  # the client's same-key retry is refused
    tools = make(site)
    await confirmed(tools)
    reply = parsed(await tools.confirm_callback_details())
    assert reply["instruction"] == cd.instruction_for(cd.Reply(line=cd.LINE_8B))
    attempts = site.methods(TRUSTED_PRINCIPAL, SET_METHOD)
    assert len(attempts) == 2 and attempts[0].key == attempts[1].key


async def test_operation_in_progress_is_retried_with_the_same_key_then_commits() -> None:
    site = CallbackSite(plan=["in_progress", "in_progress", "commit"])
    tools = make(site)
    await confirmed(tools)
    reply = parsed(await tools.confirm_callback_details())
    assert reply == {"status": "saved", "instruction": cd.LINE_5}
    attempts = site.methods(TRUSTED_PRINCIPAL, SET_METHOD)
    assert len(attempts) == 3
    assert len({a.key for a in attempts}) == 1
    assert len({json.dumps(a.body, sort_keys=True) for a in attempts}) == 1


async def test_operation_in_progress_past_the_bound_gives_line_8b() -> None:
    site = CallbackSite(plan=["in_progress"] * 6)
    tools = make(site)
    await confirmed(tools)
    reply = parsed(await tools.confirm_callback_details())
    assert reply["instruction"].startswith(cd.LINE_8B)
    attempts = site.methods(TRUSTED_PRINCIPAL, SET_METHOD)
    assert len(attempts) == cd.MAX_RETRIES + 1
    assert len({a.key for a in attempts}) == 1


async def test_a_save_past_the_time_bound_is_unknown_gives_line_8b_and_sends_nothing_more() -> None:
    site = CallbackSite(plan=["hold"])
    tools = make(site, budget_s=0.05)
    await confirmed(tools)
    reply = parsed(await tools.confirm_callback_details())
    assert reply["instruction"].startswith(cd.LINE_8B)
    assert len(site.methods(TRUSTED_PRINCIPAL, SET_METHOD)) == 1
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"


async def test_a_second_save_of_the_same_ticket_under_a_new_key_is_refused() -> None:
    site = CallbackSite()
    first = make(site)
    await confirmed(first)
    await first.confirm_callback_details()
    second = make(site)
    await confirmed(second)
    reply = parsed(await second.confirm_callback_details())
    assert reply["instruction"].startswith(cd.LINE_8A)
    assert len(site.saved) == 1


# --------------------------------------------------------------------------------------------------


async def _until_attempt(site: CallbackSite, count: int = 1) -> None:
    for _ in range(1000):
        if len(site.methods(TRUSTED_PRINCIPAL, SET_METHOD)) >= count:
            return
        await asyncio.sleep(0)
    raise AssertionError("the save never left")


async def test_two_confirms_and_a_propose_during_a_send_send_one_request_only() -> None:
    site = CallbackSite(plan=["hold"])
    tools = make(site)
    await confirmed(tools)
    first = asyncio.create_task(tools.confirm_callback_details())
    await _until_attempt(site)
    second = parsed(await tools.confirm_callback_details())
    during = parsed(await tools.propose_callback_details("Ada Lovelace", None))
    assert second["status"] == "refused" and during["status"] == "refused"
    site.release.set()
    # stage 2e, ruling: a different value said during the save is a correction, so line 9 ALONE
    # comes with the saved result (no promise, never line 5 beside it); still one request only
    saved = parsed(await first)
    assert saved["status"] == "saved"
    assert saved["instruction"] == cd.instruction_for(cd.Reply(line=cd.LINE_9))
    attempts = site.methods(TRUSTED_PRINCIPAL, SET_METHOD)
    assert len(attempts) == 1


async def test_a_stop_during_the_send_records_the_answer_and_speaks_nothing() -> None:
    site = CallbackSite(plan=["hold"])
    tools = make(site)
    await confirmed(tools)
    task = asyncio.create_task(tools.confirm_callback_details())
    await _until_attempt(site)
    tools.stop()
    site.release.set()
    reply = parsed(await task)
    assert reply == {"status": "stopped"}
    assert "instruction" not in reply
    assert len(site.saved) == 1  # the answer is recorded by the server; nothing is said
    assert tools.outcome is not None and tools.outcome.status == "committed"


async def test_a_cancelled_send_keeps_its_key_and_sends_nothing_more() -> None:
    site = CallbackSite(plan=["hold"])
    tools = make(site)
    await confirmed(tools)
    task = asyncio.create_task(tools.confirm_callback_details())
    await _until_attempt(site)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert tools.collection.result is cd.Result.NOT_SAVED
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"
    assert len(site.methods(TRUSTED_PRINCIPAL, SET_METHOD)) == 1


# --------------------------------------------------------------------------------------------------


async def _saved(site: CallbackSite) -> ct.CallbackTools:
    tools = make(site)
    await confirmed(tools)
    assert parsed(await tools.confirm_callback_details())["instruction"] == cd.LINE_5
    return tools


async def test_a_correction_after_a_commit_gets_line_9_once_and_no_value_is_held() -> None:
    site = CallbackSite()
    tools = await _saved(site)
    first = parsed(await tools.propose_callback_details("Ada Lovelace", None))
    assert first["instruction"].startswith(cd.LINE_9)
    assert "Ada" not in json.dumps(first)
    second = parsed(await tools.propose_callback_details("Ada Lovelace", None))
    assert second["status"] == "refused"
    assert len(site.attempts) == 1


async def test_the_message_is_left_after_line_9_and_a_new_caller_turn() -> None:
    site = CallbackSite()
    tools = await _saved(site)
    await tools.propose_callback_details("Ada Lovelace", None)
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"  # same turn
    tools.caller_turn_started()
    reply = parsed(await tools.confirm_callback_details())
    assert reply["instruction"].startswith(cd.LINE_10)
    assert reply["instruction"] == cd.instruction_for(cd.Reply(line=cd.LINE_10))
    assert len(site.escalations) == 1
    assert site.methods(TRUSTED_PRINCIPAL, ESCALATE_METHOD) == []
    message = site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD)
    assert len(message) == 1
    body = message[0].body
    assert body["request_type"] == "message"
    assert body["summary"] == ct.MESSAGE_TEXT + f" Callback ticket: {TICKET}"
    assert len(body["summary"]) <= 140
    assert UUID_HEX.fullmatch(message[0].key or "")
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"  # once per call


async def test_the_fixed_message_text_is_the_spec_text_and_names_no_value() -> None:
    assert ct.MESSAGE_TEXT == (
        "The caller says the name or number noted for the callback needs correcting. "
        "Do not rely on it."
    )
    site = CallbackSite()
    tools = await _saved(site)
    # stage 2f: line 9 only for a value that differs (this proposed the saved values again)
    await tools.propose_callback_details("Ada Lovelace", None)
    tools.caller_turn_started()
    await tools.confirm_callback_details()
    message = site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD)[0].body["summary"]
    assert message == ct.MESSAGE_TEXT + f" Callback ticket: {TICKET}"
    no_canary(message)


async def test_a_long_ticket_id_leaves_the_id_out_of_the_message() -> None:
    long_ticket = "HD-" + "9" * 130
    site = CallbackSite()
    tools = make(site)
    tools.ticket_id = long_ticket
    await confirmed(tools)
    await tools.confirm_callback_details()
    await tools.propose_callback_details("Ada Lovelace", None)
    tools.caller_turn_started()
    await tools.confirm_callback_details()
    body = site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD)[0].body
    assert body["summary"] == ct.MESSAGE_TEXT


async def test_a_message_past_its_bound_gives_line_11_and_no_second_message() -> None:
    site = CallbackSite()
    site.escalate_plan = ["hold"]
    tools = make(site, message_budget_s=0.05)
    await confirmed(tools)
    assert parsed(await tools.confirm_callback_details())["status"] == "saved"
    await tools.propose_callback_details("Ada Lovelace", None)
    tools.caller_turn_started()
    reply = parsed(await tools.confirm_callback_details())
    assert reply["instruction"] == cd.instruction_for(cd.Reply(line=cd.LINE_11))
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"


async def test_a_message_that_is_not_committed_gives_line_11_and_no_second_message() -> None:
    site = CallbackSite()
    site.escalate_plan = ["error"]
    tools = await _saved(site)
    await tools.propose_callback_details("Ada Lovelace", None)
    tools.caller_turn_started()
    reply = parsed(await tools.confirm_callback_details())
    assert reply["instruction"].startswith(cd.LINE_11)
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"
    assert len(site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD)) == 1


async def test_no_line_9_and_no_message_after_a_save_that_was_not_committed() -> None:
    site = CallbackSite(plan=["refuse"])
    tools = make(site)
    await confirmed(tools)
    await tools.confirm_callback_details()
    reply = parsed(await tools.propose_callback_details("Ada Lovelace", None))
    assert reply["status"] == "refused"
    assert site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD) == []


# --------------------------------------------------------------------------------------------------


async def test_the_canary_is_in_no_result_no_log_record_and_no_repr(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    site = CallbackSite(plan=["in_progress", "commit_then_timeout"])
    tools = make(site)
    results: list[str] = [tools.offer(callback_committed=True, unanswered=False)]
    results.append(await tools.propose_callback_details(NAME, NUMBER))
    results.append(await tools.propose_callback_details("ayla@example.com", None))
    results.append(await tools.propose_callback_details(NAME, NUMBER))
    tools.caller_turn_started()
    results.append(await tools.confirm_callback_details())
    results.append(await tools.propose_callback_details(NAME, None))
    tools.caller_turn_started()
    results.append(await tools.confirm_callback_details())
    for text in results:
        no_canary(text)
    for record in caplog.records:
        no_canary(record.getMessage())
        no_canary(repr(record.__dict__))
    no_canary(repr(tools))
    no_canary(repr(tools.collection))
    no_canary(repr(Secret("x")))


async def test_the_bound_is_eight_seconds_and_a_cut_save_returns_within_its_bound() -> None:
    assert ct.SAVE_BUDGET_S == 8.0
    site = CallbackSite(plan=["hold"])
    tools = make(site, budget_s=0.2)
    await confirmed(tools)
    started = time.monotonic()
    reply = parsed(await tools.confirm_callback_details())
    elapsed = time.monotonic() - started
    assert reply["instruction"] == cd.instruction_for(cd.Reply(line=cd.LINE_8B))
    assert elapsed < 1.0  # the bound is 0.2 s; a bound five times longer would fail here


async def test_a_late_answer_after_the_bound_changes_nothing_the_caller_was_told() -> None:
    site = CallbackSite(plan=["commit_hold"])  # the server stores the save; its answer is late
    tools = make(site, budget_s=0.05)
    await confirmed(tools)
    told = parsed(await tools.confirm_callback_details())
    assert told["instruction"] == cd.instruction_for(cd.Reply(line=cd.LINE_8B))
    before = (tools.collection.result, tools.collection.state, tools.outcome)
    site.release.set()  # the late committed answer arrives now
    for _ in range(20):
        await asyncio.sleep(0)
    assert (tools.collection.result, tools.collection.state, tools.outcome) == before
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"
    assert len(site.methods(TRUSTED_PRINCIPAL, SET_METHOD)) == 1  # no second send
    assert len(site.saved) == 1  # the server did store it; the caller was not told "saved"


# --- decline_callback_details: no arguments, no server call ----------------------------------


async def test_decline_after_line_1_closes_without_a_save_and_says_line_6() -> None:
    site = CallbackSite()
    tools = make(site)
    await offered(tools)
    reply = parsed(tools.decline_callback_details())
    assert reply == {
        "status": "declined",
        "instruction": cd.instruction_for(cd.Reply(line=cd.LINE_6)),
    }
    assert win(tools).is_open is False and win(tools).end is End.DECLINED
    assert site.attempts == []
    assert parsed(await tools.propose_callback_details(NAME, NUMBER))["status"] == "refused"
    assert parsed(tools.offer(callback_committed=True, unanswered=False))["status"] == "refused"


async def test_decline_drops_the_values_from_the_collection_and_keeps_them_for_the_mask() -> None:
    tools = make(CallbackSite())
    await held(tools)
    tools.decline_callback_details()
    assert tools.collection.held() == (None, None)
    names, numbers = tools.collection.masking_values()
    assert [v.reveal() for v in names] == [NAME]
    assert [v.reveal() for v in numbers] == [NUMBER_STORED]


async def test_decline_before_any_offer_does_nothing() -> None:
    tools = make(CallbackSite(), window_open=False)
    assert parsed(tools.decline_callback_details()) == {"status": "nothing_to_do"}
    assert tools.collection.state is cd.State.IDLE


async def test_decline_after_the_window_closed_does_nothing_and_says_so() -> None:
    tools = make(CallbackSite())
    await offered(tools)
    win(tools).close(End.ESCALATION)
    before = tools.collection.state
    assert parsed(tools.decline_callback_details()) == {"status": "nothing_to_do"}
    assert tools.collection.state is before
    assert tools.collection.result is cd.Result.NONE


async def test_decline_after_a_save_or_during_a_send_does_nothing() -> None:
    saved = await _saved(CallbackSite())
    assert parsed(saved.decline_callback_details()) == {"status": "nothing_to_do"}
    assert saved.collection.result is cd.Result.SAVED

    site = CallbackSite(plan=["hold"])
    sending = make(site)
    await confirmed(sending)
    task = asyncio.create_task(sending.confirm_callback_details())
    await _until_attempt(site)
    assert parsed(sending.decline_callback_details()) == {"status": "nothing_to_do"}
    site.release.set()
    await task
    assert len(site.saved) == 1


async def test_decline_is_not_offered_again_and_its_text_names_no_value() -> None:
    tools = make(CallbackSite())
    await held(tools)
    text = tools.decline_callback_details()
    no_canary(text)
    assert parsed(tools.decline_callback_details()) == {"status": "nothing_to_do"}
    assert parsed(tools.offer(callback_committed=True, unanswered=True))["status"] == "refused"
