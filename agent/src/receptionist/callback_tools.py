"""S1-4c G2 stage 2: the two model tools and the keyed save, on the runtime side.

- ``CallbackTools.offer`` is called by the runtime when line 1 or 1b is handed over. It opens the
  window.
- ``CallbackTools.propose_callback_details`` and ``CallbackTools.confirm_callback_details`` are the
  two model tools. Both return fixed JSON text: a status, a fixed reason or an instruction. No value
  of the caller is ever in a result (condition e).
- The save goes through the TRUSTED RUNTIME client only (``ticket.set_callback_details``). One key
  is made once per ticket, and every attempt sends that key with the same body. The save is bounded
  in time (``SAVE_BUDGET_S``): when the answer does not come in time, the outcome is unknown and
  the caller gets line 8. The client's own same-key retry (``MAX_ATTEMPTS_KEYED``) and the
  collection's bounded retry for ``operation_in_progress`` are the only resends.
- After a committed save: a correction gets line 9 (once). After a yes, one message is left through
  the existing ``ticket.escalate`` (request type ``message``) with the fixed text, and line 10 or 11
  is given.

The runtime wiring (which hooks call these, the transcript, the recovery and the prompts) is stage
3.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Final

from receptionist import callback_details as cd
from receptionist.callback_window import CallbackWindow, End
from receptionist.contract import ERROR_STATUSES, CallOutcome, dump_tool_result
from receptionist.frappe_client import FrappeClient, new_idempotency_key
from receptionist.tools import KeyLedger, escalate

logger = logging.getLogger("receptionist.callback_tools")

SET_METHOD: Final = "ticket.set_callback_details"
# The whole save, every attempt included. Past it, the outcome is unknown: the caller hears line 8.
# Eight seconds is the longest silence we accept: the client's own timeout is 5 s per attempt, so
# the bound cuts the one same-key retry short instead of letting the caller wait for both.
SAVE_BUDGET_S: Final = 8.0
MESSAGE_BUDGET_S: Final = 8.0  # the one message, the same bound
RETRY_BACKOFF_S: Final = 0.5  # the pause before an operation_in_progress retry
TICKET_ID_MAX: Final = 140
SUMMARY_MAX: Final = 140
MESSAGE_CATEGORY: Final = "ambiguous"
MESSAGE_TEXT: Final = (
    "The caller says the name or number noted for the callback needs correcting. Do not rely on it."
)
READ_BACK_INSTRUCTION: Final = (
    "Both are held. Read back the name and the number you have just passed to this tool, the "
    "number in small groups of digits, then ask: Is that right? I can't change it once it's noted. "
    "Do not repeat the values anywhere else."
)
NUMBER_HELD_INSTRUCTION: Final = (
    "The number is held. Ask the caller for the name, in your own words."
)
NOT_USABLE_INSTRUCTION: Final = (
    "The {which} is not usable. Ask the caller for it again, in your own words."
)

PROPOSE_DESCRIPTION: Final = (
    "Hold the name and the callback number the caller gives, for a requested callback only. Use it "
    "only after line 1 or line 1b was said to the caller. Never at the start of the call, never "
    "for a message, and never for a verified caller. Pass only what the caller said: name is the "
    "name, number is the phone number. The tool holds the values and checks their shape; it never "
    "says "
    "them back. Never repeat a value in another tool, in a summary or in a ticket."
)
CONFIRM_DESCRIPTION: Final = (
    "Save the name and number that were read back, after the caller said yes in a later turn. It "
    "takes no values. Use it only after propose_callback_details said both are held and the caller "
    "then agreed. After a saved result, use it only after the caller said yes to a team message. "
    "Never repeat a value in another tool, in a summary or in a ticket."
)

_NO_CODE: Final = "unknown"


def _out(status: str, **fields: Any) -> str:
    return dump_tool_result({"status": status, **fields})


def _refused(reason: str) -> str:
    return _out("refused", reason=reason)


def _as_name(value: object) -> tuple[bool, str | None]:
    """(ok, name): text or nothing. A wrong type is not ok, and it is never echoed."""
    if value is None or isinstance(value, str):
        return True, value
    return False, None


def _as_number(value: object) -> tuple[bool, str | None]:
    """(ok, number): text or nothing. A whole number is refused: it has lost a leading zero (polish
    9), and a wrong type is never echoed."""
    if value is None or isinstance(value, str):
        return True, value
    return False, None


def _verdict(outcome: CallOutcome, ticket_id: str) -> str:
    """The collection's word for one server answer. Anything not understood is unknown."""
    if outcome.status == "committed":
        data = outcome.data
        if data.get("saved") is True and data.get("ticket_id") == ticket_id:
            return cd.COMMITTED
        return _NO_CODE  # a committed envelope that does not say what was saved: not confirmed
    if outcome.status in ERROR_STATUSES:
        if outcome.code == cd.RETRYABLE and outcome.retryable:
            return cd.RETRYABLE
        return outcome.code or _NO_CODE
    return _NO_CODE


def _status_of(text: str) -> str | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    status = data.get("status") if isinstance(data, dict) else None
    return status if isinstance(status, str) else None


class CallbackTools:
    """One per call and per ticket. ``trusted`` is the trusted-runtime client, the only save path.
    ``frappe`` is the receptionist client, used only for the one message, through ``escalate``."""

    def __init__(
        self,
        *,
        trusted: FrappeClient,
        frappe: FrappeClient,
        ledger: KeyLedger,
        ticket_id: str,
        window: CallbackWindow | None = None,
        may_collect: Callable[[], bool] = lambda: True,
        budget_s: float = SAVE_BUDGET_S,
        message_budget_s: float = MESSAGE_BUDGET_S,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        backoff_s: float = RETRY_BACKOFF_S,
        say: Callable[[str], object] | None = None,
    ) -> None:
        self.trusted = trusted
        self.frappe = frappe
        self.ledger = ledger
        self.ticket_id = ticket_id
        self.window = window
        self._say = say  # speaks a line the model must say at once (line 7 at a time limit)
        if window is not None:
            window.add_close_listener(self._window_closed)
        self.collection = cd.CallbackCollection()
        # The last save answer, for the runtime's evidence only. It holds no caller value.
        self.outcome: CallOutcome | None = None
        self._may_collect = may_collect
        self._budget_s = budget_s
        self._message_budget_s = message_budget_s
        self._sleep = sleep
        self._backoff_s = backoff_s
        self._save_key: str | None = None  # made once, on the first send

    def __repr__(self) -> str:
        return f"CallbackTools(state={self.collection.state.name})"

    def _window_closed_before_result(self) -> bool:
        """The window ended before any answer: no value may be taken any more."""
        window = self.window
        return (
            window is not None and self.collection.result is cd.Result.NONE and not window.is_open
        )

    def decline_callback_details(self) -> str:
        """The caller does not want the name and number noted (no arguments, no server call).

        After a committed save, it declines the message offered by line 9 (line 6, no message).
        Before
        the save, it acts only while the window is open and nothing has been sent. Otherwise it does
        nothing and says so."""
        if self.collection.result is cd.Result.SAVED:
            reply = self.collection.decline_message()
            if reply.refused is not None:
                return _out("nothing_to_do")
            return _out("declined", instruction=cd.instruction_for(reply))
        window = self.window
        if window is not None and not window.is_open:
            return _out("nothing_to_do")
        reply = self.collection.decline()
        if reply.refused is not None:
            return _out("nothing_to_do")
        if window is not None:
            window.close(End.DECLINED)
        return _out("declined", instruction=cd.instruction_for(reply))

    def caller_turn_started(self) -> None:
        """The runtime: a caller turn started. Only a turn that starts after a read-back can confirm
        it; the window's limits wait for a turn in progress."""
        self.collection.caller_turn_started()
        if self.window is not None:
            self.window.caller_turn_started()

    def caller_turn_ended(self) -> None:
        if self.window is not None:
            self.window.caller_turn_ended()

    def stop(self, end: End = End.ESCALATION) -> None:
        """An emergency, a transfer, a hold or the end of the call: nothing is spoken and no new
        step starts, and the window closes with ``end``. A save already on its way is not recalled;
        its answer is recorded, not spoken."""
        self.collection.stop()
        if self.window is not None:
            self.window.close(end)

    def recovered(self) -> None:
        """The AI session was replaced (end 7): the window closes, the held values are dropped. One
        new offer is allowed if nothing was sent (the window and the collection both allow it)."""
        if self.window is not None:
            self.window.close(End.REPLACED)
        self.collection.recovered()

    def _window_closed(self, end: End) -> None:
        """A time limit (end 9) closes the window: line 7 is said once, through ``say``. Any other
        end says nothing here; a save in progress decides its own line."""
        if end is not End.TIME_LIMIT:
            return
        reply = self.collection.give_up_by_time()
        if reply.line is not None and self._say is not None:
            self._say(cd.instruction_for(reply))

    # --- line 1 or 1b -----------------------------------------------------------------------------

    def offer(self, *, callback_committed: bool, unanswered: bool) -> str:
        """Called when line 1 or 1b is handed over. Opens the window, for a committed callback of an
        unverified caller only."""
        if not callback_committed or not self._may_collect():
            return _refused("not_offered")
        if (
            self.window is not None
            and not self.window.is_open
            and not self.window.open(self.ticket_id, callback_committed=True, verified=False)
        ):
            return _refused("window_closed")
        reply = self.collection.offer(unanswered=unanswered)
        if reply.line is None:
            return _refused(reply.refused or "not_offered")
        return _out("offered", instruction=cd.instruction_for(reply))

    # --- the model tools --------------------------------------------------------------------------

    async def propose_callback_details(
        self, name: str | None = None, number: str | None = None
    ) -> str:
        name_ok, checked_name = _as_name(name)
        number_ok, checked_number = _as_number(number)
        if not (name_ok and number_ok):
            return _out("invalid_arguments")
        # polish 7: a value said is kept for the mask before any gate can refuse it
        self.collection.remember(name=checked_name, number=checked_number)
        if self._window_closed_before_result():
            return _refused("window_closed")
        if not self._may_collect():
            return _refused("not_offered")
        reply = self.collection.propose(name=checked_name, number=checked_number)
        if reply.which is not None:
            return _out(
                "not_usable",
                which=reply.which,
                instruction=NOT_USABLE_INSTRUCTION.format(which=reply.which),
            )
        if reply.refused is not None:
            return _refused(reply.refused)
        if reply.line == cd.LINE_9:
            return _out("correction_offered", instruction=cd.instruction_for(reply))
        if reply.line is not None:  # line 2 (a name), or line 7 (given up)
            if reply.line == cd.LINE_7 and self.window is not None:
                self.window.close(End.GIVEN_UP)
            status = "given_up" if reply.line == cd.LINE_7 else "name_held"
            return _out(status, instruction=cd.instruction_for(reply))
        if self.collection.state is cd.State.READ_BACK:
            if self.window is not None:
                self.window.details_complete()
            return _out("held_both", instruction=READ_BACK_INSTRUCTION)
        return _out("number_held", instruction=NUMBER_HELD_INSTRUCTION)

    async def confirm_callback_details(self) -> str:
        if self.collection.result is cd.Result.SAVED:
            return await self._message()
        if self._window_closed_before_result():
            return _refused("window_closed")
        reply = self.collection.confirm()
        if reply.refused is not None:
            return _refused(reply.refused)
        return await self._save()

    # --- the save ---------------------------------------------------------------------------------

    def _make_body(self) -> dict[str, Any]:
        """The body from the held values (polish 8: rebuilt on every send; the held values cannot
        change once the send has begun). The key is made once, on the first send, and sent with
        every attempt of this save."""
        name, number = self.collection.held()
        if name is None or number is None:
            raise cd.CollectionError()
        if self._save_key is None:
            self._save_key = new_idempotency_key()
        return {"ticket_id": self.ticket_id, "name": name.reveal(), "number": number.reveal()}

    async def _save(self) -> str:
        self.collection.begin_send()
        body = self._make_body()
        key = self._save_key
        if key is None:
            raise cd.CollectionError()
        if self.window is not None:
            self.window.mark_sent()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._budget_s
        reply = cd.Reply()
        sends = 0  # the sends of this save so far: an earlier one may have landed
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    reply = self.collection.sent(_NO_CODE)  # the time bound: unknown
                    break
                sends += 1
                try:
                    outcome = await asyncio.wait_for(
                        self.trusted.call(SET_METHOD, body, idempotency_key=key), remaining
                    )
                except TimeoutError:
                    outcome = CallOutcome(method=SET_METHOD, status="unknown")
                except Exception:  # polish 5: a failure nobody reported is unknown, never a refusal
                    logger.warning("callback save: unexpected failure, outcome unknown")
                    outcome = CallOutcome(method=SET_METHOD, status="unknown")
                self.outcome = outcome
                maybe_landed = sends > 1 or outcome.attempts > 1
                reply = self.collection.sent(
                    _verdict(outcome, self.ticket_id), maybe_landed=maybe_landed
                )
                if not reply.retry:
                    break
                await self._sleep(self._backoff_s)
                if self.collection.state is not cd.State.SENDING:
                    break  # B2: a stop during the pause: nothing is sent after it
        except asyncio.CancelledError:
            if self.collection.state is cd.State.SENDING:
                self.collection.sent(_NO_CODE)  # cancelled mid-send: the outcome is unknown
            if self.window is not None:
                self.window.close(End.SAVE_ANSWERED)
            raise
        result = self.collection.result
        if result is cd.Result.STOPPED:
            return _out("stopped")
        if self.window is not None:
            self.window.close(End.SAVE_ANSWERED)
        logger.info("callback save ended: %s", result.name)
        if result is cd.Result.SAVED:
            return _out("saved", instruction=cd.instruction_for(reply))
        return _out("not_saved", instruction=cd.instruction_for(reply))

    # --- the one message --------------------------------------------------------------------------

    def _summary(self) -> str:
        with_ticket = f"{MESSAGE_TEXT} Callback ticket: {self.ticket_id}"
        if 1 <= len(self.ticket_id) <= TICKET_ID_MAX and len(with_ticket) <= SUMMARY_MAX:
            return with_ticket
        return MESSAGE_TEXT

    async def _message(self) -> str:
        reply = self.collection.confirm_message()
        if reply.refused is not None:
            return _refused(reply.refused)
        try:
            text = await asyncio.wait_for(
                escalate(
                    self.frappe, self.ledger, "message", self._summary(), category=MESSAGE_CATEGORY
                ),
                self._message_budget_s,
            )
            left = _status_of(text) == "committed"
        except TimeoutError:
            left = False
        except asyncio.CancelledError:
            self.collection.message_done(left=False)
            raise
        done = self.collection.message_done(left=left)
        logger.info("callback message ended: %s", "left" if left else "not_left")
        return _out(
            "message_left" if left else "message_not_left",
            instruction=cd.instruction_for(done),
        )
