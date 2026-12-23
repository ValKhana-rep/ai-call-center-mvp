"""The pinned SDK's own job runner around a fake room. The job process (``_JobProc``), the
``JobContext``, the room listeners the runner registers and the whole shutdown, the shutdown
callbacks included, are the SDK's code. Only the room, the server API and the link to the parent
process are fakes, so no LiveKit server or network is used."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from livekit import rtc
from livekit.agents import JobContext, JobExecutorType, JobProcess
from livekit.agents.ipc import job_proc_lazy_main
from livekit.agents.ipc.proto import StartJobRequest
from livekit.agents.job import JobAcceptArguments, RunningJobInfo
from livekit.protocol import agent as agent_proto
from livekit.protocol import models


class JobRoom(rtc.EventEmitter[str]):
    """``rtc.Room`` as far as the job runner and the entrypoint use it. Events go through the
    SDK's own ``EventEmitter``, so a listener is registered and called as on a real room."""

    def __init__(self) -> None:
        super().__init__()
        self._info = SimpleNamespace(name="")  # the runner writes the room name here
        self.remote_participants: dict[str, Any] = {}
        self.local_participant = MagicMock(identity="agent-local", sid="PA_local")
        self.local_participant.track_publications = {}
        self.connection_state = rtc.ConnectionState.CONN_DISCONNECTED
        self.connects = 0

    @property
    def name(self) -> str:
        return str(self._info.name)

    async def connect(self, url: str, token: str, options: Any = None) -> None:
        self.connects += 1
        self.connection_state = rtc.ConnectionState.CONN_CONNECTED

    def isconnected(self) -> bool:
        return bool(self.connection_state == rtc.ConnectionState.CONN_CONNECTED)

    async def disconnect(self, *, reason: Any = None) -> None:
        if self.isconnected():
            self.lose(rtc.DisconnectReason.CLIENT_INITIATED if reason is None else reason)

    def lose(self, reason: Any = rtc.DisconnectReason.SIGNAL_CLOSE) -> None:
        """The room connection ends: ``disconnected``, as ``rtc.Room`` emits it."""
        self.connection_state = rtc.ConnectionState.CONN_DISCONNECTED
        self.emit("disconnected", reason)


class RealJob:
    """One job run by the SDK's ``_JobProc``, from ``StartJobRequest`` to the exit."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        entrypoint: Callable[[JobContext], Awaitable[None]],
        room_name: str,
    ) -> None:
        self.room = JobRoom()
        self.api = SimpleNamespace(room=AsyncMock())
        self.errors: list[BaseException] = []

        async def run(ctx: JobContext) -> None:
            ctx.__dict__["api"] = self.api  # the cached property: no real server API
            try:
                await entrypoint(ctx)
            except Exception as exc:
                self.errors.append(exc)
                raise

        monkeypatch.setattr(rtc, "Room", lambda: self.room)  # the runner makes its own room
        self.proc = job_proc_lazy_main._JobProc(
            lambda _proc: None,
            run,
            None,
            session_end_timeout=5.0,
            executor_type=JobExecutorType.THREAD,
        )
        self.proc._client = AsyncMock()
        self.proc._inf_client = MagicMock()
        self.proc._job_proc = JobProcess(
            executor_type=JobExecutorType.THREAD, user_arguments=None, http_proxy=None
        )
        self._request = StartJobRequest()
        self._request.running_job = RunningJobInfo(
            accept_arguments=JobAcceptArguments(name="", identity="agent-local", metadata=""),
            job=agent_proto.Job(id="AJ_synthetic", room=models.Room(name=room_name)),
            url="ws://livekit.invalid",
            token="synthetic",
            worker_id="W_synthetic",
            fake_job=False,
        )

    def start(self) -> None:
        self.proc._shutdown_fut = asyncio.get_running_loop().create_future()
        self.proc._exit_proc_flag = asyncio.Event()
        self.proc._start_job(self._request)

    @property
    def ctx(self) -> JobContext:
        return self.proc._job_ctx

    async def finished(self, timeout: float = 10.0) -> None:
        assert self.proc._job_task is not None
        await asyncio.wait_for(asyncio.shield(self.proc._job_task), timeout)

    def cut_entrypoint_wait(self, monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
        """The runner gives a still running entrypoint 15 s before it cancels it: shorten only
        that wait, so a shutdown during a live call runs in test time."""

        async def wait_for(awaitable: Any, timeout: float | None) -> Any:
            return await asyncio.wait_for(awaitable, seconds if timeout == 15 else timeout)

        shim = SimpleNamespace(**{n: getattr(asyncio, n) for n in asyncio.__all__})
        shim.wait_for = wait_for
        monkeypatch.setattr(job_proc_lazy_main, "asyncio", shim)
