"""PR #30 review round 8: a send needs a full hold of continuous presence. A departure seen while a
completion is pending ends that cycle's sends ("unconfirmed"); a person who is live again gets a
fresh hold and a new cycle (same key). Hermetic: the contract fake plays the server, a fake room
plays LiveKit. Synthetic data only."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any, cast

import httpx2
from livekit import rtc

from receptionist.config import ApiCredential
from receptionist.handoff import MAX_COMPLETION_CYCLES, STATUS_INSTRUCTIONS
from receptionist.session_runtime import HANDOFF_DIVERGENCE_TEXT, HANDOFF_UNCONFIRMED_TEXT
from tests.contract_fake import FakeSite
from tests.handoff_support import END_LOG, STAFF_USER, Harness, handoff_call, live_mic
from tests.test_handoff import done, ready
from tests.test_review_round7 import connection, logged_summary, shutdown_sequence

LOST = "synthetic: connection refused"
FRESH_HOLD = 0.4  # the hold of these tests: long against the retry delay and the test slack
RETRY = 0.15
SLACK = 0.02


class SendLog:
    """Records every ``handoff.complete`` send (with its time) and can hold the first one."""

    def __init__(self, inner: Any, *, gate_first: bool = False) -> None:
        self._inner = inner
        self.times: list[float] = []
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        if not gate_first:
            self.gate.set()

    async def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        if method.endswith("handoff.complete"):
            self.times.append(time.monotonic())
            self.entered.set()
            await self.gate.wait()
        return await self._inner.call(method, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


async def armed(h: Harness, site: FakeSite, *, gate_first: bool = False) -> SendLog:
    """A presented grant, a hold of ``FRESH_HOLD`` and a wire log (the staff member not yet in)."""
    h.handoff._hold = FRESH_HOLD
    wire = SendLog(h.call.trusted, gate_first=gate_first)
    h.handoff._trusted = cast(Any, wire)
    _ticket, token = await ready(h, site)
    assert await h.handoff.present(token) is not None
    return wire


def leave_and_rejoin(h: Harness) -> float:
    """The staff member drops and comes back with a live microphone in one step; returns the
    time of the rejoin."""
    h.room.leave(STAFF_USER)
    rejoined = time.monotonic()
    h.room.join(STAFF_USER, live_mic())
    return rejoined


# --- FIX A: a send needs a full hold of continuous presence ------------------------------------


async def test_1_a_rejoin_during_the_retry_sleep_waits_for_a_fresh_full_hold(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=RETRY) as h:
        wire = await armed(h, site)
        site.fail_before.append(httpx2.ConnectError(LOST))  # attempt 0 never reaches the server
        h.room.join(STAFF_USER, live_mic())
        await until(lambda: len(wire.times) == 1)
        await asyncio.sleep(0.05)  # inside the retry sleep
        rejoined = leave_and_rejoin(h)
        assert h.holds == [True, False, True]
        await asyncio.sleep(0.25)  # past the old retry time, short of a fresh hold
        assert len(wire.times) == 1 and not h.handoff.transferred
        assert h.holds == [True, False, True] and h.notes == []  # held throughout, no status told
        await done(h)
        assert len(wire.times) == 2 and site.transfers == 1
        assert wire.times[1] - rejoined >= FRESH_HOLD - SLACK
        assert h.holds == [True, False, True] and h.notes == []  # never released: the AI closes
        assert h.transfers == ["transferred"]


async def test_2_a_staff_member_who_does_not_return_ends_the_cycle_at_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=1.0) as h:
        wire = await armed(h, site)
        site.fail_before.append(httpx2.ConnectError(LOST))
        h.room.join(STAFF_USER, live_mic())
        await until(lambda: len(wire.times) == 1)
        h.room.leave(STAFF_USER)
        await asyncio.sleep(0.2)  # a fifth of the retry delay: the sleep ended when they left
        assert h.notes == [STATUS_INSTRUCTIONS["unconfirmed"]]
        assert h.holds == [True, False]  # the AI has the caller
        await asyncio.sleep(1.2)  # past the retry delay: nothing is sent
        assert len(wire.times) == 1 and site.transfers == 0 and not h.handoff.transferred
        await shutdown_sequence(h)
        assert HANDOFF_UNCONFIRMED_TEXT in logged_summary(site)


async def test_3_a_rejoin_while_the_attempt_is_in_flight_does_not_retry_at_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=RETRY) as h:
        wire = await armed(h, site, gate_first=True)
        site.fail_before.append(httpx2.ConnectError(LOST))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.wait_for(wire.entered.wait(), 3)
        leave_and_rejoin(h)  # the request is still in flight: it is not cancelled
        assert h.holds == [True, False, True]
        released = time.monotonic()
        wire.gate.set()  # the reply: a retryable failure
        await asyncio.sleep(0.25)  # past the retry delay, short of a fresh hold
        assert len(wire.times) == 1 and not h.handoff.transferred
        assert h.holds == [True, False, True] and h.notes == []
        await done(h)
        assert len(wire.times) == 2 and site.transfers == 1
        assert wire.times[1] - released >= FRESH_HOLD - SLACK
        assert h.notes == [] and h.holds == [True, False, True]


async def test_4_a_committed_reply_after_a_departure_is_still_a_divergence(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=RETRY) as h:
        wire = await armed(h, site, gate_first=True)
        h.room.join(STAFF_USER, live_mic())
        await asyncio.wait_for(wire.entered.wait(), 3)
        h.room.leave(STAFF_USER)
        wire.gate.set()  # the server commits
        await h.settle(0.3)
        assert site.transfers == 1 and len(wire.times) == 1  # sent once, never again
        assert not h.handoff.transferred and h.transfers == []
        assert h.notes == [STATUS_INSTRUCTIONS["diverged"]]
        assert h.holds == [True, False] and h.removed == [STAFF_USER]
        assert HANDOFF_DIVERGENCE_TEXT in h.call.runtime.evidence.summary(
            "escalated", disconnected=False
        )


async def test_4_a_committed_reply_with_the_person_live_again_is_a_transfer(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=RETRY) as h:
        wire = await armed(h, site, gate_first=True)
        h.room.join(STAFF_USER, live_mic())
        await asyncio.wait_for(wire.entered.wait(), 3)
        leave_and_rejoin(h)
        wire.gate.set()
        await done(h)
        assert h.handoff.transferred and len(wire.times) == 1 and site.transfers == 1
        assert h.notes == [] and h.holds == [True, False, True]


async def test_5_a_plain_retry_with_the_person_present_throughout_still_retries(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=RETRY) as h:
        wire = await armed(h, site)
        h.handoff._hold = 0.05
        site.fail_before.append(httpx2.ConnectError(LOST))
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        assert len(wire.times) == 2 and site.transfers == 1
        assert RETRY - SLACK <= wire.times[1] - wire.times[0] < RETRY + 0.3
        assert h.holds == [True] and h.notes == []


async def test_6_a_mute_during_the_retry_sleep_does_not_interrupt(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=0.3) as h:
        wire = await armed(h, site)
        h.handoff._hold = 0.05
        site.fail_before.append(httpx2.ConnectError(LOST))
        publication = live_mic()
        h.room.join(STAFF_USER, publication)
        await until(lambda: len(wire.times) == 1)
        publication.muted = True
        h.room.touch("track_muted")
        publication.muted = False
        h.room.touch("track_unmuted")
        assert not h.handoff._interrupted.is_set() and h.holds == [True]
        await done(h)  # the retry sleep ran its course and the retry committed
        assert len(wire.times) == 2 and 0.25 <= wire.times[1] - wire.times[0] < 0.6
        assert h.notes == [] and h.holds == [True]


async def test_6_a_reconnecting_room_during_the_retry_sleep_does_not_interrupt(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=0.3) as h:
        wire = await armed(h, site)
        h.handoff._hold = 0.05
        site.fail_before.append(httpx2.ConnectError(LOST))
        h.room.join(STAFF_USER, live_mic())
        await until(lambda: len(wire.times) == 1)
        h.handoff._hold = 30  # the next cycle's full hold, which this test does not wait for
        connection(h, rtc.ConnectionState.CONN_RECONNECTING)
        listed = h.room.participants.pop(STAFF_USER)  # the list is only a cache while reconnecting
        h.room.touch("track_unsubscribed")
        assert not h.handoff._interrupted.is_set() and h.holds == [True]
        h.room.participants[STAFF_USER] = listed
        connection(h, rtc.ConnectionState.CONN_CONNECTED)
        assert not h.handoff._interrupted.is_set() and h.holds == [True]
        await h.settle(0.5)  # the lost connection ends the retries, as documented
        assert len(wire.times) == 1 and not h.handoff.transferred
        assert not h.handoff._interrupted.is_set()


async def test_7_the_cycle_cap_is_respected(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=1.0) as h:
        wire = await armed(h, site)
        h.handoff._hold = 0.1
        site.fail_before.extend(httpx2.ConnectError(LOST) for _ in range(MAX_COMPLETION_CYCLES))
        h.room.join(STAFF_USER, live_mic())
        for cycle in range(1, MAX_COMPLETION_CYCLES + 1):
            await until(lambda cycle=cycle: len(wire.times) == cycle)  # type: ignore[misc]
            await asyncio.sleep(0.02)  # inside that cycle's retry sleep
            leave_and_rejoin(h)
        await h.settle(0.3)
        assert len(wire.times) == MAX_COMPLETION_CYCLES and not h.handoff.transferred
        assert h.removed == [STAFF_USER]  # the cap withdrew the admission and removed the person
        assert h.holds[-1] is False  # the AI has the caller again
        assert h.notes == [STATUS_INSTRUCTIONS["unconfirmed"]]
        await shutdown_sequence(h)
        assert HANDOFF_UNCONFIRMED_TEXT in logged_summary(site)
        assert [r.path for r in site.requests].count(END_LOG) == 1
