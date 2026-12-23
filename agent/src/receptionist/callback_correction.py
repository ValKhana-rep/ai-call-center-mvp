"""S1-4c G2: line 9, the correction after a committed save, and whether its one message may be sent.

Pure, and a part that can be removed as a whole: this module, ``callback_message`` (the send) and
the calls to them in ``callback_details`` and ``callback_tools``.

The rules:

- Line 9 is offered only after a committed save, when the caller then gives a different value. At
  most one message per call; a declined offer is not made again.
- A yes counts only for a question that THIS session has asked, and only in a caller turn that
  started after it was asked. So the question is tied to the session number and the turn count; an
  offer of a replaced session counts as none, and the new session may ask again.
- After a stop of any kind there is no line 9 and no message any more in this call.
- A correction made while the save was on its way gives line 9 with the saved result only when the
  save, the correction and the answer all belong to the same session.
"""

from __future__ import annotations

from typing import Final

# Line 9: the caller corrects a value after a committed save. Once per call; never line 8.
LINE_9: Final = (
    "I'm sorry, I can't change what I've already noted. I can leave the team a message that it "
    "needs correcting, but then I can't promise a call back. Shall I do that?"
)
# The message lines (agreed in the build; the wording is new and goes to the owner with line 9).
LINE_10: Final = "Thank you. I have left the team a message that the details need correcting."
LINE_11: Final = "I'm sorry, I can't be sure that message reached the team."


class CorrectionOffer:
    """One per call. ``session`` is the number of the current AI session, ``starts`` the number of
    caller turns started so far."""

    def __init__(self) -> None:
        # "none", "offered", "declined", "sending", "done"
        self._post = "none"
        self._asked: tuple[int, int] = (0, 0)  # (session, turn count) of the last line 9
        self._corrected_in: int | None = None  # the session that corrected during the save
        self._stopped = False

    @property
    def untouched(self) -> bool:
        """No line 9 was asked and no stop came: the saved answer may still be repeated."""
        return self._post == "none" and not self._stopped

    def begin_save(self) -> None:
        self._corrected_in = None

    def note_correction(self, session: int) -> None:
        """A different value was given while the save is on its way."""
        self._corrected_in = session

    def ask(self, session: int, starts: int) -> bool:
        """True when line 9 is to be said now."""
        stale = self._post == "offered" and self._asked[0] != session
        if self._stopped or not (self._post == "none" or stale):
            return False
        self._post = "offered"
        self._asked = (session, starts)
        return True

    def after_commit(self, *, send_session: int, session: int, starts: int) -> bool:
        """True when the committed result is to be line 9 ALONE (corrected during the save)."""
        if self._corrected_in != session or send_session != session:
            return False
        return self.ask(session, starts)

    def _no_question(self, session: int) -> str | None:
        if self._post == "none" or (self._post == "offered" and self._asked[0] != session):
            return "no_offer"
        if self._post != "offered" or self._stopped:
            return "message_done"
        return None

    def confirm(self, session: int, starts: int) -> str | None:
        """A yes to line 9: None when the one message may be sent now, else the fixed reason."""
        refused = self._no_question(session)
        if refused is None and starts == self._asked[1]:
            refused = "same_turn"
        if refused is None:
            self._post = "sending"
        return refused

    def decline(self, session: int) -> str | None:
        refused = self._no_question(session)
        if refused is None:
            self._post = "declined"
        return refused

    @property
    def sending(self) -> bool:
        return self._post == "sending"

    def done(self) -> None:
        self._post = "done"

    def stop(self) -> None:
        self._stopped = True
