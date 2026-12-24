"""S1-4c G2 stage 2e: one table of every state of the callback collection, and every input against
every state, with five things asserted after EVERY cell.

The expected values are derived from the accepted rules and the rulings on them, not from the code.
A cell that differs from the code is a finding.

The rules behind the cells:

- Once one send has left without a clear answer, the result is "saved" only on a real committed,
  otherwise "can't be sure" (8b). Only a refusal of the first send, or nothing sent, gives 8a.
- A yes counts only for a question the current AI session has asked, and only after it was asked.
- After a stop of any kind: no line 9 and no message any more in this call. After a recovery, line 9
  is allowed again only when the caller corrects in the new session and says yes there.
- A different value during the save is a correction (a wrong type too); the same values again are
  not. A correction and then a commit give line 9 ALONE.
- A stop does not recall a request on its way, and nothing new leaves after it.

The five things, per cell:

1. held: exactly which name and number the collection holds.
2. confirm: a caller turn starts and confirm is called: the status, or the exact refusal.
3. sends: every pause and answer is released, then the exact number of save and message requests.
4. closed by: ``window.is_open`` and ``window.end``, at once and again after the release.
5. said: the exact line in the result (at once, and of a request that answers later) and everything
   that went through ``say``.

A sixth is checked too: a turn and a confirm AFTER the release (what a late answer left open).

The rows' four columns (:data:`COLUMNS`) are the same states in words.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Final

import pytest

from receptionist import callback_details as cd
from receptionist import callback_tools as ct
from receptionist.callback_window import BACKSTOP_S, LIMIT_TOTAL_S, CallbackWindow, End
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
from tests.test_callback_stage2c import NAME, NUMBER, NUMBER_STORED, TICKET, parsed
from tests.test_callback_window import FakeClock

N: Final = NAME
M: Final = NUMBER_STORED
A: Final = "Ada Lovelace"  # made up: the other name
BOTH: Final = (N, M)
NONE: Final[tuple[str | None, str | None]] = (None, None)

# state -> (held, confirmable, can still be sent, who or what closes it)
COLUMNS: dict[str, tuple[str, str, str, str]] = {
    "idle": ("nothing", "no", "one offer", "a stop ends the collection for the call"),
    "stopped_before_offer": ("nothing", "no", "nothing, not even an offer", "the stop"),
    "offered": (
        "nothing",
        "no",
        "a value",
        "the window: a stop, a recovery, a time limit, a decline, 2 unusable values",
    ),
    "name_held": ("name", "no", "the number", "the window, as above"),
    "read_back_same_turn": (
        "both",
        "not in the turn that was running when it was asked",
        "the save, after a later yes",
        "the window, as above, or a 3rd read-back",
    ),
    "read_back_confirmable": ("both", "yes", "the save", "the window, as above"),
    "correcting": ("nothing", "no", "both values", "the window, or the 2nd unusable value"),
    "correcting_one": ("the corrected value", "no", "both values", "the window, as above"),
    "offered_again": ("nothing", "no", "a value", "as offered; no further offer"),
    "sending_first": (
        "both, sent",
        "no",
        "one retry with the same key and body",
        "the answer, the 8 s bound, or a stop or recovery (the request is not recalled)",
    ),
    "sending_corrected": (
        "both, sent",
        "no",
        "one retry with the same key and body",
        "as above; a commit then gives line 9 alone",
    ),
    "sending_recovered": (
        "both, sent",
        "no",
        "nothing more",
        "the answer, never spoken",
    ),
    "sending_corrected_recovered": (
        "both, sent",
        "no",
        "nothing more",
        "the answer, never spoken, and no line 9 from it",
    ),
    "sending_retry_pause": (
        "both, sent",
        "no",
        "one retry with the same key and body",
        "the retry's answer, the 8 s bound, or a stop or recovery in the pause",
    ),
    "sending_second": ("both, sent", "no", "nothing more", "the answer, or the 8 s bound"),
    "sending_lost_commit": (
        "both, sent and stored",
        "no",
        "nothing more",
        "the answer: saved on a commit, else 8b",
    ),
    "saved": (
        "both, saved",
        "no line 9 yet",
        "line 9 after a correction",
        "closed by the answer (5)",
    ),
    "saved_stopped": ("both, saved", "no", "nothing", "the stop"),
    "saved_recovered": (
        "both, saved",
        "no line 9 yet",
        "line 9 after a correction in the new session",
        "closed by the answer (5)",
    ),
    "not_saved_refused": ("both, not saved", "no", "nothing", "closed by the answer (8a)"),
    "not_saved_unknown": ("both, not saved", "no", "nothing", "closed by the answer (8b)"),
    "declined": ("nothing", "no", "nothing", "the decline (6)"),
    "given_up": (
        "nothing",
        "no",
        "nothing",
        "the 2nd unusable value, a 3rd read-back or a time limit (7)",
    ),
    "stopped_esc": ("nothing", "no", "nothing", "stop: the window ends with 4"),
    "stopped_urg": ("nothing", "no", "nothing", "stop: the window ends with 5"),
    "stopped_ver": ("nothing", "no", "nothing", "stop: the window ends with 6"),
    "stopped_end": ("nothing", "no", "nothing", "stop: the window ends with 8"),
    "recovered": (
        "nothing",
        "no",
        "one new offer, as nothing was sent",
        "recovered(): the window ends with 7",
    ),
    "line9_offered": (
        "both, saved",
        "after a later yes in this session",
        "the one message",
        "a decline, a stop, or a recovery (which ends this offer)",
    ),
    "line9_confirmable": ("both, saved", "yes", "the one message", "as above"),
    "line9_declined": ("both, saved", "no", "nothing", "the decline (6)"),
    "line9_recovered": (
        "both, saved",
        "no",
        "line 9 again, after a correction in the new session",
        "recovered()",
    ),
    "message_sending": (
        "both, saved",
        "no",
        "one retry with the same key",
        "the answer, the 8 s bound, or a stop or recovery",
    ),
    "message_retry_pause": (
        "both, saved",
        "no",
        "one retry with the same key",
        "the retry's answer, the 8 s bound, or a stop or recovery in the pause",
    ),
    "message_sent": ("both, saved", "no", "nothing", "closed by the answer (10)"),
    "message_not_left": ("both, saved", "no", "nothing", "closed by the answer (11)"),
}

# the inputs that are a model tool (or runtime) call with a result: every row must say what it gives
CALLS: Final = (
    "Offer",
    "P_good",
    "P_new",
    "P_name_bad",
    "P_num_bad",
    "P_type",
    "Confirm",
    "Decline",
)
# events and answers: they give no result; a row lists only the ones that change something
STOPS: Final = {
    "Stop_esc": End.ESCALATION,
    "Stop_urg": End.URGENT,
    "Stop_ver": End.VERIFIED,
    "Stop_end": End.CALL_END,
}
SAVE_ANSWERS: Final = ("Save_good", "Save_refused", "Save_unknown", "Save_late", "Save_500")
MESSAGE_ANSWERS: Final = ("Msg_good", "Msg_refused", "Msg_unknown", "Msg_late")
EVENTS: Final = (
    "TurnStart",
    "TurnEnd",
    *STOPS,
    "Recovered",
    "TimeLimit",
    *SAVE_ANSWERS,
    *MESSAGE_ANSWERS,
)
INPUTS: Final = (*CALLS, *EVENTS)


@dataclass(frozen=True)
class Exp:
    held: tuple[str | None, str | None] = NONE
    confirm: str = "refused:closed"
    sends: tuple[int, int] = (0, 0)  # (save requests, message requests) once all is released
    window: tuple[bool, End | None] = (True, None)
    after: tuple[bool, End | None] | None = None  # the window after the release (None: unchanged)
    later: tuple[str, str | None] | None = None  # the answer of a request still on its way
    said: tuple[str, ...] = ()
    yes_after: str | None = None  # a yes after the release (None: the same as ``confirm``)
    reply: str = "-"
    line: str | None = None


Cells = dict[str, dict[str, Any]]


def _closed(end: End) -> tuple[bool, End]:
    return (False, end)


SAVE_ANSWERED = _closed(End.SAVE_ANSWERED)
TIME_UP = _closed(End.TIME_LIMIT)

PROPOSALS: Final = ("P_good", "P_new", "P_name_bad", "P_num_bad")


def _calls(
    reply: str,
    *,
    offer: str,
    confirm: str,
    decline: str = "nothing_to_do",
    **typed: Any,
) -> Cells:
    """The calls of a row that takes no value any more: all four proposals give ``reply``."""
    cells: Cells = {inp: {"reply": reply} for inp in PROPOSALS}
    cells["Offer"] = {"reply": offer}
    cells["Confirm"] = {"reply": confirm}
    cells["Decline"] = {"reply": decline}
    cells["P_type"] = {"reply": "invalid_arguments", "line": "as_text", **typed}
    return cells


def _stops(**changes: Any) -> Cells:
    """The four stops: the window ends with the stop's end."""
    return {inp: {"window": _closed(end), **changes} for inp, end in STOPS.items()}


def _stops_closed(**changes: Any) -> Cells:
    """The four stops on a row whose window is closed already: the first end stays."""
    return {inp: dict(changes) for inp in STOPS}


def _held_both(held: tuple[str | None, str | None] = BOTH) -> dict[str, Any]:
    return {"reply": "held_both", "line": "read_back", "held": held, "confirm": "saved"}


def _declined() -> dict[str, Any]:
    return {
        "reply": "declined",
        "line": "L6",
        "held": NONE,
        "confirm": "refused:closed",
        "window": _closed(End.DECLINED),
    }


def _asked(which: str, held: tuple[str | None, str | None], line: str) -> dict[str, Any]:
    return {"reply": f"not_usable:{which}", "line": line, "held": held, "confirm": NO_READBACK}


def _time_up(**changes: Any) -> dict[str, Any]:
    """A time limit before any send: line 7 once, through ``say``."""
    return {"window": TIME_UP, "said": ("L7",), "confirm": "refused:closed", **changes}


NO_READBACK: Final = "refused:no_readback"
GONE: Final = "refused:window_closed"
SENT: Final = "refused:sent"
NO_OFFER: Final = "refused:no_offer"
DONE: Final = "refused:message_done"


def _collecting(
    held: tuple[str | None, str | None],
    cells: Cells,
    *,
    confirm: str,
) -> Cells:
    """The events every open row before a send shares: a stop keeps what is held (no rule drops it;
    it can never be sent), a recovery carries nothing over, a time limit says line 7."""
    shared: Cells = {
        "Offer": {"reply": "refused:offer_used"},
        "Confirm": {"reply": confirm},
        "Decline": _declined(),
        "P_type": {"reply": "invalid_arguments", "line": "as_text"},
        **_stops(confirm="refused:closed"),
        "Recovered": {"held": NONE, "window": _closed(End.REPLACED), "confirm": GONE},
        "TimeLimit": _time_up(),
    }
    return {**shared, **cells}


# --- the rows --------------------------------------------------------------------------------


def _offered_cells() -> Cells:
    return _collecting(
        NONE,
        {
            "P_good": _held_both(),
            "P_new": {"reply": "name_held", "line": "L2", "held": (A, None)},
            "P_name_bad": _asked("name", NONE, "again"),
            "P_num_bad": _asked("number", NONE, "again"),
        },
        confirm=NO_READBACK,
    )


def _read_back_cells(confirm: str) -> Cells:
    return _collecting(
        BOTH,
        {
            "P_good": _held_both(),
            # a correction of one value: both are asked for in one call, the caller not again
            "P_new": {
                "reply": "call_again:name",
                "line": "resend",
                "held": (A, None),
                "confirm": NO_READBACK,
            },
            "P_name_bad": _asked("name", NONE, "again_unchanged"),
            "P_num_bad": _asked("number", NONE, "again_unchanged"),
            "P_type": {
                "reply": "invalid_arguments",
                "line": "as_text",
                "held": NONE,
                "confirm": NO_READBACK,
            },
        },
        confirm=confirm,
    )


def _sending_cells(*, second: bool, pause: bool, corrected: bool) -> Cells:
    """A save on its way. ``second``: the first send ended with no clear answer (so never 8a).
    ``pause``: between the two sends. ``corrected``: the caller gave another value during it."""
    first = not second
    retried = 2 if (second or pause) else 1
    saved_line = "L9" if corrected else "L5"
    saved_yes = "message_left" if corrected else NO_OFFER
    refused_line = "L8a" if first and not pause else "L8b"
    cells = _calls(SENT, offer="refused:closed", confirm=SENT)
    for inp in ("P_new", "P_name_bad", "P_num_bad", "P_type"):
        cells[inp] = {**cells[inp], "later": ("saved", "L9"), "yes_after": "message_left"}
    stop_sends = (1, 0) if pause else (retried, 0)
    cells.update(
        _stops(
            sends=stop_sends,
            after=None,
            later=("stopped", None),
            confirm=SENT,
            yes_after=SENT,
        )
    )
    cells["Recovered"] = {
        "window": _closed(End.REPLACED),
        "after": None,
        "sends": stop_sends,
        "later": ("recovered", None),
        "confirm": GONE,
        # in the pause the retry no longer leaves: not saved for sure; else the commit is real
        "yes_after": SENT if pause else NO_OFFER,
    }
    cells["TimeLimit"] = {"window": TIME_UP, "confirm": GONE, "after": TIME_UP}
    # an answer: the reply is the pending call's, so nothing is pending any more
    done: dict[str, Any] = {"window": SAVE_ANSWERED, "later": None, "after": None}
    cells["Save_good"] = {
        **done,
        "reply": "saved",
        "line": saved_line,
        "sends": (retried, 0),
        "confirm": "message_left" if corrected else NO_OFFER,
        "yes_after": saved_yes,
    }
    not_saved: dict[str, Any] = {**done, "reply": "not_saved", "confirm": SENT, "yes_after": SENT}
    cells["Save_refused"] = {**not_saved, "line": refused_line, "sends": (retried, 0)}
    cells["Save_unknown"] = {**not_saved, "line": "L8b", "sends": (2, 0)}
    cells["Save_late"] = {**not_saved, "line": "L8b", "sends": (1, 0) if pause else (retried, 0)}
    # a 500 is a failure, not a refusal: the write can remain, on the first send too
    cells["Save_500"] = {**not_saved, "line": "L8b", "sends": (retried, 0)}
    return cells


def _recovered_sending_cells() -> Cells:
    """A save cut by a recovery: nothing more leaves and no line is ever spoken for it."""
    cells = _calls(GONE, offer=GONE, confirm=GONE)
    cells.update(_stops_closed(confirm=SENT, yes_after=SENT))
    done: dict[str, Any] = {"reply": "recovered", "later": None}
    cells["Save_good"] = {**done, "confirm": NO_OFFER, "yes_after": NO_OFFER}
    for inp in ("Save_refused", "Save_unknown", "Save_late", "Save_500"):
        cells[inp] = {**done, "confirm": SENT, "yes_after": SENT}
    return cells


def _closed_cells(reply: str, confirm: str, **stopped: Any) -> Cells:
    cells = _calls(reply, offer=GONE, confirm=confirm)
    cells.update(_stops_closed(**stopped))
    return cells


def _again(line: str = "no_promise") -> dict[str, Any]:
    """The same values after a save: the saved answer, nothing new is sent."""
    return {"reply": "saved", "line": line}


def _saved_cells(*, stopped: bool, promised: str = "no_promise") -> Cells:
    cells = _closed_cells(SENT, NO_OFFER)
    cells["P_good"] = _again(promised)
    if not stopped:
        # line 9 only for a value that differs; an unusable name is not one
        for inp in ("P_new", "P_num_bad"):
            cells[inp] = {"reply": "correction_offered", "line": "L9", "confirm": "message_left"}
    return cells


def _line9_cells(confirm: str) -> Cells:
    cells = _calls(SENT, offer=GONE, confirm=confirm, decline="declined")
    cells["Decline"] = {"reply": "declined", "line": "L6", "confirm": DONE}
    cells.update(_stops_closed(confirm=DONE))
    cells["P_good"] = _again()
    cells["Recovered"] = {"confirm": NO_OFFER}
    return cells


def _message_cells(*, pause: bool) -> Cells:
    cells = _calls(SENT, offer=GONE, confirm=DONE)
    cells["P_good"] = _again()
    for inp, name in (*((s, "stopped") for s in STOPS), ("Recovered", "recovered")):
        cells[inp] = {"later": (name, None), "sends": (1, 1)}
    done: dict[str, Any] = {"later": None}
    left = 2 if pause else 1
    cells["Msg_good"] = {**done, "reply": "message_left", "line": "L10", "sends": (1, left)}
    failed: dict[str, Any] = {**done, "reply": "message_not_left", "line": "L11"}
    cells["Msg_refused"] = {**failed, "sends": (1, left)}
    cells["Msg_unknown"] = {**failed, "sends": (1, 2)}
    cells["Msg_late"] = {**failed, "sends": (1, 1)}
    return cells


@dataclass(frozen=True)
class Row:
    base: Exp
    cells: Cells
    pending: str | None = None  # "save" or "message": a request is on its way or in its pause
    pause: bool = False


def _sending_row(
    *,
    second: bool = False,
    pause: bool = False,
    corrected: bool = False,
) -> Row:
    base = Exp(
        held=BOTH,
        confirm=SENT,
        sends=(2 if (second or pause) else 1, 0),
        after=SAVE_ANSWERED,
        later=("saved", "L9" if corrected else "L5"),
        yes_after="message_left" if corrected else NO_OFFER,
    )
    cells = _sending_cells(second=second, pause=pause, corrected=corrected)
    return Row(base, cells, pending="save", pause=pause)


def _recovered_sending_row() -> Row:
    base = Exp(
        held=BOTH,
        confirm=GONE,
        sends=(1, 0),
        window=_closed(End.REPLACED),
        later=("recovered", None),
        yes_after=NO_OFFER,
    )
    return Row(base, _recovered_sending_cells(), pending="save")


def _saved_base(confirm: str, sends: tuple[int, int] = (1, 0)) -> Exp:
    return Exp(held=BOTH, confirm=confirm, sends=sends, window=SAVE_ANSWERED)


def _done_row(held: tuple[str | None, str | None], end: End, reply: str, confirm: str) -> Row:
    return Row(Exp(held=held, confirm=confirm, window=_closed(end)), _closed_cells(reply, confirm))


def _rows() -> dict[str, Row]:
    offered = Row(Exp(confirm=NO_READBACK), _offered_cells())
    stopped = {
        name: _done_row(NONE, end, "refused:closed", "refused:closed")
        for name, end in (
            ("stopped_esc", End.ESCALATION),
            ("stopped_urg", End.URGENT),
            ("stopped_ver", End.VERIFIED),
            ("stopped_end", End.CALL_END),
        )
    }
    never_opened: tuple[bool, End | None] = (False, None)
    idle_cells = _calls(GONE, offer="offered", confirm=GONE)
    idle_cells["Offer"] = {
        "reply": "offered",
        "line": "L1",
        "window": (True, None),
        "confirm": NO_READBACK,
    }
    idle_cells.update(_stops_closed(confirm="refused:closed"))

    recovered_cells = _calls(GONE, offer="offered", confirm=GONE)
    recovered_cells["Offer"] = dict(idle_cells["Offer"])
    recovered_cells.update(_stops_closed(confirm="refused:closed"))

    name_held = _collecting(
        (N, None),
        {
            "P_good": _held_both(),
            "P_new": {"reply": "name_held", "line": "L2", "held": (A, None)},
            "P_name_bad": _asked("name", (N, None), "again"),
            "P_num_bad": _asked("number", (N, None), "again_unchanged"),
        },
        confirm=NO_READBACK,
    )
    given_up = {
        "reply": "given_up",
        "line": "L7",
        "held": NONE,
        "confirm": "refused:closed",
        "window": _closed(End.GIVEN_UP),
    }
    correcting = _collecting(
        NONE,
        {
            "P_good": _held_both(),
            # the number was refused, so the number is what is missing: line 2
            "P_new": {"reply": "name_held", "line": "L2", "held": (A, None)},
            "P_name_bad": dict(given_up),
            "P_num_bad": dict(given_up),
        },
        confirm=NO_READBACK,
    )
    correcting_one = _collecting(
        (A, None),
        {
            "P_good": _held_both(),
            "P_new": {"reply": "call_again:name", "line": "resend"},
            "P_name_bad": _asked("name", (A, None), "again_unchanged"),
            "P_num_bad": _asked("number", (A, None), "again_unchanged"),
        },
        confirm=NO_READBACK,
    )
    confirmable = _read_back_cells("saved")
    confirmable["Confirm"] = {
        "reply": "saved",
        "line": "L5",
        "confirm": NO_OFFER,
        "window": SAVE_ANSWERED,
        "sends": (1, 0),
    }
    saved_recovered_cells = _saved_cells(stopped=False)
    line9_recovered = _saved_cells(stopped=False)
    line9_declined = _closed_cells(SENT, DONE)
    line9_declined["P_good"] = _again()
    message_done = _closed_cells(SENT, DONE)
    message_done["P_good"] = _again()
    line9_confirmable = _line9_cells("message_left")
    line9_confirmable["Confirm"] = {
        "reply": "message_left",
        "line": "L10",
        "confirm": DONE,
        "sends": (1, 1),
    }
    message_base = replace(_saved_base(DONE, (1, 1)), later=("message_left", "L10"))
    return {
        "idle": Row(Exp(confirm=GONE, window=never_opened), idle_cells),
        "stopped_before_offer": Row(
            Exp(window=never_opened),
            _closed_cells("refused:closed", "refused:closed"),
        ),
        "offered": offered,
        "name_held": Row(Exp(held=(N, None), confirm=NO_READBACK), name_held),
        "read_back_same_turn": Row(
            Exp(held=BOTH, confirm="saved"), _read_back_cells("refused:same_turn")
        ),
        "read_back_confirmable": Row(Exp(held=BOTH, confirm="saved"), confirmable),
        "correcting": Row(Exp(confirm=NO_READBACK), correcting),
        "correcting_one": Row(Exp(held=(A, None), confirm=NO_READBACK), correcting_one),
        "offered_again": offered,
        "sending_first": _sending_row(),
        "sending_corrected": _sending_row(corrected=True),
        "sending_recovered": _recovered_sending_row(),
        "sending_corrected_recovered": _recovered_sending_row(),
        "sending_retry_pause": _sending_row(pause=True),
        "sending_second": _sending_row(second=True),
        "sending_lost_commit": _sending_row(second=True),
        "saved": Row(_saved_base(NO_OFFER), _saved_cells(stopped=False, promised="L5")),
        "saved_stopped": Row(_saved_base(NO_OFFER), _saved_cells(stopped=True)),
        "saved_recovered": Row(_saved_base(NO_OFFER), saved_recovered_cells),
        "not_saved_refused": Row(_saved_base(SENT), _closed_cells(SENT, SENT)),
        "not_saved_unknown": Row(_saved_base(SENT, (2, 0)), _closed_cells(SENT, SENT)),
        "declined": _done_row(NONE, End.DECLINED, "refused:closed", "refused:closed"),
        "given_up": _done_row(NONE, End.GIVEN_UP, "refused:closed", "refused:closed"),
        **stopped,
        "recovered": Row(Exp(confirm=GONE, window=_closed(End.REPLACED)), recovered_cells),
        "line9_offered": Row(_saved_base("message_left"), _line9_cells("refused:same_turn")),
        "line9_confirmable": Row(_saved_base("message_left"), line9_confirmable),
        "line9_declined": Row(_saved_base(DONE), line9_declined),
        "line9_recovered": Row(_saved_base(NO_OFFER), line9_recovered),
        "message_sending": Row(message_base, _message_cells(pause=False), pending="message"),
        "message_retry_pause": Row(
            replace(message_base, sends=(1, 2)),
            _message_cells(pause=True),
            pending="message",
            pause=True,
        ),
        "message_sent": Row(_saved_base(DONE, (1, 1)), message_done),
        "message_not_left": Row(_saved_base(DONE, (1, 2)), message_done),
    }


ROWS: Final = _rows()
# the rows in which this session was never given a name
NOTHING_GIVEN: Final = frozenset(
    {
        "idle",
        "stopped_before_offer",
        "offered",
        "offered_again",
        "given_up",
        "stopped_esc",
        "stopped_urg",
        "stopped_ver",
        "stopped_end",
        "recovered",
        "sending_recovered",
        "sending_corrected_recovered",
        "saved_recovered",
        "line9_recovered",
    }
)


def test_the_table_is_complete() -> None:
    assert set(ROWS) == set(COLUMNS)
    for name, row in ROWS.items():
        assert set(row.cells) <= set(INPUTS), name
        assert set(CALLS) <= set(row.cells), name  # no call is left to a default


# --- the harness -----------------------------------------------------------------------------

LATE_BUDGET_S: Final = 0.3


class Built:
    def __init__(self, *, pause: bool, budget_s: float, message_budget_s: float) -> None:
        self.site = CallbackSite()
        self.clock = FakeClock()
        self.said: list[str] = []
        self.gate = asyncio.Event()
        self.in_pause = False
        self.pause = pause
        self.pending: asyncio.Task[str] | None = None
        transport = self.site.transport()

        def client(credential: Any) -> FrappeClient:
            session = SessionContext(Secret("MARKER-session"))
            return FrappeClient(BASE_URL, credential, session=session, transport=transport)

        self.window = CallbackWindow(clock=self.clock, scheduler=self.clock)
        self.tools = ct.CallbackTools(
            trusted=client(trusted_credential()),
            frappe=client(receptionist_credential()),
            ledger=KeyLedger(),
            ticket_id=TICKET,
            window=self.window,
            budget_s=budget_s,
            message_budget_s=message_budget_s,
            sleep=self._sleep,
            backoff_s=0.0,
            say=self.said.append,
        )

    async def _sleep(self, _seconds: float) -> None:
        if self.pause:
            self.in_pause = True
            await self.gate.wait()

    def saves(self) -> int:
        return len(self.site.methods(TRUSTED_PRINCIPAL, SET_METHOD))

    def messages(self) -> int:
        return len(self.site.methods(RECEPTIONIST_PRINCIPAL, ESCALATE_METHOD))

    async def until(self, pred: Callable[[], bool]) -> None:
        for _ in range(3000):
            if pred():
                return
            await asyncio.sleep(0)
        raise AssertionError("the expected request never started")

    # --- building blocks ---

    def offer(self) -> None:
        reply = parsed(self.tools.offer(callback_committed=True, unanswered=False))
        assert reply["status"] == "offered"

    async def read_back(self, *, turn: bool = True) -> None:
        self.offer()
        reply = parsed(await self.tools.propose_callback_details(NAME, NUMBER))
        assert reply["status"] == "held_both"
        if turn:
            self.tools.caller_turn_started()

    async def confirm(self) -> None:
        await self.tools.confirm_callback_details()

    async def saved(self, plan: list[str] | None = None) -> None:
        self.site.plan = plan or []
        await self.read_back()
        await self.confirm()

    async def line9(self) -> None:
        await self.saved()
        reply = parsed(await self.tools.propose_callback_details(A, None))
        assert reply["status"] == "correction_offered"

    async def start_save(self, plan: list[str], started: Callable[[], bool]) -> None:
        self.site.plan = plan
        await self.read_back()
        self.pending = asyncio.create_task(self.tools.confirm_callback_details())
        await self.until(started)

    async def start_message(self, plan: list[str], started: Callable[[], bool]) -> None:
        self.site.escalate_plan = plan
        await self.line9()
        self.tools.caller_turn_started()
        self.pending = asyncio.create_task(self.tools.confirm_callback_details())
        await self.until(started)

    async def release(self) -> str | None:
        """Every pause and every answer is let go; the pending call's result, if one was pending."""
        self.gate.set()
        self.site.release.set()
        task, self.pending = self.pending, None
        result = await task if task is not None else None
        for _ in range(20):
            await asyncio.sleep(0)
        return result


async def _build(row: str, b: Built) -> None:
    tools = b.tools
    if row == "idle":
        return
    if row == "stopped_before_offer":
        tools.stop(End.ESCALATION)
    elif row == "offered":
        b.offer()
    elif row == "name_held":
        b.offer()
        await tools.propose_callback_details(NAME, None)
    elif row == "read_back_same_turn":
        await b.read_back(turn=False)
    elif row == "read_back_confirmable":
        await b.read_back()
    elif row == "correcting":
        await b.read_back()
        await tools.propose_callback_details(None, "12345")
    elif row == "correcting_one":
        await b.read_back()
        await tools.propose_callback_details(A, None)
    elif row == "offered_again":
        await b.read_back()
        tools.recovered()
        b.offer()
    elif row == "sending_first":
        await b.start_save(["gate"], lambda: b.saves() == 1)
    elif row == "sending_corrected":
        await b.start_save(["gate"], lambda: b.saves() == 1)
        await tools.propose_callback_details(A, None)
    elif row == "sending_recovered":
        await b.start_save(["gate"], lambda: b.saves() == 1)
        tools.recovered()
    elif row == "sending_corrected_recovered":
        await b.start_save(["gate"], lambda: b.saves() == 1)
        await tools.propose_callback_details(A, None)
        tools.recovered()
    elif row == "sending_retry_pause":
        await b.start_save(["timeout_before", "gate"], lambda: b.in_pause)
    elif row == "sending_second":
        await b.start_save(["timeout_before", "gate"], lambda: b.saves() == 2)
    elif row == "sending_lost_commit":
        await b.start_save(["commit_then_timeout", "gate"], lambda: b.saves() == 2)
    elif row == "saved":
        await b.saved()
    elif row == "saved_stopped":
        await b.saved()
        tools.stop(End.ESCALATION)
    elif row == "saved_recovered":
        await b.saved()
        tools.recovered()
    elif row == "not_saved_refused":
        await b.saved(["refuse"])
    elif row == "not_saved_unknown":
        await b.saved(["timeout_before", "timeout_before"])
    elif row == "declined":
        await b.read_back()
        tools.decline_callback_details()
    elif row == "given_up":
        b.offer()
        await tools.propose_callback_details("1", None)
        await tools.propose_callback_details("2", None)
    elif row.startswith("stopped_"):
        b.offer()
        ends = {"esc": "Stop_esc", "urg": "Stop_urg", "ver": "Stop_ver", "end": "Stop_end"}
        tools.stop(STOPS[ends[row.removeprefix("stopped_")]])
    elif row == "recovered":
        await b.read_back()
        tools.recovered()
    elif row == "line9_offered":
        await b.line9()
    elif row == "line9_confirmable":
        await b.line9()
        tools.caller_turn_started()
    elif row == "line9_declined":
        await b.line9()
        tools.decline_callback_details()
    elif row == "line9_recovered":
        await b.line9()
        tools.recovered()
    elif row == "message_sending":
        await b.start_message(["gate"], lambda: b.messages() == 1)
    elif row == "message_retry_pause":
        await b.start_message(["timeout_before", "gate"], lambda: b.in_pause)
    elif row == "message_sent":
        await b.line9()
        tools.caller_turn_started()
        await b.confirm()
    elif row == "message_not_left":
        b.site.escalate_plan = ["timeout_before", "timeout_before"]
        await b.line9()
        tools.caller_turn_started()
        await b.confirm()
    else:
        raise AssertionError(f"no builder for {row}")


_ANSWERS: Final = {
    "good": "commit",
    "refused": "refuse",
    "unknown": "timeout_before",
    "500": "store_then_500",
}


async def _apply(b: Built, row: str, inp: str) -> str | None:
    """Apply one input; the text of its result, if it has one."""
    tools = b.tools
    if inp == "Offer":
        return tools.offer(callback_committed=True, unanswered=False)
    if inp == "P_good":
        return await tools.propose_callback_details(NAME, NUMBER)
    if inp == "P_new":
        return await tools.propose_callback_details(A, None)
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
    elif inp in STOPS:
        tools.stop(STOPS[inp])
    elif inp == "Recovered":
        tools.recovered()
    elif inp == "TimeLimit":
        b.clock.advance(LIMIT_TOTAL_S + BACKSTOP_S + 1)
    elif inp.startswith(("Save_", "Msg_")):
        kind, how = inp.split("_")
        wanted = "save" if kind == "Save" else "message"
        if ROWS[row].pending != wanted:
            return None  # no such request is on its way: nothing happens
        task = b.pending
        assert task is not None
        if how == "late":
            if b.pause:
                await asyncio.sleep(LATE_BUDGET_S + 0.05)  # the bound passes in the pause
                b.gate.set()
            return await b.release() if task.done() else await _late(b, task)
        plan = b.site.plan if kind == "Save" else b.site.escalate_plan
        if how == "unknown":
            plan.append("timeout_before")  # the retry, if one leaves, gets no answer either
        if kind == "Save":
            b.site.answer = _ANSWERS[how]
        else:
            b.site.escalate_answer = _ANSWERS[how]
        return await b.release()
    return None


async def _late(b: Built, task: asyncio.Task[str]) -> str:
    """The bound passes with no answer; the answer then arrives and changes nothing."""
    result = await task
    await b.release()
    return result


def _label(text: str | None) -> str | None:
    if text is None:
        return None
    lines = {
        "L1": cd.LINE_1,
        "L2": cd.LINE_2,
        "L6": cd.LINE_6,
        "L7": cd.LINE_7,
        "L8a": cd.LINE_8A,
        "L8b": cd.LINE_8B,
        "L9": cd.LINE_9,
        "L10": cd.LINE_10,
        "L11": cd.LINE_11,
    }
    if text == cd.LINE_5:
        return "L5"
    for label, line in lines.items():
        if text == f"{line} {cd.NO_PROMISE}":
            return label
    if text == ct.READ_BACK_INSTRUCTION:
        return "read_back"
    if text == ct.NUMBER_HELD_INSTRUCTION:
        return "ask_name"
    if "Do not ask the caller" in text and "both values" in text:
        return "resend"
    if "not usable" in text:
        return "again_unchanged" if "unchanged" in text else "again"
    if "both values as text" in text:
        return "as_text"
    if "as text" in text:
        return "as_text_first"  # the other value was never given: it is not asked for
    if text == cd.NO_PROMISE:
        return "no_promise"
    return text


def _reply(result: str | None) -> tuple[str, str | None]:
    if result is None:
        return "-", None
    data = parsed(result)
    status = data["status"]
    for field in ("reason", "which"):
        if field in data:
            status = f"{status}:{data[field]}"
    return status, _label(data.get("instruction"))


def _held(tools: ct.CallbackTools) -> tuple[str | None, str | None]:
    name, number = tools.collection.held()
    return (
        None if name is None else name.reveal(),
        None if number is None else number.reveal(),
    )


async def _yes(tools: ct.CallbackTools) -> str:
    tools.caller_turn_started()
    return _reply(await tools.confirm_callback_details())[0]


def _built(row: str, inp: str) -> Built:
    return Built(
        pause=ROWS[row].pause,
        budget_s=LATE_BUDGET_S if inp == "Save_late" else 8.0,
        message_budget_s=LATE_BUDGET_S if inp == "Msg_late" else 8.0,
    )


async def _observe(row: str, inp: str) -> Exp:
    b = _built(row, inp)
    await _build(row, b)
    reply, line = _reply(await _apply(b, row, inp))
    held = _held(b.tools)
    window = (b.window.is_open, b.window.end)
    released = await b.release()
    later = None
    if released is not None:
        later = _reply(released)
    sends = (b.saves(), b.messages())
    after = (b.window.is_open, b.window.end)
    said = tuple(str(_label(text)) for text in b.said)
    yes_after = await _yes(b.tools)

    # the confirm probe runs on a second copy, while a pending request is still pending
    probe = _built(row, inp)
    await _build(row, probe)
    await _apply(probe, row, inp)
    confirm = await _yes(probe.tools)
    await probe.release()

    return Exp(
        held=held,
        confirm=confirm,
        sends=sends,
        window=window,
        after=after,
        later=later,
        said=said,
        yes_after=yes_after,
        reply=reply,
        line=line,
    )


def _expected(row: str, inp: str) -> Exp:
    spec = ROWS[row]
    changes = spec.cells.get(inp, {})
    if inp == "P_type" and row in NOTHING_GIVEN:
        changes = {**changes, "line": "as_text_first"}
    exp = replace(spec.base, **changes)
    if exp.after is None:
        exp = replace(exp, after=exp.window)
    if exp.yes_after is None:
        exp = replace(exp, yes_after=exp.confirm)
    return exp


@pytest.mark.parametrize("row", list(ROWS))
@pytest.mark.parametrize("inp", INPUTS)
async def test_every_state_against_every_input(row: str, inp: str) -> None:
    assert await _observe(row, inp) == _expected(row, inp), f"{row} x {inp}"
