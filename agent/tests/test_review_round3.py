"""PR #30 review round 3 (H1-H3, N-a, N-c): each test fails on 77ca88d.

Hermetic: the contract fake plays the server, a fake room and minter play LiveKit. Synthetic data
only."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx2

from receptionist.config import ApiCredential
from receptionist.handoff import MAX_COMPLETION_CYCLES
from receptionist.session_runtime import HANDOFF_UNCONFIRMED_TEXT
from tests.contract_fake import GRANT_TTL, FakeSite
from tests.handoff_support import (
    COMPLETE,
    HOLD,
    OTHER_STAFF,
    STAFF_USER,
    handoff_call,
    live_mic,
    release_grant,
    request_grant,
)
from tests.test_handoff import count, ready

LOST = "synthetic: response lost"


# --- H1: one admission per grant from the first mint -------------------------------------------


async def test_h1_a_second_presentation_before_the_person_joined_is_refused(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        # The first credential is outstanding (nobody has connected with it yet): a leaked or
        # replayed second presentation of the same grant gets nothing.
        assert await h.handoff.present(token) is None
        assert len(h.minter.minted) == 1


async def test_h1_the_only_reconnect_is_after_a_seen_departure_of_the_admitted_person(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER)  # connected (no microphone yet): the credential is in use
        assert await h.handoff.present(token) is None  # still in the room: refused
        h.room.leave(STAFF_USER)  # departure seen before completion
        again = await h.handoff.present(token)  # the documented reconnect: exactly one more
        assert again is not None and len(h.minter.minted) == 2
        assert await h.handoff.present(token) is None  # and again one admission, not used yet
        assert len(h.minter.minted) == 2


# --- H2: expiry while a completion is outstanding ----------------------------------------------


async def test_h2_a_grant_that_expires_between_unconfirmed_attempts_is_withdrawn(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=0.3) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_after.append(httpx2.ReadTimeout(LOST))  # the first reply is lost
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD + 0.1)  # attempt 1 is over; the loop waits to retry
        site.now += GRANT_TTL + timedelta(seconds=1)  # the grant expires while it waits
        await asyncio.sleep(0.6)
        assert h.removed == [STAFF_USER]  # the admission is withdrawn and the person removed
        assert h.holds == [True, False]  # the AI has the call back
        assert not h.handoff.transferred


async def test_h2_an_unconfirmed_result_re_arms_the_expiry_watcher(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_after.extend(httpx2.ReadTimeout(LOST) for _ in range(4))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD / 2)
        h.handoff._hold = 30  # the next cycle is still in its hold when the grant expires
        await h.settle()
        assert h.removed == []  # unconfirmed, grant not expired: nobody is removed yet
        site.now += GRANT_TTL + timedelta(seconds=1)  # now the clock passes expires_at
        await h.settle(0.3)
        assert h.removed == [STAFF_USER]  # the re-armed watcher withdrew the admission


# --- H3: no re-send without a fresh presence check ---------------------------------------------


async def test_h3_a_first_send_that_never_reached_the_server_is_not_resent_after_departure(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=0.3) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_before.append(httpx2.ConnectError("synthetic: not sent"))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD + 0.1)  # attempt 1 failed before the server; the loop waits
        h.room.leave(STAFF_USER)
        await asyncio.sleep(0.6)
        assert count(site, COMPLETE) == 0 and site.transfers == 0  # nothing was ever committed
        assert not h.handoff.transferred


# --- N-a: a replaced person who had not joined is removed when they connect --------------------


async def test_na_a_replaced_person_who_connects_with_the_old_token_is_removed(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        first = await request_grant(site, ticket, STAFF_USER)
        assert await h.handoff.present(first) is not None
        release_grant(site, first)  # the server refuses a second person while it is pending
        second = await request_grant(site, ticket, OTHER_STAFF)
        assert await h.handoff.present(second) is not None  # replaces; nobody was in the room
        assert h.removed == []
        h.room.join(STAFF_USER)  # the replaced person connects with the token they hold
        await asyncio.sleep(0.1)
        assert h.removed == [STAFF_USER]


# --- N-c: a fixed cap on completion cycles per grant -------------------------------------------


async def test_nc_the_attempts_per_grant_are_capped_and_the_cap_is_reported(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_after.extend(httpx2.ReadTimeout(LOST) for _ in range(100))
        h.room.join(STAFF_USER, live_mic())
        await h.settle()
        for _ in range(MAX_COMPLETION_CYCLES + 1):
            h.room.touch("track_subscribed")
            await h.settle()
        assert count(site, COMPLETE) == 4 * MAX_COMPLETION_CYCLES  # 4 sends per cycle, no more
        assert h.removed == [STAFF_USER]  # admission withdrawn at the cap
        assert h.holds[-1] is False and not h.handoff.transferred  # the AI has the call
        summary = h.call.runtime.evidence.summary("escalated", disconnected=False)
        assert HANDOFF_UNCONFIRMED_TEXT in summary
