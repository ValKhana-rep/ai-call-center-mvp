"""After the AI session closes, the SDK drops its RoomIO (``session.room_io`` then raises).

The caller's page keeps polling ``receptionist.state`` until it is told the call ended; each poll
used to raise ``RuntimeError`` inside the caller identity check and was logged as an error
(``receptionist.state failed (RuntimeError)``) for the rest of the call's teardown.
"""

from __future__ import annotations

from receptionist.agent import linked_identity_of as production_linked_identity_of
from receptionist.caller_channel import pin_first_identity


class _ClosedSession:
    """What the SDK's AgentSession looks like once it has closed (``_room_io`` set to None)."""

    @property
    def room_io(self) -> object:
        raise RuntimeError("Cannot access room_io: the AgentSession was not started with a room.")


def test_a_closed_session_links_no_caller_and_raises_nothing() -> None:
    assert production_linked_identity_of(_ClosedSession())() is None


def test_a_pinned_or_unpinned_caller_answers_none_after_close_without_an_error() -> None:
    unpinned = pin_first_identity(production_linked_identity_of(_ClosedSession()))
    assert unpinned() is None  # never linked: nobody is the caller, nothing is raised
    assert unpinned() is None
