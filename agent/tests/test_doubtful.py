"""Two points of 2a (R2b PR 2b-2): a person once in doubt is no longer after an answered removal
or a confirmed grant; and ``staff_silent`` takes an answered revoke only while the room's list is
not to be trusted."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from receptionist.floor import permission_for
from receptionist.room_adapter import LiveKitSupervisorPorts
from tests.test_supervisor import STAFF, FakePorts, _connected, _supervisor, _transferred


async def test_an_answered_removal_ends_the_doubt() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    sup._doubtful.add(STAFF)
    sup._unshown.add(STAFF)
    assert await sup._staff_shown_silent()
    assert STAFF not in sup._doubtful
    sup._doubtful.add(STAFF)
    await sup.unknown_participant(STAFF)
    assert STAFF not in sup._doubtful
    await sup.aclose()


async def test_a_confirmed_grant_ends_the_doubt() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    sup._doubtful.add(STAFF)
    await _transferred(sup, ports)
    assert STAFF not in sup._doubtful
    await sup.aclose()


async def test_an_answered_revoke_does_not_silence_a_listed_live_person_while_connected() -> None:
    live: Any = SimpleNamespace(
        kind=1, source=2, subscribed=True, muted=False, track=object(), sid="TR"
    )
    person = SimpleNamespace(identity=STAFF, kind=0, track_publications={"TR": live})
    room = SimpleNamespace(remote_participants={STAFF: person}, connection_state=1)
    ports = LiveKitSupervisorPorts(
        SimpleNamespace(),  # type: ignore[arg-type]
        "call-synthetic",
        room,  # type: ignore[arg-type]
        start_session=None,  # type: ignore[arg-type]
        effects={},
    )
    ports.floor._sent[STAFF] = permission_for("staff", publishing=False)
    assert not ports.floor.staff_silent(STAFF)
    room.connection_state = 2  # reconnecting: the list is a cache
    assert ports.floor.staff_silent(STAFF)
