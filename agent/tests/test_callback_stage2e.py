"""S1-4c G2 stage 2e: the third interim review (B5, B6, polish 1 to 6) and the coordinator's two
rules for the whole module.

Written before the code it tests (red first, run against the stage 2d code). Synthetic values only.

- Once one send has left without a clear answer: "saved" only on a real committed, else 8b. Only a
  refusal of the first send, or nothing sent, gives 8a. The message: line 10 only on a real
  committed, else line 11.
- A yes counts only for a question this session has asked, and only after it was asked.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import warnings
from collections.abc import Callable
from typing import Any

import pytest

from receptionist import callback_details as cd
from receptionist import callback_tools as ct
from receptionist.callback_window import BACKSTOP_S, LIMIT_TOTAL_S, CallbackWindow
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
from tests.test_callback_stage2c import NAME, NUMBER, TICKET, _read_back, parsed, tools_for
from tests.test_callback_window import FakeClock

OTHER = "Ada Lovelace"  # made up


def _said(line: str) -> str:
    return cd.instruction_for(cd.Reply(line=line))


def _saves(site: CallbackSite) -> int:
    return len(site.methods(TRUSTED_PRINCIPAL, SET_METHOD))


def _messages(site: CallbackSite) -> int:
    return len(site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD))


async def _until(pred: Callable[[], bool]) -> None:
    for _ in range(3000):
        if pred():
            return
        await asyncio.sleep(0)
    raise AssertionError("the expected request never started")


async def _sending(plan: list[str]) -> tuple[ct.CallbackTools, CallbackSite, asyncio.Task[str]]:
    site = CallbackSite(plan=plan)
    tools = tools_for(site)
    await _read_back(tools)
    task = asyncio.create_task(tools.confirm_callback_details())
    await _until(lambda: _saves(site) == 1)
    return tools, site, task


async def _line_9(tools: ct.CallbackTools) -> dict[str, Any]:
    return parsed(await tools.propose_callback_details(OTHER, None))


async def _yes(tools: ct.CallbackTools) -> dict[str, Any]:
    tools.caller_turn_started()
    return parsed(await tools.confirm_callback_details())


# --- B5: after a send with no clear answer, never "not saved" -------------------------------------


@pytest.mark.parametrize(
    "plan",
    [
        ["commit_then_timeout", "expired"],
        ["commit_then_timeout", "refuse"],
        ["commit_then_timeout", "in_progress", "refuse"],
        ["timeout_before", "invalid"],
        ["timeout_before", "conflict"],
    ],
)
async def test_b5_a_refusal_after_a_lost_answer_is_8b(plan: list[str]) -> None:
    site = CallbackSite(plan=list(plan))
    tools = tools_for(site)
    await _read_back(tools)
    text = parsed(await tools.confirm_callback_details())
    assert text == {"status": "not_saved", "instruction": _said(cd.LINE_8B)}
    assert bool(site.saved) is (plan[0] == "commit_then_timeout")


async def test_b5_a_refusal_of_a_later_send_after_in_progress_is_8b() -> None:
    # only a refusal of the FIRST send gives 8a
    site = CallbackSite(plan=["in_progress", "refuse"])
    tools = tools_for(site)
    await _read_back(tools)
    text = parsed(await tools.confirm_callback_details())
    assert text["instruction"] == _said(cd.LINE_8B)


async def test_b5_a_refusal_of_the_first_send_is_8a() -> None:
    site = CallbackSite(plan=["expired"])
    tools = tools_for(site)
    await _read_back(tools)
    text = parsed(await tools.confirm_callback_details())
    assert text["instruction"] == _said(cd.LINE_8A)
    assert _saves(site) == 1


@pytest.mark.parametrize("second", ["refuse", "expired", "error", "in_progress"])
async def test_the_message_after_a_lost_answer_is_line_10_only_on_committed(second: str) -> None:
    site = CallbackSite(escalate_plan=["timeout_before", second])
    tools = tools_for(site)
    await _read_back(tools)
    await tools.confirm_callback_details()
    await _line_9(tools)
    text = await _yes(tools)
    assert text == {"status": "message_not_left", "instruction": _said(cd.LINE_11)}


# --- B6 and the session rule ------------------------------------------------------------------


@pytest.mark.parametrize("cut", ["recovered", "stop"])
async def test_b6_a_correction_during_the_save_ends_with_the_cut(cut: str) -> None:
    tools, site, task = await _sending(["hold"])
    await tools.propose_callback_details(OTHER, None)
    getattr(tools, cut)()
    site.release.set()
    text = parsed(await task)
    assert "instruction" not in text
    assert (await _yes(tools))["status"] == "refused"
    assert _messages(site) == 0


async def test_after_a_recovery_a_new_correction_and_a_new_yes_send_one_message() -> None:
    tools = tools_for(site := CallbackSite())
    await _read_back(tools)
    await tools.confirm_callback_details()
    await _line_9(tools)
    tools.recovered()
    assert (await _yes(tools))["status"] == "refused"  # the old session's question is gone
    assert (await _line_9(tools))["status"] == "correction_offered"
    assert parsed(await tools.confirm_callback_details())["status"] == "refused"  # same turn
    assert (await _yes(tools))["status"] == "message_left"
    assert _messages(site) == 1


async def test_after_a_stop_there_is_no_line_9_again() -> None:
    tools = tools_for(site := CallbackSite())
    await _read_back(tools)
    await tools.confirm_callback_details()
    tools.stop()
    tools.recovered()  # a later recovery does not bring it back
    assert (await _line_9(tools))["status"] == "refused"
    assert (await _yes(tools))["status"] == "refused"
    assert _messages(site) == 0


def test_a_read_back_of_an_old_session_cannot_be_confirmed() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME, number=NUMBER)
    c.recovered()
    c.offer(unanswered=False)
    c.caller_turn_started()
    assert c.confirm().refused == "no_readback"


# --- ruling: a real correction during the save gives line 9 alone ------------------------------


async def test_a_correction_during_the_save_gives_line_9_alone() -> None:
    tools, site, task = await _sending(["hold"])
    await tools.propose_callback_details(OTHER, None)
    site.release.set()
    text = parsed(await task)
    assert text == {"status": "saved", "instruction": _said(cd.LINE_9)}
    assert cd.LINE_5 not in text["instruction"]


# --- polish 3: only a different value is a correction, compared before the type check -----------


@pytest.mark.parametrize(
    "args",
    [(NAME, NUMBER), (NAME, None), (None, "+447700900777"), (f"  {NAME}  ", None), (None, None)],
)
async def test_p3_the_same_values_during_the_save_are_no_correction(args: tuple[Any, ...]) -> None:
    tools, site, task = await _sending(["hold"])
    await tools.propose_callback_details(*args)
    site.release.set()
    text = parsed(await task)
    assert text == {"status": "saved", "instruction": cd.LINE_5}


@pytest.mark.parametrize(
    "args", [(None, 447700900124), (["x"], None), (None, "+44 7700 900124"), (None, "12")]
)
async def test_p3_a_different_or_wrong_typed_value_is_a_correction(args: tuple[Any, ...]) -> None:
    tools, site, task = await _sending(["hold"])
    await tools.propose_callback_details(*args)
    site.release.set()
    assert parsed(await task)["instruction"] == _said(cd.LINE_9)
    assert _saves(site) == 1


async def test_p3_a_correction_after_the_time_limit_during_the_save_still_counts() -> None:
    clock = FakeClock()
    site = CallbackSite(plan=["hold"])
    tools = tools_for(site, window=CallbackWindow(clock=clock, scheduler=clock))
    await _read_back(tools)
    task = asyncio.create_task(tools.confirm_callback_details())
    await _until(lambda: _saves(site) == 1)
    clock.advance(LIMIT_TOTAL_S + BACKSTOP_S + 1)
    await tools.propose_callback_details(OTHER, None)
    site.release.set()
    assert parsed(await task)["instruction"] == _said(cd.LINE_9)


# --- polish 1 and 2: what the model is told ----------------------------------------------------


@pytest.mark.parametrize(
    ("args", "corrected", "other"),
    [((OTHER, None), "name", "number"), ((None, "+44 7700 900124"), "number", "name")],
)
async def test_p1_a_correction_of_one_value_asks_the_model_not_the_caller(
    args: tuple[Any, ...], corrected: str, other: str
) -> None:
    tools = tools_for(CallbackSite())
    await _read_back(tools)
    text = parsed(await tools.propose_callback_details(*args))
    instruction = text["instruction"]
    assert "both values" in instruction and "Do not ask the caller" in instruction
    assert f"the corrected {corrected} and the {other} unchanged" in instruction


@pytest.mark.parametrize("args", [("1", None), (None, "12345")])
async def test_p1_a_first_bad_value_never_speaks_of_an_unchanged_one(
    args: tuple[Any, ...],
) -> None:
    tools = tools_for(CallbackSite())
    tools.offer(callback_committed=True, unanswered=False)
    text = parsed(await tools.propose_callback_details(*args))
    assert text["status"] == "not_usable"
    assert "unchanged" not in text["instruction"]


async def test_p2_invalid_arguments_says_to_pass_both_values_as_text() -> None:
    tools = tools_for(CallbackSite())
    await _read_back(tools)
    text = parsed(await tools.propose_callback_details(NAME, 447700900777))  # type: ignore[arg-type]
    assert text["status"] == "invalid_arguments"
    assert "both values as text" in text["instruction"]


# --- polish 4: the pause stays inside the bound ------------------------------------------------


@pytest.mark.parametrize("which", ["save", "message"])
async def test_p4_the_retry_pause_is_limited_to_the_time_left(which: str) -> None:
    pauses: list[float] = []

    async def record(seconds: float) -> None:
        pauses.append(seconds)

    site = CallbackSite()
    (site.plan if which == "save" else site.escalate_plan).append("timeout_before")
    tools = tools_for(site, sleep=record)
    tools._backoff_s, tools._budget_s, tools._message_budget_s = 30.0, 1.0, 1.0
    await _read_back(tools)
    await tools.confirm_callback_details()
    if which == "message":
        await _line_9(tools)
        await _yes(tools)
    assert pauses and all(0 <= pause <= 1.0 for pause in pauses)


# --- polish 5: say ------------------------------------------------------------------------------


def _timed_tools(say: Callable[[str], object], clock: FakeClock) -> ct.CallbackTools:
    transport = CallbackSite().transport()

    def client(credential: Any) -> FrappeClient:
        session = SessionContext(Secret("MARKER-session"))
        return FrappeClient(BASE_URL, credential, session=session, transport=transport)

    return ct.CallbackTools(
        trusted=client(trusted_credential()),
        frappe=client(receptionist_credential()),
        ledger=KeyLedger(),
        ticket_id=TICKET,
        window=CallbackWindow(clock=clock, scheduler=clock),
        say=say,
    )


async def test_p5_a_say_that_returns_a_coroutine_is_reported_and_the_line_is_not_lost(
    caplog: pytest.LogCaptureFixture,
) -> None:
    spoken: list[str] = []

    async def speak(text: str) -> None:
        spoken.append(text)

    clock = FakeClock()
    tools = _timed_tools(lambda text: speak(text), clock)
    tools.offer(callback_committed=True, unanswered=False)
    with caplog.at_level(logging.ERROR), warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        clock.advance(LIMIT_TOTAL_S + 1)
        for _ in range(5):
            await asyncio.sleep(0)
        gc.collect()
    assert spoken == [_said(cd.LINE_7)]
    assert any("say returned a coroutine" in r.getMessage() for r in caplog.records)
    assert not [w for w in caught if "never awaited" in str(w.message)]


def test_p5_a_say_that_raises_does_not_break_the_timer(caplog: pytest.LogCaptureFixture) -> None:
    def broken(_text: str) -> None:
        raise RuntimeError("boom")

    clock = FakeClock()
    tools = _timed_tools(broken, clock)
    tools.offer(callback_committed=True, unanswered=False)
    assert tools.window is not None
    heard: list[object] = []
    tools.window.add_close_listener(heard.append)
    with caplog.at_level(logging.ERROR):
        clock.advance(LIMIT_TOTAL_S + 1)  # must not raise
    assert not tools.window.is_open and len(heard) == 1
    assert any("say failed" in r.getMessage() for r in caplog.records)


# --- an offer the collection refuses must not open the window -----------------------------------


def test_a_refused_offer_opens_no_window() -> None:
    tools = tools_for(CallbackSite())
    tools.stop()
    text = parsed(tools.offer(callback_committed=True, unanswered=False))
    assert text["status"] == "refused"
    assert tools.window is not None and not tools.window.is_open
    assert tools.window.intervals == []


async def test_b5_a_bound_that_passes_before_the_first_send_is_8a() -> None:
    site = CallbackSite()
    tools = tools_for(site)
    tools._budget_s = 0.0
    await _read_back(tools)
    text = parsed(await tools.confirm_callback_details())
    assert text == {"status": "not_saved", "instruction": _said(cd.LINE_8A)}
    assert site.attempts == []


# --- stage 2f ------------------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["store_then_500", "error"])
async def test_2f_a_500_on_the_first_send_is_8b(answer: str) -> None:
    site = CallbackSite(plan=[answer])
    tools = tools_for(site)
    await _read_back(tools)
    text = parsed(await tools.confirm_callback_details())
    assert text == {"status": "not_saved", "instruction": _said(cd.LINE_8B)}


@pytest.mark.parametrize("code", ["internal_error", "unavailable"])
def test_2f_a_failure_is_not_a_refusal(code: str) -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME, number=NUMBER)
    c.caller_turn_started()
    c.confirm()
    c.begin_send()
    assert c.sent(code, maybe_landed=False).line == cd.LINE_8B


@pytest.mark.parametrize(
    ("args", "names", "numbers"),
    [
        (("Zedmarker", 7700900123), ["Zedmarker"], ["7700900123", "07700900123"]),
        ((["Zedmarker"], "+44 7700 900123"), ["Zedmarker"], ["+447700900123"]),
        ((4155550123, None), [], ["4155550123", "04155550123"]),
    ],
)
async def test_2f_a_wrong_type_reaches_the_mask_and_no_result_or_log(
    args: tuple[Any, ...],
    names: list[str],
    numbers: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    tools = tools_for(CallbackSite())
    tools.offer(callback_committed=True, unanswered=False)
    with caplog.at_level(logging.DEBUG):
        result = await tools.propose_callback_details(*args)
    assert parsed(result)["status"] == "invalid_arguments"
    held_names, held_numbers = tools.collection.masking_values()
    assert [v.reveal() for v in held_names] == names
    assert [v.reveal() for v in held_numbers] == numbers
    seen = result + "".join(repr(r.__dict__) for r in caplog.records)
    for marker in ("Zedmarker", "900123", "5550123"):
        assert marker not in seen


@pytest.mark.parametrize("args", [(None, None), ("1", None), ("", "")])
async def test_2f_no_usable_value_after_a_save_gives_no_line_9(args: tuple[Any, ...]) -> None:
    tools = tools_for(CallbackSite())
    await _read_back(tools)
    await tools.confirm_callback_details()
    text = parsed(await tools.propose_callback_details(*args))
    assert text == {"status": "refused", "reason": "sent"}


async def test_2f_the_same_values_written_differently_after_a_save_are_the_saved_answer() -> None:
    tools = tools_for(site := CallbackSite())
    await _read_back(tools)
    await tools.confirm_callback_details()
    text = parsed(await tools.propose_callback_details(f"  {NAME} ", "+447700900777"))
    assert text == {"status": "saved", "instruction": cd.LINE_5}
    assert _saves(site) == 1


async def test_2f_a_first_value_of_a_wrong_type_does_not_ask_for_both() -> None:
    tools = tools_for(CallbackSite())
    tools.offer(callback_committed=True, unanswered=False)
    text = parsed(await tools.propose_callback_details(None, 447700900777))  # type: ignore[arg-type]
    assert "as text" in text["instruction"] and "both" not in text["instruction"]
