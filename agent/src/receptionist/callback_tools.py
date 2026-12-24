"""S1-4c G2 stage 2: the two model tools and the keyed save, on the runtime side.

- ``CallbackTools.offer`` is called by the runtime when line 1 or 1b is handed over. It opens the
  window.
- ``CallbackTools.propose_callback_details`` and ``CallbackTools.confirm_callback_details`` are the
  two model tools. Both return fixed JSON text: a status, a fixed reason or an instruction. No value
  of the caller is ever in a result (condition e).
- The save goes through the TRUSTED RUNTIME client only (``ticket.set_callback_details``). One key
  is made once per ticket, and every attempt sends that key with the same body. The save is bounded
  in time (``SAVE_BUDGET_S``): when the answer does not come in time, the outcome is unknown and
  the caller gets line 8. Each send is one attempt of the client (``max_attempts=1``): the one
  same-key retry here and the collection's bounded retry for ``operation_in_progress`` are the only
  resends, and each is checked for a stop.
- After a committed save: a correction gets line 9 (once). After a yes, one message is left through
  the existing ``ticket.escalate`` (request type ``message``) with the fixed text, and line 10 or 11
  is given.

The runtime wiring (which hooks call these, the transcript, the recovery and the prompts) is stage
3.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, Final

from receptionist import callback_details as cd
from receptionist.callback_mask import COMMON_PART_WORDS
from receptionist.callback_message import MESSAGE_BUDGET_S as MESSAGE_BUDGET_S
from receptionist.callback_message import MESSAGE_TEXT as MESSAGE_TEXT
from receptionist.callback_message import send_message
from receptionist.callback_window import CallbackWindow, End
from receptionist.contract import ERROR_STATUSES, CallOutcome, dump_tool_result
from receptionist.frappe_client import FrappeClient, new_idempotency_key
from receptionist.tools import KeyLedger

logger = logging.getLogger("receptionist.callback_tools")

SET_METHOD: Final = "ticket.set_callback_details"
# The whole save, every attempt included. Past it, the outcome is unknown: the caller hears line 8.
# Eight seconds is the longest silence we accept: the client's own timeout is 5 s per attempt, so
# the bound cuts the one same-key retry short instead of letting the caller wait for both.
SAVE_BUDGET_S: Final = 8.0
RETRY_BACKOFF_S: Final = 0.5  # the pause before a retry (a transport failure or in_progress)
MAX_SENDS: Final = 2  # the first send and one same-key retry, each one checked for a stop
READ_BACK_INSTRUCTION: Final = (
    "Both are held. Read back the name and the number you have just passed to this tool, the "
    "number in small groups of digits, then ask: Is that right? I can't change it once it's noted. "
    "Do not repeat the values anywhere else."
)
NUMBER_HELD_INSTRUCTION: Final = (
    "The number is held. Ask the caller for the name, in your own words."
)
NOT_USABLE_INSTRUCTION: Final = (
    "The {which} is not usable. Ask the caller for it again, in your own words. Then call this "
    "tool again with both values: the corrected {which} and the {other} unchanged. Then read both "
    "back."
)
NOT_USABLE_FIRST_INSTRUCTION: Final = (
    "The {which} is not usable. Ask the caller for it again, in your own words."
)
CALL_AGAIN_INSTRUCTION: Final = (
    "The corrected {which} is held. Do not ask the caller for anything. Call this tool again now "
    "with both values: the corrected {which} and the {other} unchanged. Then read both back."
)
INVALID_ARGUMENTS_INSTRUCTION: Final = (
    "Nothing was held. Pass both values as text: the name and the number."
)
INVALID_FIRST_INSTRUCTION: Final = "Nothing was held. Pass what the caller said as text."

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
    "A no, a doubt or a changed value is not a yes: then call propose_callback_details again, "
    "or decline_callback_details. "
    "Never repeat a value in another tool, in a summary or in a ticket."
)

NOT_OFFERED_INSTRUCTION: Final = "Nothing was saved: claim nothing about it."
_NO_CODE: Final = "unknown"


def _out(status: str, **fields: Any) -> str:
    return dump_tool_result({"status": status, **fields})


def _refused(reason: str) -> str:
    if reason == "not_offered":
        return _out("refused", reason=reason, instruction=NOT_OFFERED_INSTRUCTION)
    return _out("refused", reason=reason)


# Words that describe the shape of a wrongly typed argument ({"kind": "guest"}), not a name.
_STRUCTURE_WORDS: Final = frozenset(
    {"caller", "first", "guest", "kind", "last", "name", "none", "null", "number", "phone", "text"}
    | {"false", "title", "true", "type", "unknown", "value", "same", "before", "again"}
    | {"zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"}
    | {"double", "triple", "treble"}
)


def _pieces(value: object) -> list[tuple[str, bool]]:
    """The texts inside an argument of the wrong type, in order; True marks a whole number."""
    if isinstance(value, str):
        return [(value, False)]
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return [(str(abs(value)), True)]
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list | tuple):
        return [piece for item in value for piece in _pieces(item)]
    return []


def numbers_in(value: object) -> list[str]:
    """What an argument of the wrong type carries as a number, for the mask only: each piece, and
    all pieces joined (a number can be split into a list). A whole number of seven or more digits
    is kept as it is and with a leading 0 (an integer has lost its zero)."""
    pieces = _pieces(value)
    found = [text for text, whole in pieces if not whole]
    wholes = [text for text, whole in pieces if whole and len(text) >= cd.MIN_REFUSED_DIGITS]
    joined = cd.digits_of(" ".join(text for text, _ in pieces))
    if len(pieces) > 1 and len(joined) >= cd.MIN_REFUSED_DIGITS:
        found.append(joined)
        if any(whole for _, whole in pieces):
            wholes.append(joined)
    return found + [form for digits in wholes for form in (digits, "0" + digits)]


def _is_name_like(text: str) -> bool:
    """A word of three letters or more that is not a common or structure word."""
    words = re.findall(r"[^\W\d_]+", text.lower())
    skipped = COMMON_PART_WORDS | _STRUCTURE_WORDS
    return any(len(word) >= 3 and word not in skipped for word in words)


def names_in(value: object) -> list[str]:
    """What an argument of the wrong type carries as a name, for the mask only. Single letters in a
    row are one spelled name; a single letter or a common word on its own is never masked."""
    found: list[str] = []
    letters = ""
    for text, _ in [*_pieces(value), ("", False)]:
        if len(text.strip()) == 1 and text.strip().isalpha():
            letters += text.strip()
            continue
        rest = " ".join(re.sub(r"[0-9+()]+", " ", text).split()).strip(" ,.;:-")
        found.extend(name for name in (letters, rest) if _is_name_like(name))
        letters = ""
    return found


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


class CallbackTools:
    """One per call: one window and one save key for the whole call. Stage 3 must not make a second
    instance (each one adds its own close listener to the window). ``trusted`` is the
    trusted-runtime client, the only save path. ``frappe`` is the receptionist client, used only
    for the one message, through ``escalate``.

    Stage 3 creates this object only when the first callback ticket is committed: :meth:`stop` ends
    the collection for the whole call, before any offer too."""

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
        if window is not None:
            # a time limit (end 9) is spoken through `say` at once: it must exist and be synchronous
            if say is None or inspect.iscoroutinefunction(say):
                raise ValueError("callback tools: say must be a synchronous function with a window")
            window.add_close_listener(self._window_closed)
        self._say = say
        self._say_tasks: set[asyncio.Future[object]] = set()  # a wrongly async say, still spoken
        self.collection = cd.CallbackCollection()
        # The last save answer, for the runtime's evidence only. It holds no caller value.
        self.outcome: CallOutcome | None = None
        self._may_collect = may_collect
        self._budget_s = budget_s
        self._message_budget_s = message_budget_s
        self._sleep = sleep
        self._backoff_s = backoff_s
        self._save_key: str | None = None  # made once, on the first send
        self._halted = False  # a stop or a replaced session: no more sends in this save or message
        self._cut = False  # a replaced session cut the save or the message: no line for it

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
        step starts, and the window closes with ``end``. No send after this point leaves (B2): a
        request already on its way is not recalled, and its answer is recorded, not spoken. It is
        final for the call, also before any offer."""
        self._halted = True
        self.collection.stop()
        if self.window is not None:
            self.window.close(end)

    def recovered(self) -> None:
        """The AI session was replaced (end 7): the window closes with REPLACED, the held values are
        dropped, an open line 9 offer ends, and no further send leaves. One new offer is allowed if
        nothing was sent. The runtime calls only this, not the window or the collection."""
        self._halted = True
        self._cut = True
        if self.window is not None:
            self.window.close(End.REPLACED)
        self.collection.recovered()

    def _window_closed(self, end: End) -> None:
        """A time limit (end 9) closes the window: line 7 is said once, through ``say``. Any other
        end says nothing here; a save in progress decides its own line."""
        if end is not End.TIME_LIMIT:
            return
        reply = self.collection.give_up_by_time()
        if reply.line is not None:
            self._speak(cd.instruction_for(reply))

    def _speak(self, text: str) -> None:
        """Hand a line to ``say``. It runs inside a timer, so nothing may be raised from here."""
        if self._say is None:
            return
        try:
            result = self._say(text)
        except Exception as exc:
            logger.error("callback tools: say failed (%s)", type(exc).__name__)
            return
        if not inspect.isawaitable(result):
            return
        # refused loudly; it is still run, so the caller does not lose the line
        logger.error("callback tools: say returned a coroutine; it must be synchronous")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if inspect.iscoroutine(result):
                result.close()
            return
        task = asyncio.ensure_future(result)
        self._say_tasks.add(task)
        task.add_done_callback(self._say_done)

    def _say_done(self, task: asyncio.Future[object]) -> None:
        self._say_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("callback tools: say failed (%s)", type(error).__name__)

    # --- line 1 or 1b -----------------------------------------------------------------------------

    def offer(self, *, callback_committed: bool, unanswered: bool) -> str:
        """Called when line 1 or 1b is handed over. Opens the window, for a committed callback of an
        unverified caller only."""
        if not callback_committed or not self._may_collect():
            return _refused("not_offered")
        window = self.window
        # the collection is asked first: an offer it refuses must not open the window
        if (
            window is not None
            and not window.is_open
            and (
                self.collection.offer_refusal() is not None
                or not window.open(self.ticket_id, callback_committed=True, verified=False)
            )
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
        # B1: any argument, of any type or none, invalidates a read-back before anything is checked
        self.collection.invalidate_readback()
        # during a save, a different value is a correction, a wrong type too: before the type check
        self.collection.note_correction(name, number)
        name_ok, checked_name = _as_name(name)
        number_ok, checked_number = _as_number(number)
        # a value said is kept for the mask before the type check or any gate can refuse it
        self.collection.remember(name=checked_name, number=checked_number)
        # text in the wrong field (a number as the name, a name as the number) is kept too
        if isinstance(name, str):
            for text in numbers_in(name):
                self.collection.remember(number=text)
            if cd.check_name(name) is None:
                for text in names_in(name):
                    self.collection.remember(name=text)
        if isinstance(number, str):
            for text in names_in(number):
                self.collection.remember(name=text)
        if not name_ok:
            for text in names_in(name):
                self.collection.remember(name=text)
            for text in numbers_in(name):
                self.collection.remember(number=text)
        if not number_ok:
            for text in numbers_in(number):
                self.collection.remember(number=text)
        if not (name_ok and number_ok):
            wrong = [which for which, ok in (("name", name_ok), ("number", number_ok)) if not ok]
            # "both" only when the other value was given: else the model would invent one
            other = number if wrong[0] == "name" else name
            both = other is not None or self.collection.other_given(wrong[0])
            for which in wrong:
                self.collection.forget(which)
            return _out(
                "invalid_arguments",
                instruction=INVALID_ARGUMENTS_INSTRUCTION if both else INVALID_FIRST_INSTRUCTION,
            )
        if self._window_closed_before_result():
            return _refused("window_closed")
        if not self._may_collect():
            return _refused("not_offered")
        reply = self.collection.propose(name=checked_name, number=checked_number)
        if reply.which is not None:
            other = "number" if reply.which == "name" else "name"
            if reply.refused == cd.RESEND:
                status, template = "call_again", CALL_AGAIN_INSTRUCTION
            elif self.collection.other_given(reply.which):
                status, template = "not_usable", NOT_USABLE_INSTRUCTION
            else:
                status, template = "not_usable", NOT_USABLE_FIRST_INSTRUCTION
            instruction = template.format(which=reply.which, other=other)
            return _out(status, which=reply.which, instruction=instruction)
        if reply.refused == cd.SAVED_AGAIN:
            return _out("saved", instruction=cd.instruction_for(reply))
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

    async def _send(
        self, method: str, params: dict[str, Any], key: str, timeout: float
    ) -> CallOutcome:
        """One send, with no transport retry of its own: the caller's loop decides about a resend,
        and checks for a stop before it (B2). A failure nobody reported is unknown (polish 5)."""
        try:
            return await asyncio.wait_for(
                self.trusted.call(method, params, idempotency_key=key, max_attempts=1), timeout
            )
        except TimeoutError:
            return CallOutcome(method=method, status="unknown")
        except Exception:
            logger.warning("callback save: unexpected failure, outcome unknown")
            return CallOutcome(method=method, status="unknown")

    async def _pause(self, deadline: float) -> None:
        """The retry pause, never longer than the time left."""
        remaining = deadline - asyncio.get_running_loop().time()
        await self._sleep(min(self._backoff_s, max(0.0, remaining)))

    async def _save(self) -> str:
        self.collection.begin_send()
        body = self._make_body()
        key = self._save_key
        if key is None:
            raise cd.CollectionError()
        self._halted = False
        self._cut = False
        if self.window is not None:
            self.window.mark_sent()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._budget_s
        reply = cd.Reply()
        sends = 0  # the sends of this save so far: an earlier one may have landed
        try:
            while True:
                # Checked before EACH send: nothing leaves after a stop or a replaced session (B2).
                if self._halted or self.collection.state is not cd.State.SENDING:
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    # the time bound: unknown, unless nothing was sent at all
                    reply = self.collection.sent(
                        _NO_CODE if sends else cd.NOT_SENT, maybe_landed=bool(sends)
                    )
                    break
                sends += 1
                outcome = await self._send(SET_METHOD, body, key, remaining)
                self.outcome = outcome
                if outcome.status == "unknown" and sends < MAX_SENDS:
                    await self._pause(deadline)  # the same key and body, once more
                    continue
                maybe_landed = sends > 1 or outcome.attempts > 1
                reply = self.collection.sent(
                    _verdict(outcome, self.ticket_id), maybe_landed=maybe_landed, later=sends > 1
                )
                if not reply.retry:
                    break
                await self._pause(deadline)
            if self.collection.state is cd.State.SENDING:
                # halted by a replaced session with no answer: sent, maybe saved (no line)
                reply = self.collection.sent(_NO_CODE)
        except asyncio.CancelledError:
            if self.collection.state is cd.State.SENDING:
                self.collection.sent(_NO_CODE)  # cancelled mid-send: the outcome is unknown
            if self.window is not None:
                self.window.close(End.SAVE_ANSWERED)
            raise
        if self._cut:
            return _out("recovered")  # the replaced session speaks nothing about this save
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

    async def _message(self) -> str:
        reply = self.collection.confirm_message()
        if reply.refused is not None:
            return _refused(reply.refused)
        self._halted = False
        self._cut = False
        try:
            left = await send_message(
                self.frappe,
                self.ledger,
                self.ticket_id,
                budget_s=self._message_budget_s,
                backoff_s=self._backoff_s,
                sleep=self._sleep,
                halted=lambda: self._halted,
            )
        except asyncio.CancelledError:
            self.collection.message_done(left=False)
            raise
        done = self.collection.message_done(left=left)
        logger.info("callback message ended: %s", "left" if left else "not_left")
        if self._cut:
            return _out("recovered")
        if self._halted:
            return _out("stopped")
        return _out(
            "message_left" if left else "message_not_left",
            instruction=cd.instruction_for(done),
        )
