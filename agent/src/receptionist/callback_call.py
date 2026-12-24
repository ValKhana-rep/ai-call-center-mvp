"""S1-4c G2 stage 3: the one per-call object that joins the callback collection to the runtime.

``agent.py`` makes one :class:`CallbackCall` for each call and tells it what happens:

- :meth:`CallbackCall.committed` when a requested callback ticket is saved. The first one creates
  the :class:`CallbackTools`; its return value is what the model is to say (line 1 or 1b).
- :meth:`CallbackCall.bind_session` gives each new model session its own three tools. A call that
  still runs in an earlier session is refused.
- :meth:`CallbackCall.attach_session` stamps the caller's turns.
- :meth:`CallbackCall.observe`, :meth:`CallbackCall.escalating` and the verified check end the
  collection. A hold or a transfer that returns to the AI does not resume it.
- :meth:`CallbackCall.filter_history`, :meth:`CallbackCall.codes` and :meth:`CallbackCall.mask`
  keep the window's turns and the held values out of the transcript, the recovery seed and the
  model-written texts.

No value is in any result, log line or repr of this module.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from typing import Any, Final, cast

from livekit.agents import function_tool, llm

from receptionist import call_contract as cc
from receptionist import callback_details as cd
from receptionist import callback_tools as ct
from receptionist.call_state import Transition
from receptionist.call_wiring import CALLBACK_CONFIRM_WAIT_MS, FIRST_SEED_PREAMBLE, EscalationMap
from receptionist.callback_mask import HeldValues, MaskError, mask_text, mask_turns
from receptionist.callback_window import (
    MARKER,
    CallbackWindow,
    End,
    Scheduler,
    turn_intervals,
)
from receptionist.contract import CallOutcome
from receptionist.frappe_client import FrappeClient
from receptionist.guest_context import PLACEHOLDER
from receptionist.recovery import RECOVERY_PREAMBLE
from receptionist.secrets import Secret
from receptionist.tools import KeyLedger
from receptionist.transcript import IssuedCodes, redact_text
from receptionist.verification import COMPLETE_METHOD

logger = logging.getLogger("receptionist.callback_call")

PROPOSE_TOOL: Final = "propose_callback_details"
CONFIRM_TOOL: Final = "confirm_callback_details"
DECLINE_TOOL: Final = "decline_callback_details"
# A yes counts only when the caller's own words (an input transcription) after the spoken question
# are already there at the moment of the confirm call.
ASK_AGAIN_INSTRUCTION: Final = (
    "Nothing was sent. Ask the caller once more whether it is right, and wait for the answer."
)
DECLINE_DESCRIPTION: Final = (
    "The caller does not want to give a name and number, or does not want the team message. It "
    "takes no values."
)
# The rules (PR-G2-LINES.md). They are held by the code; this is the wording. They are given to the
# model WITH line 1 or 1b, not in the system prompt: a call without an offer is unchanged.
CALLBACK_INSTRUCTIONS: Final = (
    "# Name and number for a callback\n"
    "\n"
    "- Ask for a name and phone number only when a tool result or a runtime instruction gives you "
    "that line. Never at the start of a call, never for a message, never for a verified caller, "
    "and never again after the caller said no.\n"
    "- Pass what the caller says to propose_callback_details exactly, without asking first whether "
    "it is right. When it answers call_again, call it again with both values and ask the caller "
    "nothing.\n"
    "- When the caller changes something before it is saved, say: Of course. What should it be?\n"
    "- Call confirm_callback_details only after the caller said yes in a later reply. When it "
    "answers same_turn, ask once more whether it is right and wait for the answer.\n"
    "- When the caller says no, call decline_callback_details.\n"
    "- When the caller asks to hear the details again, call propose_callback_details again with "
    "both values, then read them back.\n"
    "- A refused, stopped, recovered or failed result says nothing about a save: claim nothing.\n"
    "- A status saved is not a promise of a call. Promise a call back only when the result of the "
    "save holds in its instruction the exact sentence that promises it, and say that sentence.\n"
    "- Never repeat the name or the number in another tool, a summary or a ticket, and never say "
    "them again except in the one read-back.\n"
    "- An emergency or a request for a person comes first: act on it at once and drop these "
    "questions."
)
_TAG: Final = re.compile(r"<[^<>]*>")
_MASKED: Final = PLACEHOLDER.format(kind="code")
_EVERYTHING: Final = re.compile(r"(?s).+")
# The states in which the AI is still the one talking; every other one ends the collection.
_AI_STATES: Final = frozenset({cc.STATE_CONNECTING, cc.STATE_AI_ACTIVE}) | cc.RECOVERY_STATES


def _marker(created_at: float) -> llm.ChatMessage:
    return llm.ChatContext.empty().add_message(role="user", content=MARKER, created_at=created_at)


def _reply(status: str, reason: str, instruction: str | None = None) -> str:
    result = {"status": status, "reason": reason}
    if instruction is not None:
        result["instruction"] = instruction
    return json.dumps(result)


class CallbackCodes(IssuedCodes):
    """The issued codes, plus the held name and number as they are AT THE TIME OF USE. The stored
    transcript takes this in place of its ``IssuedCodes``. When the mask cannot be built, every
    turn is masked whole."""

    def __init__(self, values: Callable[[], tuple[list[Secret], list[Secret]]]) -> None:
        super().__init__()
        self._values = values

    def patterns(self) -> list[re.Pattern[str]]:
        names, numbers = self._values()
        try:
            held = HeldValues(names=names, numbers=numbers).patterns()
        except MaskError:
            logger.warning("callback mask not built: every turn is masked")
            return [_EVERYTHING]
        return super().patterns() + held


class CallbackCall:
    """One per call: one window, one save key and at most one :class:`CallbackTools`."""

    def __init__(
        self,
        *,
        trusted: FrappeClient,
        frappe: FrappeClient,
        say: Callable[[str], object],
        current_session: Callable[[], Any],
        scheduler: Scheduler | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._trusted = trusted
        self._frappe = frappe
        self._say = say
        self._current_session = current_session
        self._clock = clock  # epoch seconds, as ChatMessage.created_at
        self.window = CallbackWindow(
            clock=clock,
            scheduler=scheduler if scheduler is not None else asyncio.get_running_loop(),
        )
        self.tools: ct.CallbackTools | None = None
        self._ledger = KeyLedger()
        self._early = cd.CallbackCollection()  # values said before any ticket, for the mask only
        self._generation = 0  # the model session whose tools may act
        self._session_starts: list[float] = [clock()]
        self._armed = False  # the question was spoken: a caller turn from now on can answer it
        self._speaking = False  # the AI began to speak after the last tool result
        self._ids: set[str] = set()  # the caller's turns that had words (the provider's item ids)
        self._ids_at_arm: frozenset[str] = frozenset()
        # test doubles of the client may have no observers
        observe = getattr(trusted, "add_observer", None)
        if observe is not None:
            observe(self._on_outcome)

    def __repr__(self) -> str:
        return f"CallbackCall(tools={self.tools is not None}, open={self.window.is_open})"

    # --- the offer --------------------------------------------------------------------------------

    def _may_collect(self) -> bool:
        return not self._frappe.session.ever_verified

    def _check_verified(self) -> None:
        if not self._may_collect():
            self.stop(End.VERIFIED)

    def _on_outcome(self, outcome: CallOutcome) -> None:
        """A verification the server completed ends the collection at once."""
        if outcome.method == COMPLETE_METHOD and outcome.succeeded:
            self.stop(End.VERIFIED)

    def committed(self, ticket_id: str, *, unanswered: bool) -> str | None:
        """A requested callback ticket is saved. Returns the instruction that carries line 1 (or
        1b when nobody could join), with the window already open; None when nothing is offered."""
        if not self._may_collect():
            self._check_verified()
            return None
        if self.tools is None:
            self.tools = ct.CallbackTools(
                trusted=self._trusted,
                frappe=self._frappe,
                ledger=self._ledger,
                ticket_id=ticket_id,
                window=self.window,
                may_collect=self._may_collect,
                say=self._say,
            )
        elif self.tools.ticket_id != ticket_id:
            return None  # the collection belongs to the first ticket and saves to it only
        result = json.loads(self.tools.offer(callback_committed=True, unanswered=unanswered))
        if result.get("status") != "offered":
            return None
        return f"{result['instruction']}\n\n{CALLBACK_INSTRUCTIONS}"

    # --- the ends ---------------------------------------------------------------------------------

    def stop(self, end: End) -> None:
        # Before the first offer there is nothing to stop: an earlier emergency does not prevent a
        # later offer, when the caller asks for a callback and the ticket is saved (wanted).
        if self.tools is not None:
            self.tools.stop(end)

    def recovered(self) -> None:
        """The model session is being replaced. Call it BEFORE the old session is closed."""
        self._generation += 1
        self._disarm()
        if self.tools is not None:
            self.tools.recovered()

    def escalating(self, request_type: str) -> None:
        """The model asks for ``ticket.escalate``, before it is sent. A transfer or a message
        (the emergency path) ends the collection; a callback does not."""
        if request_type == "message":
            self.stop(End.URGENT)
        elif request_type != "callback":
            self.stop(End.ESCALATION)

    def observe(self, result: Transition, state: str) -> None:
        """One accepted transition, before its effects, with the machine's new state."""
        if state == cc.TERMINAL_STATE:
            self.stop(End.CALL_END)
        elif state not in _AI_STATES or "hold.started" in result.audit:
            self.stop(End.ESCALATION)
        elif any(effect.startswith("ai.session_start") for effect in result.effects):
            self.recovered()

    # --- the caller's turns -----------------------------------------------------------------------

    def _disarm(self) -> None:
        self._armed = False
        self._speaking = False

    def attach_session(self, session: Any) -> None:
        """Stamp the turns of one ``AgentSession``; events of any but the current one are
        ignored."""

        def on_user(event: Any) -> None:
            if self._current_session() is session:
                self.user_state(event.old_state, event.new_state)

        def on_agent(event: Any) -> None:
            if self._current_session() is session:
                self.agent_state(event.old_state, event.new_state)

        def on_words(event: Any) -> None:
            if self._current_session() is session:
                self.transcribed(event.item_id, event.transcript)

        session.on("user_input_transcribed", on_words)
        session.on("user_state_changed", on_user)
        session.on("agent_state_changed", on_agent)

    def agent_state(self, old: str, new: str) -> None:
        """A yes can only answer a question that was heard: the AI has to start AND end a reply
        after the tool result before a caller turn counts."""
        if new == "speaking":
            self._speaking = True
        elif old == "speaking" and self._speaking and not self._armed:
            self._armed = True
            self._ids_at_arm = frozenset(self._ids)

    def transcribed(self, item_id: str | None, text: str) -> None:
        """The caller's words, as the speech provider transcribed them (interim or final). They
        count as an answer only under an item id that had no words when the question ended: the
        Google plugin gives each model turn a new id, so more words under an old id are the rest
        of what was said before or during the question."""
        if not any(char.isalnum() for char in _TAG.sub("", text)):
            return  # "...", "<noise>": no words
        new = item_id is None or item_id not in self._ids_at_arm
        if item_id is not None:
            self._ids.add(item_id)
        if self._armed and new and self.tools is not None:
            self.tools.collection.caller_turn_started()

    def user_state(self, old: str, new: str) -> None:
        """The speech provider reports a "start" for its own turns too, so this says nothing about
        a yes (:meth:`transcribed` does). The window's time limit waits for every turn."""
        if new == "speaking":
            self._check_verified()
            if self.tools is not None:
                self.window.caller_turn_started()
        elif old == "speaking" and self.tools is not None:
            self.tools.caller_turn_ended()

    # --- the model tools --------------------------------------------------------------------------

    def bind_session(self) -> list[llm.RawFunctionTool[Any, Any]]:
        """The three tools of a new model session; none for a verified caller. Raw schemas: the SDK
        does no argument check of its own, so a wrong type reaches the mask and no SDK error text
        carries a value."""
        self._generation += 1
        self._disarm()
        self._session_starts.append(self._clock())
        generation = self._generation
        if not self._may_collect():
            return []
        text = {"type": "string"}
        specs: tuple[tuple[str, str, dict[str, Any]], ...] = (
            (PROPOSE_TOOL, ct.PROPOSE_DESCRIPTION, {"name": text, "number": text}),
            (CONFIRM_TOOL, ct.CONFIRM_DESCRIPTION, {}),
            (DECLINE_TOOL, DECLINE_DESCRIPTION, {}),
        )
        built: list[llm.RawFunctionTool[Any, Any]] = []
        for name, description, properties in specs:
            schema = {
                "name": name,
                "description": description,
                "parameters": {"type": "object", "properties": properties},
            }
            tool = function_tool(self._handler(generation, name), raw_schema=schema)
            built.append(cast("llm.RawFunctionTool[Any, Any]", tool))
        return built

    def _handler(self, generation: int, tool: str) -> Callable[..., Any]:
        async def handler(raw_arguments: dict[str, object]) -> str:
            try:
                return await self._call(generation, tool, raw_arguments)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the class only: the text can carry an argument
                logger.warning("callback tool failed (%s)", type(exc).__name__)
                return _reply("failed", "internal")

        return handler

    def _remember(self, name: object, number: object) -> None:
        """Keep what a refused call carried, for the mask only."""
        collection = self.tools.collection if self.tools is not None else self._early
        for value in (name, number):
            for text in ct.names_in(value):
                collection.remember(name=text)
        for value in (name, number):
            for text in ct.numbers_in(value):
                collection.remember(number=text)

    async def _call(self, generation: int, tool: str, arguments: Mapping[str, object]) -> str:
        taken = ("name", "number") if tool == PROPOSE_TOOL else ()
        for key, value in arguments.items():
            if key not in taken:  # a value put into the wrong field
                self._remember(value, None)
        name, number = (arguments.get(key) for key in ("name", "number"))
        tools = self.tools
        if generation != self._generation or tools is None:
            self._remember(name, number)
            if tools is None:
                return _reply("refused", "not_offered", ct.NOT_OFFERED_INSTRUCTION)
            return _reply("refused", "session_replaced")
        self._check_verified()
        try:
            if tool == PROPOSE_TOOL:
                # any type goes on: the collection invalidates, remembers and refuses it
                return await tools.propose_callback_details(cast(str, name), cast(str, number))
            if tool == CONFIRM_TOOL:
                reply = await tools.confirm_callback_details()
                if json.loads(reply).get("reason") != "same_turn":
                    return reply
                # NO WAIT: the caller's words must be there when the confirm comes. Words that
                # arrive later can answer only a question asked again.
                return _reply("refused", "same_turn", ASK_AGAIN_INSTRUCTION)
            return tools.decline_callback_details()
        finally:
            # whatever was answered now has to be spoken first; a late call of an earlier session
            # leaves the new one alone
            if generation == self._generation:
                self._disarm()

    # --- what is kept -----------------------------------------------------------------------------

    def masking_values(self) -> tuple[list[Secret], list[Secret]]:
        names, numbers = self._early.masking_values()
        if self.tools is not None:
            more_names, more_numbers = self.tools.collection.masking_values()
            names, numbers = names + more_names, numbers + more_numbers
        return names, numbers

    def codes(self) -> CallbackCodes:
        return CallbackCodes(self.masking_values)

    def mask(self, text: str) -> str:
        """A model-written text (a summary, a ticket text) without the held values; the whole
        text is dropped when the mask cannot be built."""
        names, numbers = self.masking_values()
        try:
            return mask_text(text, HeldValues(names=names, numbers=numbers))
        except MaskError:
            return _MASKED

    def mask_written(self, text: str) -> str:
        """A text the model wrote for the server. While the window is open and nothing has been
        proposed, no value is known: the transcript's general rules apply meanwhile."""
        masked = self.mask(text)
        if self.window.is_open and not any(self.masking_values()):
            masked = redact_text(masked, IssuedCodes())[0]
        return masked

    def filter_history(self, history: llm.ChatContext) -> llm.ChatContext:
        """The caller's and the AI's turns of one session, for the transcript and the recovery:
        each run of turns that overlaps the window is one marker, the held values are masked in
        the rest. Seeds pass unchanged. Function calls and results are left out (their arguments
        hold the values). A failure drops everything."""
        if not self.window.intervals and not any(self.masking_values()):
            return history  # no offer and no value: the call is as it was
        try:
            return self._filtered(history)
        except Exception as exc:
            logger.warning("callback history filter failed (%s)", type(exc).__name__)
            dropped = llm.ChatContext.empty()
            dropped.add_message(role="user", content=MARKER)
            return dropped

    def _filtered(self, history: llm.ChatContext) -> llm.ChatContext:
        seeds: list[llm.ChatItem] = []
        turns: list[llm.ChatMessage] = []
        for item in history.items:
            if not isinstance(item, llm.ChatMessage) or item.role not in ("user", "assistant"):
                continue
            text = (item.text_content or "").strip()
            if not text:
                continue
            if item.role == "user" and text.startswith((RECOVERY_PREAMBLE, FIRST_SEED_PREAMBLE)):
                seeds.append(item)
            else:
                turns.append(item)
        if not turns:
            return llm.ChatContext(seeds)
        stamps = [turn.created_at for turn in turns]
        first = max(
            (at for at in self._session_starts if at <= stamps[0]), default=self._session_starts[0]
        )
        intervals = turn_intervals(stamps, first, self._clock())
        hidden = [self.window.overlaps_any(start, end) for start, end in intervals]
        kept = [turn for turn, drop in zip(turns, hidden, strict=True) if not drop]
        masked = iter(self._masked(kept))
        items: list[llm.ChatItem] = list(seeds)
        in_run = False
        for turn, drop in zip(turns, hidden, strict=True):
            text = MARKER if drop else next(masked)
            if text == MARKER:
                if not in_run:
                    items.append(_marker(turn.created_at))
                in_run = True
                continue
            in_run = False
            items.append(turn.model_copy(update={"content": [text]}))
        return llm.ChatContext(items)

    def _masked(self, turns: list[llm.ChatMessage]) -> list[str]:
        """The turns' texts with the held values masked, also split over neighbouring turns; the
        marker for every turn when that fails."""
        texts = [(turn.text_content or "").strip() for turn in turns]
        if not texts:
            return []
        names, numbers = self.masking_values()
        views = [list(range(len(texts)))]
        views += [
            [index for index, turn in enumerate(turns) if turn.role == role]
            for role in ("user", "assistant")
        ]
        try:
            held = HeldValues(names=names, numbers=numbers)
            return mask_turns(texts, [view for view in views if view], held)
        except MaskError:
            return [MARKER] * len(texts)


class UnansweredOffer:
    """Line 1b, for the say lines: after nobody could join, the escalation's ticket was saved as a
    requested callback. ``wait`` for the record, then ``take`` when the line is about to be said."""

    def __init__(
        self,
        call: CallbackCall,
        escalations: EscalationMap,
        *,
        wait_ms: int = CALLBACK_CONFIRM_WAIT_MS,
    ) -> None:
        self._call = call
        self._escalations = escalations
        self._wait_s = wait_ms / 1000

    async def wait(self) -> None:
        entry = self._escalations.current()
        if entry is not None and entry.reset_task is not None and not entry.reset_task.done():
            await asyncio.wait([entry.reset_task], timeout=self._wait_s)

    def take(self) -> str | None:
        entry = self._escalations.current()
        if entry is None or entry.joined or not entry.callback_saved:
            return None
        return self._call.committed(entry.ticket_id, unanswered=True)

    def failed(self) -> None:
        """The line could not be asked for: nothing was asked, so the window closes."""
        self._call.window.close(End.GIVEN_UP)
