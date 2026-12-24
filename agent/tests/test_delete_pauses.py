"""The room deletion's pauses (P-426): the tries after the first wait 1 s and then 2 s, each only
while the room is not known to be deleted. The pauses sit in the late tries alone; the call's own
try is not delayed. Virtual time, so the spacing is exact and no case waits in real time."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest

from receptionist import room_adapter
from receptionist.room_adapter import LiveKitSupervisorPorts
from tests.virtual_time import event_loop_policy  # noqa: F401

pytestmark = pytest.mark.virtual_time


class RoomApi:
    """The room server's DeleteRoom: each call answers the next item of ``plan`` ("fail" raises,
    anything else succeeds). ``log`` receives "delete" at each call, when given."""

    def __init__(self, plan: list[str], log: list[str] | None = None) -> None:
        self.plan = list(plan)
        self.log = log
        self.times: list[float] = []
        self.room = SimpleNamespace(delete_room=self.delete_room)

    async def delete_room(self, _request: Any) -> None:
        self.times.append(asyncio.get_running_loop().time())
        if self.log is not None:
            self.log.append("delete")
        if self.plan and self.plan.pop(0) == "fail":
            raise RuntimeError("room server down")


def ports_over(api: RoomApi) -> LiveKitSupervisorPorts:
    async def no_session() -> Any:
        raise AssertionError("no AI session in these tests")

    return LiveKitSupervisorPorts(
        cast(Any, SimpleNamespace(room=api.room)),
        "room-1",
        cast(Any, SimpleNamespace()),
        start_session=no_session,
    )


def test_the_pauses_are_one_and_two_seconds_between_three_tries() -> None:
    assert room_adapter.DELETE_PAUSES_S == (1.0, 2.0)
    assert 1 + len(room_adapter.DELETE_PAUSES_S) == room_adapter.DELETE_TRIES


async def test_three_failed_tries_are_spaced_one_and_two_seconds() -> None:
    api = RoomApi(["fail", "fail", "fail"])
    ports = ports_over(api)
    start = asyncio.get_running_loop().time()
    with pytest.raises(RuntimeError):
        await ports.delete_room()
    await ports.settle_late_tries(10)
    assert api.times == pytest.approx([start, start + 1.0, start + 3.0])
    assert len(api.times) == room_adapter.DELETE_TRIES


async def test_a_try_that_succeeds_ends_the_tries() -> None:
    api = RoomApi(["fail", "ok"])
    ports = ports_over(api)
    with pytest.raises(RuntimeError):
        await ports.delete_room()
    await ports.settle_late_tries(10)
    assert len(api.times) == 2
    await ports.delete_room()  # deleted: nothing more is sent
    assert len(api.times) == 2


async def test_a_room_deleted_during_a_pause_gets_no_further_try() -> None:
    api = RoomApi(["fail", "ok"])
    ports = ports_over(api)
    with pytest.raises(RuntimeError):
        await ports.delete_room()
    # Another step deletes the room while the pause runs.
    asyncio.get_running_loop().call_later(0.5, setattr, ports, "_room_deleted", True)
    await ports.settle_late_tries(10)
    assert len(api.times) == 1


async def test_delete_room_does_not_wait_for_a_pause() -> None:
    api = RoomApi(["fail", "ok"])
    ports = ports_over(api)
    start = asyncio.get_running_loop().time()
    with pytest.raises(RuntimeError):
        await ports.delete_room()
    assert asyncio.get_running_loop().time() == start
    assert len(api.times) == 1
    await ports.settle_late_tries(10)


async def test_a_pause_still_running_when_the_shutdown_stops_waiting_is_cancelled() -> None:
    api = RoomApi(["fail", "ok"])
    ports = ports_over(api)
    with pytest.raises(RuntimeError):
        await ports.delete_room()
    await ports.settle_late_tries(0.5)  # the 1 s pause is still running here
    assert ports._delete_late is not None and ports._delete_late.cancelled()
    await asyncio.sleep(5)
    assert len(api.times) == 1  # no further try after the cancel


def test_the_shutdown_waits_for_both_pauses_and_both_late_tries() -> None:
    needed = sum(room_adapter.DELETE_PAUSES_S) + (
        len(room_adapter.DELETE_PAUSES_S) * room_adapter.DELETE_LIMIT_S
    )
    assert needed == room_adapter.LATE_TRIES_SETTLE_S == 13.0


async def test_a_slow_second_try_leaves_the_shutdown_time_for_the_third() -> None:
    """The first try fails at once, the second after 4.9 s, and the third succeeds after 0.3 s."""

    class SlowApi(RoomApi):
        waits = (0.0, 4.9, 0.3)

        async def delete_room(self, request: Any) -> None:
            await asyncio.sleep(self.waits[len(self.times)])
            await super().delete_room(request)

    api = SlowApi(["fail", "fail", "ok"])
    ports = ports_over(api)
    with pytest.raises(RuntimeError):
        await ports.delete_room()
    await ports.settle_late_tries()  # the shutdown's own limit
    assert len(api.times) == 3 and ports._room_deleted
