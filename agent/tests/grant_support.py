"""The real supervisor over the real adapter and ``LiveKitAPI`` on a local socket, for the tests
of a microphone grant that does not get its answer in time."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from livekit.protocol.room import UpdateParticipantRequest

from receptionist import call_contract as cc
from receptionist import room_adapter
from receptionist.call_state import CallStateSettings
from receptionist.room_adapter import LiveKitSupervisorPorts
from receptionist.supervisor import CallSupervisor
from tests.livekit_socket import SocketRoom, SocketServer

STAFF = "staff-1"
GUEST = "guest-1"
CALL_KEY = "call-" + "0" * 30
SHORT = 0.3
_CONNECT = socket.socket.connect  # before the network guard patches it


@pytest.fixture
def short_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "REVOKE_LIMIT_S",
        "GRANT_LIMIT_S",
        "REMOVE_LIMIT_S",
        "METADATA_LIMIT_S",
        "UNPUBLISH_LIMIT_S",
        "DELETE_LIMIT_S",
    ):
        monkeypatch.setattr(room_adapter, name, SHORT)


@pytest.fixture
async def server(monkeypatch: pytest.MonkeyPatch, _no_network: None) -> AsyncIterator[SocketServer]:
    """The guard stays for every address but this test's own server on the loopback."""
    async with SocketServer() as running:
        guarded = socket.socket.connect

        def connect(self: socket.socket, address: Any) -> None:
            own = address == ("127.0.0.1", running.port)
            (_CONNECT if own else guarded)(self, address)

        monkeypatch.setattr(socket.socket, "connect", connect)
        yield running


async def until(true: Callable[[], Any], timeout_s: float = 5.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not true():
            await asyncio.sleep(0.01)


def grants(server: SocketServer) -> list[bool]:
    """``can_publish`` of every permission update the server received, in order."""
    return [
        UpdateParticipantRequest.FromString(body).permission.can_publish
        for method, body in server.requests
        if method == "UpdateParticipant"
    ]


async def past_the_hold_limit(sup: CallSupervisor) -> None:
    """The clock moves past ``initial_hold_max``: T31 or T47 run now, then the call goes on."""
    ports: Any = sup._ports
    now, ahead = ports.now_ms, sup.machine.settings.initial_hold_max_ms
    ports.now_ms = lambda: now() + ahead
    await sup.submit(None)


@pytest.fixture
def quick_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """A release that waits is looked at every 50 ms."""
    monkeypatch.setattr("receptionist.supervisor.RELEASE_RETRY_PAUSE_S", 0.05)


class _Session:
    def __init__(self, log: list[str]) -> None:
        self._log = log

    def silence(self) -> None:
        return None

    async def aclose(self) -> None:
        self._log.append("session.close")


class Call:
    """One call of the real supervisor; ``log`` records the AI's audio effects."""

    def __init__(self, server: SocketServer, **settings: int) -> None:
        self.log: list[str] = []
        self.audits: list[str] = []
        self.room = SocketRoom()

        async def start_session() -> _Session:
            self.log.append("ai.session_start")
            return _Session(self.log)

        async def record(name: str) -> None:
            self.log.append(name.partition(":")[0])

        self.ports = LiveKitSupervisorPorts(
            server.api,
            "room-1",
            self.room,  # type: ignore[arg-type]
            start_session=start_session,
            effects={"ai.release_hold": record, "ai.say": record},
            audit=self.audits.append,
        )
        self.sup = CallSupervisor(
            self.ports,
            call_key=CALL_KEY,
            guest_identity=GUEST,
            settings=CallStateSettings.from_mapping(settings),
        )

    @property
    def state(self) -> str:
        return self.sup.machine.state

    async def connecting(self) -> None:
        """The AI is live and says that it connects the guest."""
        await self.sup.guest_joined(GUEST, "g1")
        await self.sup.escalate(live=True, recipients=1)

    async def escalated(self) -> None:
        await self.connecting()
        await self.sup.submit(self.sup.event(cc.EVENT_AI_LINE_DONE))

    async def transferred(self) -> None:
        await self.escalated()
        await self.sup.staff_token_request(STAFF)
        await self.sup.staff_joined(STAFF, "s1")
        await until(lambda: self.sup.machine.ctx.floor == cc.FLOOR_STAFF)
        await self.sup.submit(self.sup.event(cc.EVENT_ADMISSION_COMPLETED))
        assert self.state == cc.STATE_TRANSFERRED

    async def past_the_hold_limit(self) -> None:
        await past_the_hold_limit(self.sup)

    async def close(self) -> None:
        await self.sup.aclose()
        await self.ports.settle_late_tries(0.1)
