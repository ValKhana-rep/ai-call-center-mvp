"""S1-4c G2 stage 1: the caller's name and callback number, unverified caller (the worker's rules).

Three parts, all pure (no LiveKit, no Frappe, no clock):

- :func:`check_name` and :func:`check_number`: the server's shape rules (desk-methods.md section 4a,
  apps/ai_call_center ``callback_details.clean_name`` / ``clean_number``). Both implementations are
  tested against one table (docs/receptionist/contracts/callback-details.vectors.json).
- the lines 1 to 8 of PR-G2-LINES.md, word for word, and :func:`read_back_line` for line 3.
- :class:`CallbackCollection`: the state machine that decides which line comes next. It holds the
  values only as :class:`Secret`, so no ``repr``, ``str``, format, pickle or exception shows them.

The collection does not speak and does not call the server: the runtime (stage 2 and 3) hands the
results to the model and sends the save. Rule a: line 5 is given only with ``committed``
(``promise``
is True only then).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import Enum, auto
from typing import Final

from receptionist.secrets import Secret

# -------------------------------------------------------------------------------------------------

NAME_MAX: Final = 80
NUMBER_DIGITS: Final = (7, 15)
_NAME_PUNCTUATION: Final = frozenset({"'", ".", "-", " "})
# Curly and modifier apostrophes are folded to the straight one, as the server does.
_APOSTROPHES: Final = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'"})
# A dot followed by a common domain ending reads as an address.
_DOMAIN_ENDING: Final = re.compile(r"\.(com|net|org|io|co|uk|info|biz)\b", re.IGNORECASE)
_NUMBER_SEPARATORS: Final = re.compile(r"[ \-()]")
_NUMBER: Final = re.compile(rf"\+?[0-9]{{{NUMBER_DIGITS[0]},{NUMBER_DIGITS[1]}}}")


def check_name(value: object) -> str | None:
    """The normalised name, or ``None`` when it is not a name (the server's ``clean_name``)."""
    if not isinstance(value, str):
        return None
    name = re.sub(r" +", " ", value.strip()).translate(_APOSTROPHES)
    if not 1 <= len(name) <= NAME_MAX:
        return None
    if not any(unicodedata.category(char).startswith("L") for char in name):
        return None
    for char in name:
        if char in _NAME_PUNCTUATION:
            continue
        if not unicodedata.category(char).startswith(("L", "M")):
            return None
    lowered = name.lower()
    if "@" in name or "://" in lowered or "www." in lowered or _DOMAIN_ENDING.search(name):
        return None
    return name


def check_number(value: object) -> str | None:
    """The normalised number: an optional ``+`` and 7-15 digits, spaces, hyphens and brackets
    dropped
    (the server's ``clean_number``). ``None`` when it does not have that shape."""
    if not isinstance(value, str):
        return None
    number = _NUMBER_SEPARATORS.sub("", value.strip())
    return number if _NUMBER.fullmatch(number) else None


# -------------------------------------------------------------------------------------------------

LINE_1: Final = (
    "Your callback request is with the front desk team. If you like, I can note a name and a phone "
    "number for them. I can't check these, and they are only used to call you back. What name "
    "should I note?"
)
LINE_1B: Final = (
    "Nobody from the front desk can join right now. If you like, I can note a name and a phone "
    "number so that they can call you. What name should I note?"
)
LINE_2: Final = "Thank you. And the phone number, please?"
# Line 3 is spoken with the values (:func:`read_back_line`); the braces are its two slots.
LINE_3: Final = (
    "I have {name}, and the number {digits}. Is that right? I can't change it once it's noted."
)
LINE_4: Final = "Of course. What should it be?"
LINE_5: Final = "Thank you, that is noted. The front desk team will call you back."
LINE_6: Final = (
    "That's fine. Your request is with the team. Is there anything else I can help with?"
)
LINE_7: Final = (
    "I'm sorry, I couldn't note that clearly. Your request is still with the team. Is there "
    "anything else I can help with?"
)
# Line 8 is split (S1-4c G2, after stage 2). 8a: the server refused, or nothing was sent.
LINE_8A: Final = (
    "I'm sorry, I couldn't save the name and number. Your request is still with the team, but I "
    "can't promise a call back."
)
# 8b: sent, but no clear answer (a timeout, a lost answer, the time bound cut a send that has left).
LINE_8B: Final = (
    "I'm sorry, I can't be sure the name and number were saved. Your request is still with the "
    "team, but I can't promise a call back."
)
# The refusals that say nothing was done. Any other outcome may have been done: 8b.
DEFINITE_REFUSALS: Final = frozenset(
    {
        "policy_refused",
        "invalid_request",
        "idempotency_conflict",
        "forbidden",
        "unauthenticated",
        "session_expired",
        "not_found",
        "method_not_allowed",
        "route_not_supported",
    }
)
# Retryable refusals: 8a only when no earlier attempt of this save may have landed, else 8b.
RETRYABLE_REFUSALS: Final = frozenset({"rate_limited", "internal_error", "unavailable"})
# Line 9: the caller corrects a value after a committed save. Once per call; never line 8.
LINE_9: Final = (
    "I'm sorry, I can't change what I've already noted. I can leave the team a message that it "
    "needs correcting, but then I can't promise a call back. Shall I do that?"
)
# The message lines (agreed in the build; the wording is new and goes to the owner with line 9).
LINE_10: Final = "Thank you. I have left the team a message that the details need correcting."
LINE_11: Final = "I'm sorry, I can't be sure that message reached the team."
# Condition a: every result other than committed carries this instruction, never line 5.
NO_PROMISE: Final = (
    "Do not promise a call back, and do not say when one will happen. "
    "Say only what the result allows."
)

MAX_WRONG: Final = 2  # a 2nd value of the wrong shape gives line 7
MAX_READBACKS: Final = 2  # the 3rd read-back gives line 7 (so two read-backs are spoken at most)
MAX_RETRIES: Final = 3  # operation_in_progress is retried with the same key this many times
COMMITTED: Final = "committed"
RETRYABLE: Final = "operation_in_progress"


def _groups(digits: str) -> str:
    plus = "+" if digits.startswith("+") else ""
    body = digits.lstrip("+")
    return plus + " ".join(body[index : index + 3] for index in range(0, len(body), 3))


def read_back_line(name: Secret, number: Secret) -> str:
    """Line 3 with the values, the number in small groups of three. The only place a value is
    rendered; the caller is the runtime's speech, never a stored or logged text."""
    return LINE_3.format(name=name.reveal(), digits=_groups(number.reveal()))


def instruction_for(reply: Reply) -> str:
    """What the model is given for a reply: line 5 exactly after committed, else the line (if any)
    followed by the no-promise instruction (condition a)."""
    if reply.promise:
        return LINE_5
    if reply.line is None:
        return NO_PROMISE
    return f"{reply.line} {NO_PROMISE}"


# -------------------------------------------------------------------------------------------------


class State(Enum):
    IDLE = auto()  # nothing offered yet in this session
    OFFERED = auto()  # line 1 or 1b was handed over; waiting for the caller
    NAME_HELD = auto()  # a name is held, the number is asked for (line 2)
    READ_BACK = auto()  # both are held; line 3 is spoken; waiting for a NEW caller turn
    CORRECTING = auto()  # line 4 was given; waiting for the new value
    CONFIRMED = auto()  # the caller said yes in a later turn; the save may start
    SENDING = auto()  # the request has left; no correction is possible any more
    CLOSED = auto()  # a result is set; nothing else is accepted


class Result(Enum):
    NONE = auto()
    SAVED = auto()
    DECLINED = auto()
    GIVEN_UP = auto()
    NOT_SAVED = auto()
    STOPPED = auto()


class CollectionError(Exception):
    """A call that the state does not allow. The message names no value."""

    def __init__(self) -> None:
        super().__init__("callback collection: not confirmed")


@dataclass(frozen=True)
class Reply:
    """What a step gives back. ``line`` is the line the model is to say (None: none), ``promise``
    is True only for line 5, ``ask_again`` asks the model to take the value once more, ``retry``
    says the same key is sent again, ``refused`` is a fixed reason (never a value)."""

    line: str | None = None
    promise: bool = False
    ask_again: bool = False
    retry: bool = False
    refused: str | None = None
    which: str | None = None  # "name" or "number": the value that is not usable (never the value)


class CallbackCollection:
    """One per call. The values are held only as :class:`Secret`; they are not carried into a new
    AI session (:meth:`recovered` clears them). Counts are per call."""

    def __init__(self) -> None:
        self._state = State.IDLE
        self._result = Result.NONE
        self._name: Secret | None = None
        self._number: Secret | None = None
        self._wrong = 0
        self._readbacks = 0
        self._turns = 0  # caller turns that ended
        self._readback_turn = -1  # the value of _turns when the last read-back was spoken
        self._offers = 0
        self._recovery_cut = False  # the last recovery cut the window: one more offer is allowed
        self._sent = False
        self._retries = 0
        # every value ever held in this call, for the mask only (never a tool result, a log or a new
        # session)
        self._seen_names: list[Secret] = []
        self._seen_numbers: list[Secret] = []
        # after a committed save: "none", "offered" (line 9 asked), "sending" (the message), "done"
        self._post = "none"
        self._offer_turn = -1

    def __repr__(self) -> str:
        return f"CallbackCollection(state={self._state.name}, result={self._result.name})"

    @property
    def state(self) -> State:
        return self._state

    @property
    def result(self) -> Result:
        return self._result

    @property
    def readbacks(self) -> int:
        return self._readbacks

    @property
    def offers_made(self) -> int:
        return self._offers

    def held(self) -> tuple[Secret | None, Secret | None]:
        """The held values, for the mask and the save. Never for a tool result or a log."""
        return self._name, self._number

    def masking_values(self) -> tuple[list[Secret], list[Secret]]:
        """Every name and every number held in this call, the earlier ones too (a correction
        replaces the value, but the old one is still in the transcript). Used only by the mask."""
        return list(self._seen_names), list(self._seen_numbers)

    def _closed(self) -> bool:
        return self._state is State.CLOSED

    def _give_up(self) -> Reply:
        self._result = Result.GIVEN_UP
        self._state = State.CLOSED
        return Reply(line=LINE_7)

    def offer(self, *, unanswered: bool) -> Reply:
        """Line 1, or line 1b after nobody could join. Once per call; after a recovery that cut the
        window, once more if nothing was sent (condition d)."""
        if self._closed() or self._result is not Result.NONE or self._sent:
            return Reply(refused="closed")
        if self._state is not State.IDLE:
            return Reply(refused="offer_used")
        if self._offers >= 1 and not (self._recovery_cut and self._offers == 1):
            return Reply(refused="offer_used")
        self._offers += 1
        self._state = State.OFFERED
        return Reply(line=LINE_1B if unanswered else LINE_1)

    def recovered(self) -> None:
        """The AI session was replaced (end 7). The held values are not carried over. A request that
        already left is not touched here: its answer still decides the line."""
        if self._result is not Result.NONE or self._state in (State.SENDING, State.CLOSED):
            return
        self._name = None
        self._number = None
        self._recovery_cut = True
        self._state = State.IDLE

    def propose(self, name: str | None = None, number: str | None = None) -> Reply:
        """Check the shape of a value and hold it. A value that is not a name or a number counts as
        wrong; the second wrong one gives line 7. Both held: the read-back is due (line 3, no line
        returned here: the runtime speaks it with :func:`read_back_line`)."""
        if self._result is Result.SAVED:
            return self._after_save()
        if self._sent or self._result is Result.NOT_SAVED:
            return Reply(refused="sent")
        if self._closed():
            return Reply(refused="closed")
        if self._state is State.IDLE:
            return Reply(refused="not_offered")
        if name is None and number is None:
            return Reply(refused="no_values")
        new_name, new_number = self._name, self._number
        if name is not None:
            checked = check_name(name)
            if checked is None:
                self._wrong += 1
                return self._wrong_value("name")
            new_name = Secret(checked)
            self._seen_names.append(new_name)
        if number is not None:
            checked_number = check_number(number)
            if checked_number is None:
                self._wrong += 1
                return self._wrong_value("number")
            new_number = Secret(checked_number)
            self._seen_numbers.append(new_number)
        self._name, self._number = new_name, new_number
        if self._name is None or self._number is None:
            if self._name is not None:
                self._state = State.NAME_HELD
                return Reply(line=LINE_2)
            return Reply()  # a number before a name: held, the name is asked for
        if self._readbacks >= MAX_READBACKS:
            return self._give_up()
        self._readbacks += 1
        self._readback_turn = self._turns
        self._state = State.READ_BACK
        return Reply()

    def _wrong_value(self, which: str) -> Reply:
        if self._wrong >= MAX_WRONG:
            return self._give_up()
        return Reply(ask_again=True, refused="shape", which=which)

    def _after_save(self) -> Reply:
        """A correction after a committed save: line 9, once. No value is held or saved."""
        if self._post == "none":
            self._post = "offered"
            self._offer_turn = self._turns
            return Reply(line=LINE_9)
        return Reply(refused="sent")

    def caller_turn_ended(self) -> None:
        self._turns += 1

    def correction(self) -> Reply:
        """The caller changed something after the read-back (line 4). The new value is then read
        back again. After the request left, a correction gets line 8 (or nothing once a result is
        set)."""
        if self._result is Result.SAVED:
            return self._after_save()
        if self._sent:
            if self._state is State.SENDING:
                return Reply(line=LINE_8B, refused="sent")  # sent, no answer yet: not sure
            return Reply(refused="sent")
        if self._closed():
            return Reply(refused="closed")
        if self._state in (State.READ_BACK, State.CONFIRMED):
            self._state = State.CORRECTING
            return Reply(line=LINE_4)
        return Reply(refused="no_readback")

    def confirm(self) -> Reply:
        """The caller said yes to the read-back. Allowed only in a NEW caller turn since the
        read-back, and never with values that were not read back."""
        if self._sent or self._result in (Result.SAVED, Result.NOT_SAVED):
            return Reply(refused="sent")
        if self._closed():
            return Reply(refused="closed")
        if self._state is State.CONFIRMED:
            return Reply(refused="already_confirmed")
        if self._state is not State.READ_BACK:
            return Reply(refused="no_readback")
        if self._turns == self._readback_turn:
            return Reply(refused="same_turn")
        self._state = State.CONFIRMED
        return Reply()

    def decline(self) -> Reply:
        """The caller does not want to give the details (line 6). Closes without a save and drops
        the held values (they stay in ``masking_values`` for the mask until the call ends)."""
        if self._state is State.IDLE:
            return Reply(refused="not_offered")
        if self._sent or self._state is State.CONFIRMED:
            return Reply(refused="sent")
        if self._closed() or self._result is not Result.NONE:
            return Reply(refused="closed")
        self._result = Result.DECLINED
        self._state = State.CLOSED
        self._name = None
        self._number = None
        return Reply(line=LINE_6)

    def begin_send_refused(self) -> str | None:
        """None when the save may start now; otherwise the fixed reason."""
        if self._state is State.CONFIRMED:
            return None
        if self._closed() or self._result is not Result.NONE:
            return "closed"
        return "not_confirmed"

    def begin_send(self) -> None:
        """The request leaves: from here no value changes and no correction is possible."""
        if self.begin_send_refused() is not None:
            raise CollectionError()
        self._state = State.SENDING
        self._sent = True

    def sent(self, outcome: str, *, maybe_landed: bool = True) -> Reply:
        """The server's answer for the one key of this ticket. ``committed`` gives line 5 (and only
        that). ``operation_in_progress`` is retried with the same key, a bounded number of times.
        A refusal that says nothing was done gives 8a; a retryable refusal gives 8a only when no
        earlier attempt may have landed (``maybe_landed`` False); every other outcome, and an
        exhausted retry, gives 8b. Nothing is given after either line 8 (no offer, no line 9)."""
        if self._state is not State.SENDING:
            return Reply(refused="closed" if self._closed() else "not_sending")
        if outcome == COMMITTED:
            self._result = Result.SAVED
            self._state = State.CLOSED
            return Reply(line=LINE_5, promise=True)
        if outcome == RETRYABLE:
            self._retries += 1
            if self._retries <= MAX_RETRIES:
                return Reply(retry=True)
            outcome = "unknown"  # the retries are used up: an earlier attempt may have landed
        definite = outcome in DEFINITE_REFUSALS or (
            outcome in RETRYABLE_REFUSALS and not maybe_landed
        )
        self._result = Result.NOT_SAVED
        self._state = State.CLOSED
        return Reply(line=LINE_8A if definite else LINE_8B)

    def confirm_message(self) -> Reply:
        """The caller said yes to line 9 in a NEW caller turn: the one message may be sent now."""
        if self._result is not Result.SAVED:
            return Reply(refused="closed")
        if self._post == "none":
            return Reply(refused="no_offer")
        if self._post != "offered":
            return Reply(refused="message_done")
        if self._turns == self._offer_turn:
            return Reply(refused="same_turn")
        self._post = "sending"
        return Reply()

    def message_done(self, *, left: bool) -> Reply:
        """The message's answer: line 10 when it was left (committed), line 11 otherwise. Once."""
        if self._post != "sending":
            raise CollectionError()
        self._post = "done"
        return Reply(line=LINE_10 if left else LINE_11)

    def stop(self) -> Reply:
        """An emergency, a transfer, a hold or the end of the call (ends 4, 5, 8): nothing is saved
        from here and no line is given. A request that already left is not recalled; its answer is
        then not spoken."""
        if self._closed():
            return Reply()
        if self._result is Result.NONE:
            self._result = Result.STOPPED
        self._state = State.CLOSED
        return Reply()
