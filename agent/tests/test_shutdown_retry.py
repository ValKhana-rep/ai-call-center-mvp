"""The second try (R2b PR 2b-2, ruling 1): a write that failed in the shutdown is tried once more,
after every other write and the room deletion, and before the session is ended (after it the
client refuses every write)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from receptionist.config import ApiCredential
from tests.contract_fake import FakeSite
from tests.session_support import open_call
from tests.test_call_log import END_LOG, requests_to, settle_tasks, writer_for
from tests.test_shutdown_order import Parts
from tests.virtual_time import event_loop_policy  # noqa: F401


class Flaky(Parts):
    """The steps in ``failing`` raise at their first ``times`` tries."""

    def __init__(self, *failing: str, times: int = 1, hung: tuple[str, ...] = ()) -> None:
        super().__init__(hung)
        self._left = dict.fromkeys(failing, times)

    async def run(self, step: str) -> None:
        await super().run(step)
        if self._left.get(step):
            self._left[step] -= 1
            raise OSError("synthetic")


def _with_room(parts: Parts) -> Any:
    async def delete_room() -> None:
        await parts.run("room")

    async def late() -> None:
        return None

    ports = SimpleNamespace(delete_room=delete_room, settle_late_tries=late)
    return parts.shutdown(ports=ports)


@pytest.mark.virtual_time
async def test_a_failed_write_is_tried_again_after_the_room_and_before_the_end() -> None:
    parts = Flaky("flush")
    await _with_room(parts)()
    assert parts.steps[2:-2] == [
        "transcript",
        "call_log",
        "flush",
        "room",
        "flush",
        "end_session",
    ]


@pytest.mark.virtual_time
async def test_a_write_that_fails_twice_is_not_tried_a_third_time() -> None:
    parts = Flaky("flush", times=5)
    await _with_room(parts)()
    assert parts.steps.count("flush") == 2 and parts.steps.count("end_session") == 1


@pytest.mark.virtual_time
async def test_without_a_failure_nothing_is_repeated_and_the_order_stays() -> None:
    parts = Flaky()
    await _with_room(parts)()
    assert parts.steps[4:7] == ["flush", "end_session", "room"]


@pytest.mark.virtual_time
async def test_a_hung_second_try_holds_up_no_other_and_the_end_still_comes() -> None:
    parts = Flaky("flush", "transcript", hung=("flush",))
    async with asyncio.timeout(60):
        await _with_room(parts)()
    assert parts.steps.count("transcript") == 2
    assert parts.steps[-3] == "end_session"


async def test_an_unconfirmed_call_log_end_stays_pending_for_the_second_try(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        site.fail_after.append(httpx2.ReadTimeout("synthetic"))  # landed, the reply lost
        assert await writer.end_at_shutdown(disconnected=False, again=True) is True
        assert writer.state == "pending"
        assert await writer.end_at_shutdown(disconnected=False) is False
        assert writer.state == "ended"
    first, second = requests_to(site, END_LOG)
    assert first.params == second.params
    assert first.headers["idempotency-key"] == second.headers["idempotency-key"]
