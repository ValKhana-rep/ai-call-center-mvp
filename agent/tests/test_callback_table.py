"""S1-4c G2 stage 2d (binding addendum): one table of every state of the callback collection, and
every input against every state.

The table is derived from the accepted rules (PR-G2-LINES.md, condition a to f, the turn rule, the
line 8a/8b split, the one message), not from the code. Each row is one state; the four columns say
what is held, what can be confirmed, what can still be sent, and who closes it. The cells of the
input columns are the status the model gets back. A cell that differs from the code is a finding.

Inputs: P_good (a valid name and number), P_name_bad, P_num_bad (not usable values), P_type (a
whole number: invalid arguments, but still a first step that invalidates a read-back), Confirm,
Decline, TurnStart, TurnEnd, Stop_esc, Stop_urg, Stop_ver, Stop_end (the four stop ends), Recovered,
TimeLimit.
"-" means the call returns nothing to the model.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

import pytest

from receptionist import callback_tools as ct
from receptionist.callback_window import End
from tests.callback_server_fake import (
    ESCALATE_METHOD,
    RECEPTIONIST_PRINCIPAL,
    SET_METHOD,
    TRUSTED_PRINCIPAL,
    CallbackSite,
)
from tests.test_callback_stage2c import NAME, NUMBER, _read_back, parsed, tools_for

# state -> (held, confirmable, can still be sent, closer)
COLUMNS: dict[str, tuple[str, str, str, str]] = {
    "idle": ("nothing", "no", "no", "-"),
    "offered": (
        "nothing",
        "no",
        "yes, a value",
        "the window: a stop, a time limit, a declined value",
    ),
    "name_held": ("name", "no", "yes, the number", "the window, as above"),
    "read_back_same_turn": ("both", "no: same turn", "no", "the window, or the caller's yes"),
    "read_back_confirmable": ("both", "yes", "yes, the save", "the window, or the caller's no"),
    "correcting": ("nothing", "no", "yes, both values", "the window, or the 2nd wrong value"),
    "sending_first": (
        "both, sent",
        "no",
        "no",
        "the answer, or a stop (the request is not recalled)",
    ),
    "sending_retry_pause": ("both, sent", "no", "no", "the answer, or a stop in the pause"),
    "sending_second": ("both, sent", "no", "no", "the answer, or a stop during it"),
    "saved": ("both, saved", "no offer", "a correction offer only", "line 9 offer, or a stop"),
    "not_saved_refused": ("both, not saved", "no", "no", "closed by the answer (8a)"),
    "not_saved_unknown": ("both, not saved", "no", "no", "closed by the answer (8b)"),
    "declined": ("nothing", "no", "no", "the decline (6)"),
    "given_up": ("nothing", "no", "no", "the 2nd wrong value or a 3rd read-back (7)"),
    "stopped_esc": ("nothing", "no", "no", "stop(end 4): the window ends with 4"),
    "stopped_urg": ("nothing", "no", "no", "stop(end 5): the window ends with 5"),
    "stopped_ver": ("nothing", "no", "no", "stop(end 6): the window ends with 6"),
    "stopped_end": ("nothing", "no", "no", "stop(end 8): the window ends with 8"),
    "recovered": ("nothing", "no", "no", "recovered(): the window ends with 7"),
    "line9_offered": (
        "both, saved",
        "yes, after a new caller turn",
        "the message only",
        "a stop or recovered",
    ),
    "line9_confirmable": ("both, saved", "yes", "the message only", "a stop or recovered"),
    "message_sending": ("both, saved", "no", "no", "the message answer, or a stop"),
    "message_sent": ("both, saved", "no", "no", "closed by the answer (10)"),
    "message_not_left": ("both, saved", "no", "no", "closed by the answer (11)"),
}

INPUTS = [
    "P_good",
    "P_name_bad",
    "P_num_bad",
    "P_type",
    "Confirm",
    "Decline",
    "TurnStart",
    "TurnEnd",
    "Stop_esc",
    "Stop_urg",
    "Stop_ver",
    "Stop_end",
    "Recovered",
    "TimeLimit",
]
# The status per row and input, derived from the rules. Unlisted inputs are "-" (no reply) or
# invalid_arguments (P_type: the type is refused before anything else, in every state).
CELLS: dict[str, dict[str, str]] = {
    "idle": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "offered": {
        "P_good": "held_both",
        "P_name_bad": "not_usable",
        "P_num_bad": "not_usable",
        "Confirm": "refused",
        "Decline": "declined",
    },
    "name_held": {
        "P_good": "held_both",
        "P_name_bad": "not_usable",
        "P_num_bad": "not_usable",
        "Confirm": "refused",
        "Decline": "declined",
    },
    "read_back_same_turn": {
        "P_good": "held_both",
        "P_name_bad": "not_usable",
        "P_num_bad": "not_usable",
        "Confirm": "refused",
        "Decline": "declined",
    },
    "read_back_confirmable": {
        "P_good": "held_both",
        "P_name_bad": "not_usable",
        "P_num_bad": "not_usable",
        "Confirm": "saved",
        "Decline": "declined",
    },
    "correcting": {
        "P_good": "held_both",
        "P_name_bad": "given_up",
        "P_num_bad": "given_up",
        "Confirm": "refused",
        "Decline": "declined",
    },
    "sending_first": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "sending_retry_pause": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "sending_second": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "saved": {
        "P_good": "correction_offered",
        "P_name_bad": "correction_offered",
        "P_num_bad": "correction_offered",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "not_saved_refused": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "not_saved_unknown": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "declined": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "given_up": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "stopped_esc": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "stopped_urg": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "stopped_ver": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "stopped_end": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "recovered": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "line9_offered": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "declined",
    },
    "line9_confirmable": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "message_left",
        "Decline": "declined",
    },
    "message_sending": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "message_sent": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
    "message_not_left": {
        "P_good": "refused",
        "P_name_bad": "refused",
        "P_num_bad": "refused",
        "Confirm": "refused",
        "Decline": "nothing_to_do",
    },
}
# the window's end after a stop or a recovery, for the rows that are closed by one
ENDS: dict[str, End] = {
    "stopped_esc": End.ESCALATION,
    "stopped_urg": End.URGENT,
    "stopped_ver": End.VERIFIED,
    "stopped_end": End.CALL_END,
    "recovered": End.REPLACED,
}


@dataclass
class Built:
    tools: ct.CallbackTools
    site: CallbackSite
    pending: asyncio.Task[str] | None = None
    gate: asyncio.Event | None = None


async def _wait_for(pred: Callable[[], bool]) -> None:
    for _ in range(2000):
        if pred():
            return
        await asyncio.sleep(0)
    raise AssertionError("the expected request never started")


async def _sending(plan: list[str], pause: bool = False) -> Built:
    site = CallbackSite(plan=plan)
    gate = asyncio.Event()

    async def sleep(_s: float) -> None:
        await gate.wait()

    tools = tools_for(site, sleep=sleep if pause else None)
    await _read_back(tools)
    task = asyncio.create_task(tools.confirm_callback_details())
    await _wait_for(lambda: len(site.methods(TRUSTED_PRINCIPAL, SET_METHOD)) >= 1)
    if pause:
        await _wait_for(lambda: len(site.methods(TRUSTED_PRINCIPAL, SET_METHOD)) == 1)
    return Built(tools, site, task, gate)


async def _build(row: str) -> Built:
    if row == "sending_first":
        return await _sending(["hold"])
    if row == "sending_retry_pause":
        return await _sending(["timeout_before", "commit"], pause=True)
    if row == "sending_second":
        return await _sending(["timeout_before", "hold"])
    message_plan = {"message_sending": ["hold"], "message_not_left": ["timeout_before"] * 2}
    site = CallbackSite(
        plan=["refuse"] if row == "not_saved_refused" else [],
        escalate_plan=message_plan.get(row, []),
    )
    if row == "not_saved_unknown":
        site.plan = ["timeout_before", "timeout_before"]
    tools = tools_for(site)
    if row in (
        "not_saved_refused",
        "not_saved_unknown",
        "saved",
        "line9_offered",
        "line9_confirmable",
        "message_sending",
        "message_sent",
        "message_not_left",
    ):
        await _read_back(tools)
        assert parsed(await tools.confirm_callback_details())["status"] in ("saved", "not_saved")
        if row in ("not_saved_refused", "not_saved_unknown", "saved"):
            return Built(tools, site)
        assert (
            parsed(await tools.propose_callback_details("Ada Lovelace", None))["status"]
            == "correction_offered"
        )
        if row == "line9_offered":
            return Built(tools, site)
        tools.caller_turn_started()
        if row == "line9_confirmable":
            return Built(tools, site)
        task = asyncio.create_task(tools.confirm_callback_details())
        if row == "message_sending":
            await _wait_for(lambda: len(site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD)) >= 1)
            return Built(tools, site, task)
        await task  # message_sent: queued; message_not_left: both attempts timed out
        return Built(tools, site)
    if row == "offered":
        tools.offer(callback_committed=True, unanswered=False)
    elif row == "name_held":
        tools.offer(callback_committed=True, unanswered=False)
        await tools.propose_callback_details(NAME, None)
    elif row == "read_back_same_turn":
        # the read-back is spoken in the same caller turn that gave the values: no turn has started
        tools.offer(callback_committed=True, unanswered=False)
        assert parsed(await tools.propose_callback_details(NAME, NUMBER))["status"] == "held_both"
    elif row == "read_back_confirmable":
        await _read_back(tools)  # _read_back starts the next caller turn after the read-back
    elif row == "correcting":
        await _read_back(tools)
        await tools.propose_callback_details(None, "12345")
    elif row == "declined":
        tools.offer(callback_committed=True, unanswered=False)
        tools.decline_callback_details()
    elif row == "given_up":
        tools.offer(callback_committed=True, unanswered=False)
        await tools.propose_callback_details("1", None)
        await tools.propose_callback_details("2", None)
    elif row.startswith("stopped_"):
        tools.offer(callback_committed=True, unanswered=False)
        tools.stop(
            {
                "stopped_esc": End.ESCALATION,
                "stopped_urg": End.URGENT,
                "stopped_ver": End.VERIFIED,
                "stopped_end": End.CALL_END,
            }[row]
        )
    elif row == "recovered":
        tools.offer(callback_committed=True, unanswered=False)
        tools.recovered()
    return Built(tools, site)


async def _apply(tools: ct.CallbackTools, inp: str) -> str | None:
    if inp == "P_good":
        return await tools.propose_callback_details(NAME, NUMBER)
    if inp == "P_name_bad":
        return await tools.propose_callback_details("1", None)
    if inp == "P_num_bad":
        return await tools.propose_callback_details(None, "12345")
    if inp == "P_type":
        return await tools.propose_callback_details(None, 12345)  # type: ignore[arg-type]
    if inp == "Confirm":
        return await tools.confirm_callback_details()
    if inp == "Decline":
        return tools.decline_callback_details()
    if inp == "TurnStart":
        tools.caller_turn_started()
    elif inp == "TurnEnd":
        tools.caller_turn_ended()
    elif inp.startswith("Stop_"):
        tools.stop(
            {
                "Stop_esc": End.ESCALATION,
                "Stop_urg": End.URGENT,
                "Stop_ver": End.VERIFIED,
                "Stop_end": End.CALL_END,
            }[inp]
        )
    elif inp == "Recovered":
        tools.recovered()
    elif inp == "TimeLimit" and tools.window is not None and tools.window.is_open:
        tools.window.close(End.TIME_LIMIT)
    return None


def _expected(row: str, inp: str) -> str:
    if inp == "P_type":
        return "invalid_arguments"  # refused before anything else, in every state
    if inp in CELLS[row]:
        return CELLS[row][inp]
    return "-"


ROWS = list(COLUMNS)
# a time limit closes the window only: it does not end an open line 9 offer (the rules name stop
# and recovery), so it is not in this list
STOPPING = ("Stop_esc", "Stop_urg", "Stop_ver", "Stop_end", "Recovered")


@pytest.mark.parametrize("row", ROWS)
@pytest.mark.parametrize("inp", INPUTS)
async def test_every_state_against_every_input(row: str, inp: str) -> None:
    built = await _build(row)
    try:
        before_sent = len(built.site.methods(TRUSTED_PRINCIPAL, SET_METHOD))
        reply = await _apply(built.tools, inp)
        status = "-" if reply is None else parsed(reply)["status"]
        assert status == _expected(row, inp), f"{row} x {inp}"
        if inp == "Confirm" and row == "read_back_confirmable":
            assert len(built.site.methods(TRUSTED_PRINCIPAL, SET_METHOD)) == before_sent + 1
        if inp in STOPPING:
            # after a stop or a recovery nothing more can be sent: the follow-up confirm is refused
            # in every state, and no message request is added (one already on its way is kept)
            messages = len(built.site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD))
            after = parsed(await built.tools.confirm_callback_details())["status"]
            assert after == "refused", f"{row} x {inp} then Confirm"
            assert len(built.site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD)) == messages
        if row == "line9_confirmable" and inp == "Confirm":
            assert len(built.site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD)) == 1
        if row in ENDS and inp in ("Recovered", "Stop_esc", "Stop_urg", "Stop_ver", "Stop_end"):
            window = built.tools.window
            assert window is not None and window.end == ENDS[row]
    finally:
        if built.gate is not None:
            built.gate.set()
        built.site.release.set()
        if built.pending is not None:
            await built.pending
