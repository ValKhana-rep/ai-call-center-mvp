"""A LiveKit server API on a local socket, for tests of the real ``LiveKitAPI`` client: it can
accept a request and never answer, answer late, or fail once. Synthetic data only."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import aiohttp
from livekit import api, rtc


class SocketServer:
    """``plan[method]`` is a list of behaviours taken one per request: "stall" (accept, never
    answer), "fail" (HTTP 500),
    "missing" (not found), "ok", or a number (answer after that many seconds). The last one
    stays for every further request; a method with no plan is answered at once."""

    def __init__(self) -> None:
        self.plan: dict[str, list[Any]] = {}
        self.requests: list[tuple[str, bytes]] = []
        self.cancelled: list[str] = []  # requests the client gave up before an answer
        self._down_until = 0.0
        self._down_only: str | None = None
        self._server: asyncio.Server | None = None
        self.port = 0
        self._writers: set[asyncio.StreamWriter] = set()

    def methods(self) -> list[str]:
        return [method for method, _ in self.requests]

    def down(self, seconds: float, only: str | None = None) -> None:
        """Every request (of ``only``, when given) is answered with an error for ``seconds``."""
        self._down_only = only
        self._down_until = asyncio.get_running_loop().time() + seconds

    async def __aenter__(self) -> SocketServer:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = port = self._server.sockets[0].getsockname()[1]
        # The job's shared session allows 300 s: the limits under test are the adapter's.
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300))
        self.api = api.LiveKitAPI(
            f"http://127.0.0.1:{port}", "devkey", "synthetic-" * 4, session=self._session
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._session.close()
        assert self._server is not None
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                lines = head.decode("latin-1").split("\r\n")
                method = lines[0].split(" ")[1].rsplit("/", 1)[-1]
                length = next(
                    (
                        int(line.split(":", 1)[1])
                        for line in lines
                        if line.lower().startswith("content-length:")
                    ),
                    0,
                )
                self.requests.append((method, await reader.readexactly(length)))
                plan = self.plan.get(method, [])
                how = (plan.pop(0) if len(plan) > 1 else plan[0]) if plan else "ok"
                down = self._down_only in (None, method)
                if down and asyncio.get_running_loop().time() < self._down_until:
                    how = "fail"
                if how == "stall":
                    await reader.read()  # until the client gives up
                    self.cancelled.append(method)
                    return
                if isinstance(how, float):
                    await asyncio.sleep(how)
                status, body = "200 OK", b""
                if how == "missing":
                    status, body = "404 Not Found", b'{"code":"not_found","msg":"x"}'
                if how == "fail":
                    status, body = "500 Internal Server Error", b'{"code":"internal","msg":"x"}'
                reply = f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                writer.write(f"{reply}Content-Length: {len(body)}\r\n\r\n".encode() + body)
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            return
        finally:
            self._writers.discard(writer)
            writer.close()


class SocketRoom:
    """The worker's room as the adapter reads it: nobody publishes unless a test says so."""

    def __init__(self) -> None:
        self.remote_participants: dict[str, Any] = {}
        self.local_participant: Any = SimpleNamespace(track_publications={})

    def publish_audio(self, identity: str) -> None:
        publication = SimpleNamespace(
            sid=f"TR_{identity}",
            kind=rtc.TrackKind.KIND_AUDIO,
            source=rtc.TrackSource.SOURCE_MICROPHONE,
            subscribed=True,
            muted=False,
            track=object(),
        )
        self.remote_participants[identity] = SimpleNamespace(
            identity=identity, track_publications={publication.sid: publication}
        )
