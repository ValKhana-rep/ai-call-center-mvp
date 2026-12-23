"""PR #30 review round 4 (R4-1 .. R4-5): each test fails on a975a0b.

Hermetic: the contract fake plays the server, a fake room and minter play LiveKit. Synthetic data
only."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx2
from livekit import rtc

from receptionist.config import ApiCredential
from receptionist.handoff import MAX_COMPLETION_CYCLES
from receptionist.session_runtime import HANDOFF_UNCONFIRMED_TEXT
from tests.contract_fake import GRANT_TTL, FakeSite
from tests.handoff_support import (
    COMPLETE,
    HOLD,
    OTHER_STAFF,
    STAFF_USER,
    Harness,
    handoff_call,
    live_mic,
    release_grant,
    request_grant,
    request_grant_despite_the_claim,
)
from tests.test_handoff import count, done, ready

LOST = "synthetic: response lost"


def summary_of(h: Harness) -> str:
    return h.call.runtime.evidence.summary("escalated", disconnected=False)


# --- R4-1: a validation reply that arrives after the completion committed ----------------------


class LateValidate:
    """Lets ``handoff.validate`` of one token reach the server, then holds its reply back."""

    def __init__(self, inner: Any, token: str) -> None:
        self._inner = inner
        self._token = token
        self.reply_ready = asyncio.Event()
        self.release = asyncio.Event()

    async def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        outcome = await self._inner.call(method, *args, **kwargs)
        if method.endswith("handoff.validate") and args[0].get("handoff_token") == self._token:
            self.reply_ready.set()
            await self.release.wait()
        return outcome

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def test_r41_a_stale_validation_reply_issues_no_token_after_the_transfer(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        first = await request_grant(site, ticket, STAFF_USER)
        assert await h.handoff.present(first) is not None
        # The server refuses a second person while the first grant is pending: this is the
        # runtime's own guard, against a server that would issue one anyway.
        second = await request_grant_despite_the_claim(site, ticket, OTHER_STAFF)
        late = LateValidate(h.handoff._trusted, second)
        h.handoff._trusted = late  # type: ignore[assignment]
        # Staff B's validation is answered by the server now, but the reply is held back.
        pending = asyncio.ensure_future(h.handoff.present(second))
        await asyncio.wait_for(late.reply_ready.wait(), 3)
        h.room.join(STAFF_USER, live_mic())  # staff A completes while B's reply is outstanding
        await done(h)
        assert site.transfers == 1
        late.release.set()
        assert await pending is None
        assert len(h.minter.minted) == 1  # no token for the revoked grant
        assert h.handoff._admission is None


# --- R4-2: removal is retried; a closing runtime removes a pending person ----------------------


async def test_r42_a_failed_removal_at_expiry_is_retried_until_the_person_is_gone(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        calls: list[str] = []

        async def flaky(identity: str) -> None:
            calls.append(identity)
            if len(calls) == 1:
                raise RuntimeError("synthetic: room service unavailable")
            h.room.leave(identity)

        h.handoff._remove = flaky
        h.room.join(STAFF_USER)  # connected, microphone not live: no hold
        site.now += GRANT_TTL + timedelta(seconds=1)
        await h.settle(0.5)
        assert calls == [STAFF_USER, STAFF_USER]
        assert STAFF_USER not in h.room.participants


async def test_r42_closing_removes_a_pending_admitted_person(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER)
        await h.handoff.aclose()
        assert h.removed == [STAFF_USER]


# --- R4-3: presence from a cached participant list while the room is reconnecting --------------


async def test_r43_no_retry_is_sent_while_the_room_connection_is_not_connected(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=0.3) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_before.append(httpx2.ConnectError("synthetic: not sent"))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD + 0.1)  # attempt 0 failed; the loop waits to retry
        # The connection drops; the staff member leaves in the gap, so no leave event arrives and
        # the cached participant list still shows them.
        h.room.connection_state = rtc.ConnectionState.CONN_RECONNECTING  # type: ignore[attr-defined]
        h.room.emit("connection_state_changed", rtc.ConnectionState.CONN_RECONNECTING)
        await asyncio.sleep(0.6)
        assert count(site, COMPLETE) == 0 and site.transfers == 0
        assert not h.handoff.transferred
        assert h.holds == [True] and h.notes == []  # B1: held until the connection decides
        # After the reconnect a fresh hold period precedes the next send.
        h.room.connection_state = rtc.ConnectionState.CONN_CONNECTED  # type: ignore[attr-defined]
        h.room.emit("connection_state_changed", rtc.ConnectionState.CONN_CONNECTED)
        await asyncio.sleep(HOLD / 2)
        assert count(site, COMPLETE) == 0
        await done(h)
        assert site.transfers == 1


# --- R4-4: a withdrawn grant is not issued a second credential ---------------------------------


async def test_r44_a_replaced_grant_presented_again_issues_no_second_token(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        first = await request_grant(site, ticket, STAFF_USER)
        assert await h.handoff.present(first) is not None
        # The server refuses a second person while the first grant is pending: this
        # is the runtime's own guard, against a server that would issue one anyway.
        second = await request_grant_despite_the_claim(site, ticket, OTHER_STAFF)
        assert await h.handoff.present(second) is not None  # replaces the first
        assert await h.handoff.present(first) is None
        assert len(h.minter.minted) == 2


async def test_r44_a_grant_withdrawn_at_the_cycle_cap_is_not_presented_again(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_before.extend(httpx2.ConnectError(LOST) for _ in range(100))  # never reaches it
        h.room.join(STAFF_USER, live_mic())
        await h.settle()
        for _ in range(MAX_COMPLETION_CYCLES + 1):
            h.room.touch("track_subscribed")
            await h.settle()
        assert h.removed == [STAFF_USER]
        site.fail_before.clear()  # the server would validate it: only the worker refuses
        assert await h.handoff.present(token) is None
        assert len(h.minter.minted) == 1


# --- R4-5: an expiry after a send flags the summary --------------------------------------------


async def test_r45_expiry_after_a_send_is_flagged_unconfirmed_in_the_summary(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=0.3) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_after.append(httpx2.ReadTimeout(LOST))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD + 0.1)
        site.now += GRANT_TTL + timedelta(seconds=1)
        await asyncio.sleep(0.6)
        assert h.removed == [STAFF_USER]
        assert HANDOFF_UNCONFIRMED_TEXT in summary_of(h)


async def test_r45_expiry_before_any_send_is_not_flagged(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        site.now += GRANT_TTL + timedelta(seconds=1)
        await h.settle()
        assert h.removed == [STAFF_USER] and count(site, COMPLETE) == 0
        assert HANDOFF_UNCONFIRMED_TEXT not in summary_of(h)


# === Round 5 ====================================================================================
# FIX 1 (close retries the removal), FIX 2 (late expiry flags the summary), H-a, H-b.


async def test_r5_close_retries_the_removal_of_a_pending_person(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        calls: list[str] = []

        async def flaky(identity: str) -> None:
            calls.append(identity)
            if len(calls) == 1:
                raise RuntimeError("synthetic: room service unavailable")
            h.room.leave(identity)

        h.handoff._remove = flaky
        h.room.join(STAFF_USER)  # connected without live audio: no hold
        await h.handoff.aclose()
        assert calls == [STAFF_USER, STAFF_USER]
        assert STAFF_USER not in h.room.participants


async def test_r5_nothing_is_admitted_after_close(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        await h.handoff.aclose()
        assert await h.handoff.present(token) is None
        assert h.minter.minted == []


async def test_r5_an_expiry_after_a_quiet_settled_cycle_still_flags_the_summary(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_after.extend(httpx2.ReadTimeout(LOST) for _ in range(4))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD / 2)
        h.handoff._hold = 30  # the next cycle is still in its hold when the grant expires
        await h.settle()  # every send timed out; the grant is still valid; the room is quiet
        assert h.removed == [] and HANDOFF_UNCONFIRMED_TEXT not in summary_of(h)
        site.now += GRANT_TTL + timedelta(seconds=1)
        await h.settle(0.3)
        assert h.removed == [STAFF_USER]
        assert HANDOFF_UNCONFIRMED_TEXT in summary_of(h)


async def test_r5_a_replacement_grant_that_never_sent_does_not_inherit_the_flag(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        first = await request_grant(site, ticket, STAFF_USER)
        assert await h.handoff.present(first) is not None
        site.fail_before.extend(
            httpx2.ConnectError(LOST) for _ in range(4)
        )  # the sends fail before the server
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD / 2)
        h.handoff._hold = 30  # no further cycle of the first grant
        await h.settle()  # the first grant sent and never confirmed
        site.fail_before.clear()
        release_grant(site, first)  # the server refuses a second person while it is pending
        second = await request_grant(site, ticket, OTHER_STAFF)
        assert await h.handoff.present(second) is not None  # replaced
        h.room.join(OTHER_STAFF)  # no live audio: this grant never sends
        site.now += GRANT_TTL + timedelta(seconds=1)
        await h.settle(0.3)
        assert OTHER_STAFF in h.removed
        assert HANDOFF_UNCONFIRMED_TEXT not in summary_of(h)


async def test_r5_a_send_unconfirmed_in_one_cycle_and_confirmed_in_the_next_is_not_flagged(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_after.extend(httpx2.ReadTimeout(LOST) for _ in range(4))
        h.room.join(STAFF_USER, live_mic())
        await h.settle()
        h.room.touch("track_subscribed")  # cycle 2: the same key replays the stored result
        await done(h)
        assert site.transfers == 1
        site.now += GRANT_TTL + timedelta(seconds=1)
        await h.settle(0.2)
        assert HANDOFF_UNCONFIRMED_TEXT not in summary_of(h)


async def test_r5_a_rejoin_on_the_old_token_uses_up_the_reconnect(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        h.room.leave(STAFF_USER)  # a departure is seen: the grant could be presented once more
        site.fail_before.extend(httpx2.ConnectError(LOST) for _ in range(100))
        h.room.join(STAFF_USER, live_mic())  # ... but they are back on the old token instead
        await h.settle()
        for _ in range(MAX_COMPLETION_CYCLES + 1):
            h.room.touch("track_subscribed")
            await h.settle()
        assert h.removed == [STAFF_USER]  # withdrawn at the cycle cap
        site.fail_before.clear()
        assert await h.handoff.present(token) is None
        assert len(h.minter.minted) == 1


async def test_r5_a_connection_that_drops_and_returns_between_retries_needs_a_fresh_hold(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=0.3) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_before.append(httpx2.ConnectError("synthetic: not sent"))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD + 0.1)  # attempt 0 failed; the loop waits to retry
        h.handoff._hold = 0.5  # the fresh hold that follows, long enough to be seen
        room: Any = h.room
        room.connection_state = rtc.ConnectionState.CONN_RECONNECTING
        room.emit("connection_state_changed", rtc.ConnectionState.CONN_RECONNECTING)
        room.connection_state = rtc.ConnectionState.CONN_CONNECTED  # back before the retry check
        room.emit("connection_state_changed", rtc.ConnectionState.CONN_CONNECTED)
        await asyncio.sleep(0.4)  # the cycle is over; the person is live: a fresh full hold
        assert count(site, COMPLETE) == 0 and not h.handoff.transferred
        assert h.holds == [True] and h.notes == []
        await done(h)
        assert site.transfers == 1


# === Round 6 ====================================================================================
# A presentation in flight when the worker closes returns no room token.


async def _present_b_while_a_is_being_removed(
    h: Harness, site: FakeSite, via_endpoint: bool
) -> tuple[Any, list[str]]:
    from tests.test_handoff_endpoint import JSON, ORIGIN, body_of, endpoint_for

    ticket = await h.escalate()
    first = await request_grant(site, ticket, STAFF_USER)
    assert await h.handoff.present(first) is not None
    h.room.join(STAFF_USER)
    entered, gate = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    async def gated(identity: str) -> None:
        calls.append(identity)
        if identity == STAFF_USER:
            entered.set()
            await gate.wait()

    h.handoff._remove = gated
    release_grant(site, first)  # the server refuses a second person while it is pending
    second = await request_grant(site, ticket, OTHER_STAFF)
    pending: asyncio.Future[Any]
    if via_endpoint:
        endpoint = endpoint_for(h)
        pending = asyncio.ensure_future(
            endpoint.process(origin=ORIGIN, content_type=JSON, body=body_of(second))
        )
    else:
        pending = asyncio.ensure_future(h.handoff.present(second))
    await asyncio.wait_for(entered.wait(), 3)  # B is admitted; A's removal is in flight
    await h.handoff.aclose()  # the voice session failed meanwhile
    gate.set()
    return await pending, calls


async def test_r6_a_presentation_whose_removal_is_in_flight_at_close_is_refused(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        result, calls = await _present_b_while_a_is_being_removed(h, site, via_endpoint=False)
        assert result is None
        assert calls == [STAFF_USER, OTHER_STAFF]  # aclose removed the pending person


async def test_r6_the_endpoint_answers_the_normal_refusal_without_a_token(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        reply, _calls = await _present_b_while_a_is_being_removed(h, site, via_endpoint=True)
        assert reply.status == 403
        assert b"room_token" not in reply.body and b"MARKER-room-token" not in reply.body


async def test_r6_a_presentation_whose_validation_is_in_flight_at_close_is_refused(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        late = LateValidate(h.handoff._trusted, token)
        h.handoff._trusted = late  # type: ignore[assignment]
        pending = asyncio.ensure_future(h.handoff.present(token))
        await asyncio.wait_for(late.reply_ready.wait(), 3)
        await h.handoff.aclose()
        late.release.set()
        assert await pending is None
        assert h.minter.minted == []
