"""S1-4c G2 stage 1: the caller's name and callback number, unverified caller (the worker's rules).

Three parts, all pure (no LiveKit, no Frappe, no clock):

- :func:`check_name` and :func:`check_number`: the server's shape rules (desk-methods.md section 4a,
  apps/ai_call_center ``callback_details.clean_name`` / ``clean_number``). Both implementations are
  tested against one table (docs/receptionist/contracts/callback-details.vectors.json).
- the lines 1 to 11 of PR-G2-LINES.md, word for word (line 3 and line 4 as text only).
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

from receptionist.callback_correction import LINE_9 as LINE_9
from receptionist.callback_correction import LINE_10 as LINE_10
from receptionist.callback_correction import LINE_11 as LINE_11
from receptionist.callback_correction import CorrectionOffer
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
# Line 3 is the model's words with the values; the braces are its two slots (text only).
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
# Refusals that give 8a only when this send cannot have landed, else 8b: rate_limited,
# session_ended (the client's precheck: nothing was sent) and NOT_SENT. internal_error and
# unavailable are not here: after such a failure the write can remain, so they give 8b.
NOT_SENT: Final = "not_sent"  # the time bound passed before the first send
ATTEMPT_DEPENDENT_REFUSALS: Final = frozenset({"rate_limited", "session_ended", NOT_SENT})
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
RESEND: Final = "resend"  # one value was corrected: the model passes both again, asking nobody
SAVED_AGAIN: Final = "saved_again"  # the saved values passed again: the saved answer, nothing sent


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
    which: str | None = None  # "name" or "number": the value not usable, or the corrected one


def _is_given(value: object) -> bool:
    """None and blank text are not a value."""
    return value is not None and not (isinstance(value, str) and not value.strip())


def _once(values: list[Secret]) -> list[Secret]:
    """Each distinct value once, in the order first seen (a value can be remembered twice)."""
    seen: dict[str, Secret] = {}
    for value in values:
        seen.setdefault(value.reveal(), value)
    return list(seen.values())


_SPOKEN: Final = {
    "zero": 0, "oh": 0, "o": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9,
}  # fmt: skip
_REPEAT_OF: Final = {"double": 2, "triple": 3, "treble": 3}
MIN_REFUSED_DIGITS: Final = 7  # a refused number keeps its digits only from this count (B4)


def digits_of(text: str) -> str:
    """The digits of a value that is not a number, spoken words included ("five one", "oh"); a
    repeat word doubles the digit after it. Used only for the mask (B4)."""
    out: list[str] = []
    times = 1
    for token in re.findall(r"[0-9]|[A-Za-z]+", text):
        lowered = token.lower()
        if lowered in _REPEAT_OF:
            times = _REPEAT_OF[lowered]
            continue
        if token.isdigit():
            digit = token
        elif lowered in _SPOKEN:
            digit = str(_SPOKEN[lowered])
        else:
            continue
        out.append(digit * times)
        times = 1
    return "".join(out)


_UK_NUMBER: Final = re.compile(r"(?:\+|00)?440?([0-9]{9,10})")


def _one_form(number: str) -> str:
    """A UK number in one form (0...), so that its two forms compare equal, as the mask treats
    them."""
    found = _UK_NUMBER.fullmatch(number)
    return "0" + found.group(1) if found else number


def _says_a_number(value: object) -> bool:
    """Number text without a digit ("same number") is no number. Spoken digit words count only
    from the length of a number, so "the same one" is none either."""
    if not isinstance(value, str):
        return value is not None
    return any(c.isdigit() for c in value) or len(digits_of(value)) >= MIN_REFUSED_DIGITS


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
        self._starts = 0  # caller turns that have started in this call
        self._session = 0  # the number of the current AI session
        self._asked = (0, -1)  # (session, _starts) when the last read-back was asked
        self._send_session = 0  # the session that started the save
        self._given: set[str] = set()  # given in this session and not rejected since
        self._offers = 0
        self._recovery_cut = False  # the last recovery cut the window: one more offer is allowed
        self._sent = False
        self._retries = 0
        # every value ever said or held in this call, for the mask only (never a tool result, a log
        # or a new session)
        self._seen_names: list[Secret] = []
        self._seen_numbers: list[Secret] = []
        self._correction = CorrectionOffer()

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
        """Every name and every number said or held in this call, the earlier ones too (a correction
        replaces the value, but the old one is still in the transcript). Used only by the mask."""
        return _once(self._seen_names), _once(self._seen_numbers)

    def _closed(self) -> bool:
        return self._state is State.CLOSED

    def _give_up(self) -> Reply:
        self._result = Result.GIVEN_UP
        self._state = State.CLOSED
        return Reply(line=LINE_7)

    def caller_turn_started(self) -> None:
        """A caller turn started. Only a turn that starts after a read-back can say yes to it."""
        self._starts += 1

    def remember(self, name: str | None = None, number: str | None = None) -> None:
        """Keep a value the caller said, for the mask only, whatever happens to it next (a refused
        step, a window already closed). Only what passes the shape check is kept as it is. A refused
        number is kept as its digits, and only with at least seven. A refused name is not kept. One
        unusable value does not affect the others (B4)."""
        if name:
            checked = check_name(name)
            if checked is not None:
                self._seen_names.append(Secret(checked))
        if number:
            checked_number = check_number(number)
            if checked_number is None:
                digits = digits_of(number)
                checked_number = digits if len(digits) >= MIN_REFUSED_DIGITS else None
            if checked_number is not None:
                self._seen_numbers.append(Secret(checked_number))

    def invalidate_readback(self) -> None:
        """Any new value during a read-back drops both held values, before anything is checked (B1).
        The caller must give both again, and the old read-back cannot be confirmed."""
        if self._state is State.READ_BACK:
            self._name = None
            self._number = None
            self._state = State.CORRECTING

    def offer_refusal(self) -> str | None:
        """Why line 1 or 1b cannot be offered now, or None."""
        if self._closed() or self._result is not Result.NONE or self._sent:
            return "closed"
        if self._state is not State.IDLE:
            return "offer_used"
        if self._offers >= 1 and not (self._recovery_cut and self._offers == 1):
            return "offer_used"
        return None

    def offer(self, *, unanswered: bool) -> Reply:
        """Line 1, or line 1b after nobody could join. Once per call; after a recovery that cut the
        window, once more if nothing was sent (condition d)."""
        refused = self.offer_refusal()
        if refused is not None:
            return Reply(refused=refused)
        self._offers += 1
        self._state = State.OFFERED
        return Reply(line=LINE_1B if unanswered else LINE_1)

    def recovered(self) -> None:
        """The AI session was replaced (end 7). The held values are not carried over, and no
        question of the old session can be answered any more. A request that already left is not
        touched here: its answer still decides the result."""
        self._session += 1
        self._given.clear()
        if self._result is not Result.NONE or self._state in (State.SENDING, State.CLOSED):
            return
        self._name = None
        self._number = None
        self._recovery_cut = True
        self._state = State.IDLE

    def _differs(self, name: object, number: object) -> bool:
        """True when a value given is not the one held. A value of a wrong type or shape differs."""
        if _is_given(name):
            checked = check_name(name)
            held = self._name
            if checked is None or held is None or checked.casefold() != held.reveal().casefold():
                return True
        if not _says_a_number(number):
            return False
        checked = check_number(number)
        held = self._number
        return checked is None or held is None or _one_form(checked) != _one_form(held.reveal())

    def note_correction(self, name: object, number: object) -> None:
        """While the save is on its way, a different value is a correction; the same values again
        are not."""
        if self._state is State.SENDING and self._differs(name, number):
            self._correction.note_correction(self._session)

    def forget(self, which: str) -> None:
        """A value of the wrong type was passed for ``which``: unless one is held, it no longer
        counts as given."""
        if (self._name if which == "name" else self._number) is None:
            self._given.discard(which)

    def propose(self, name: str | None = None, number: str | None = None) -> Reply:
        """Check the shape of a value and hold it. A value that is not a name or a number counts as
        wrong; the second wrong one gives line 7. Both held: the read-back is due (line 3, spoken by
        the model). During a read-back, any new value drops both held values first (B1): the caller
        must give both again, and the old read-back cannot be confirmed."""
        if self._result is Result.SAVED:
            return self._propose_after_save(name, number)
        if self._sent or self._result is Result.NOT_SAVED:
            self.note_correction(name, number)
            return Reply(refused="sent")
        if self._closed():
            return Reply(refused="closed")
        if self._state is State.IDLE:
            return Reply(refused="not_offered")
        self.invalidate_readback()
        if name is None and number is None:
            return Reply(refused="no_values")
        if name is not None:
            if check_name(name) is not None:
                self._given.add("name")
            else:
                self.forget("name")
        if number is not None:
            if check_number(number) is not None:
                self._given.add("number")
            else:
                self.forget("number")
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
                if "number" in self._given:
                    return Reply(refused=RESEND, which="name")
                return Reply(line=LINE_2)
            if "name" in self._given:
                return Reply(refused=RESEND, which="number")
            return Reply()  # a number before a name: held, the name is asked for
        if self._readbacks >= MAX_READBACKS:
            return self._give_up()
        self._readbacks += 1
        self._asked = (self._session, self._starts)
        self._state = State.READ_BACK
        return Reply()

    def _wrong_value(self, which: str) -> Reply:
        if self._wrong >= MAX_WRONG:
            return self._give_up()
        return Reply(ask_again=True, refused="shape", which=which)

    def other_given(self, which: str) -> bool:
        """Whether the value besides ``which`` was given in this session, so it can be passed again
        unchanged."""
        return ("number" if which == "name" else "name") in self._given

    def _propose_after_save(self, name: str | None, number: str | None) -> Reply:
        """Line 9 only for a value that differs from the saved one; an unusable name is not one. The
        saved values again give the saved answer: with line 5 only in the session that saved them,
        when there was no stop and no correction."""
        if not _says_a_number(number):
            number = None
        named = _is_given(name) and check_name(name) is not None
        if (named and self._differs(name, None)) or self._differs(None, number):
            return self._after_save()
        if (_is_given(name) or _is_given(number)) and not self._differs(name, number):
            promise = self._send_session == self._session and self._correction.untouched
            return Reply(line=LINE_5 if promise else None, promise=promise, refused=SAVED_AGAIN)
        return Reply(refused="sent")

    def _after_save(self) -> Reply:
        """A correction after a committed save: line 9. No value is held or saved."""
        if self._correction.ask(self._session, self._starts):
            return Reply(line=LINE_9)
        return Reply(refused="sent")

    def give_up_by_time(self) -> Reply:
        """The window's time limit (end 9). Line 7 when nothing has been sent. Once a save has left,
        the save's answer decides what is said, so nothing is said here (refused "sent")."""
        if self._sent:
            return Reply(refused="sent")
        if self._closed() or self._result is not Result.NONE:
            return Reply(refused="closed")
        return self._give_up()

    def confirm(self) -> Reply:
        """The caller said yes to the read-back. Allowed only for a read-back this session asked,
        after a caller turn that STARTED after it, and never with values that were not read
        back."""
        if self._sent or self._result in (Result.SAVED, Result.NOT_SAVED):
            return Reply(refused="sent")
        if self._closed():
            return Reply(refused="closed")
        if self._state is State.CONFIRMED:
            return Reply(refused="already_confirmed")
        if self._state is not State.READ_BACK or self._asked[0] != self._session:
            return Reply(refused="no_readback")
        if self._starts == self._asked[1]:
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

    def decline_message(self) -> Reply:
        """The caller declines line 9: no message is left. Line 6, once."""
        if self._result is not Result.SAVED:
            return Reply(refused="closed")
        refused = self._correction.decline(self._session)
        if refused is not None:
            return Reply(refused=refused)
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
        self._send_session = self._session
        self._correction.begin_save()

    def sent(self, outcome: str, *, maybe_landed: bool = True, later: bool = False) -> Reply:
        """The server's answer for the one key of this ticket. ``committed`` gives line 5, or line 9
        alone when the caller corrected during the save. ``operation_in_progress`` is retried with
        the same key, a bounded number of times. 8a is given only for a refusal of the FIRST send
        that says nothing was done (``maybe_landed`` False for an attempt-dependent one), or when
        nothing was sent. ``later`` (an earlier send left with no clear answer) and every other
        outcome give 8b. Nothing is given after either line 8 (no offer, no line 9)."""
        if self._state is not State.SENDING:
            return Reply(refused="closed" if self._closed() else "not_sending")
        if outcome == COMMITTED:
            self._result = Result.SAVED
            self._state = State.CLOSED
            if self._correction.after_commit(
                send_session=self._send_session, session=self._session, starts=self._starts
            ):
                return Reply(line=LINE_9)  # line 9 ALONE: no promise
            return Reply(line=LINE_5, promise=True)
        later = later or self._retries > 0  # an in_progress answer was a send too
        if outcome == RETRYABLE:
            self._retries += 1
            if self._retries <= MAX_RETRIES:
                return Reply(retry=True)
            outcome = "unknown"  # the retries are used up: an earlier attempt may have landed
        definite = not later and (
            outcome in DEFINITE_REFUSALS
            or (outcome in ATTEMPT_DEPENDENT_REFUSALS and not maybe_landed)
        )
        self._result = Result.NOT_SAVED
        self._state = State.CLOSED
        return Reply(line=LINE_8A if definite else LINE_8B)

    def confirm_message(self) -> Reply:
        """The caller said yes to line 9 in a caller turn that STARTED after line 9: the one message
        may be sent now."""
        if self._result is not Result.SAVED:
            return Reply(refused="closed")
        refused = self._correction.confirm(self._session, self._starts)
        if refused is not None:
            return Reply(refused=refused)
        return Reply()

    def message_done(self, *, left: bool) -> Reply:
        """The message's answer: line 10 when it was left (committed), line 11 otherwise. Once."""
        if not self._correction.sending:
            raise CollectionError()
        self._correction.done()
        return Reply(line=LINE_10 if left else LINE_11)

    def stop(self) -> Reply:
        """An emergency, a transfer, a hold or the end of the call (ends 4, 5, 8): nothing is saved
        from here and no line is given. A request that already left is not recalled; its answer is
        then not spoken. There is no line 9 and no message any more in this call."""
        self._correction.stop()
        if self._closed():
            return Reply()
        if self._result is Result.NONE:
            self._result = Result.STOPPED
        self._state = State.CLOSED
        return Reply()
