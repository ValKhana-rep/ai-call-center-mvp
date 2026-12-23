"""PR #30 review round 7 (FIX A: the hold while a completion is pending; FIX B: the unknown
outcome at close). Hermetic: the contract fake plays the server, a fake room plays LiveKit.
Synthetic data only."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any, cast

import httpx2
from livekit import rtc

from receptionist.config import ApiCredential
from receptionist.handoff import STATUS_INSTRUCTIONS
from receptionist.session_runtime import HANDOFF_DIVERGENCE_TEXT, HANDOFF_UNCONFIRMED_TEXT
from tests.contract_fake import GRANT_TTL, FakeSite
from tests.handoff_support import (
    COMPLETE,
    END_LOG,
    HOLD,
    OTHER_STAFF,
    STAFF_USER,
    Harness,
    handoff_call,
    live_mic,
    release_grant,
    request_grant,
)
from tests.test_call_log_handoff_flag import real_shutdown
from tests.test_handoff import count, done, ready
from tests.test_review_round2 import GatedTrusted, paused_completion

LOST = "synthetic: response lost"


def logged_summary(site: FakeSite) -> str:
    (params,) = [r.params for r in site.requests if r.path == END_LOG]
    return str(params["summary"])


async def shutdown_sequence(h: Harness, *, disconnected: bool = False) -> None:
    """agent.py's shutdown callback: the real CallShutdown with the real call log, handoff and
    runtime (see tests.test_call_log_handoff_flag.real_shutdown)."""
    await real_shutdown(h, disconnected=disconnected)()


def connection(h: Harness, state: int) -> None:
    room: Any = h.room
    room.connection_state = state
    room.emit("connection_state_changed", state)


# --- FIX A: the hold while a completion is pending ---------------------------------------------


async def test_a_staff_leaving_during_a_pending_completion_releases_the_hold_at_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        gated, _pub = await paused_completion(h, site)
        assert h.holds == [True]
        h.room.leave(STAFF_USER)
        assert h.holds == [True, False]  # the reply has not arrived: the AI can speak
        gated.gate.set()
        await h.settle()
        assert h.holds == [True, False]  # nothing toggles again
        assert not h.handoff.transferred and h.transfers == []
        assert h.notes == [STATUS_INSTRUCTIONS["diverged"]]
        assert HANDOFF_DIVERGENCE_TEXT in h.call.runtime.evidence.summary(
            "escalated", disconnected=False
        )


async def test_a_muting_during_a_pending_completion_keeps_the_hold(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        gated, publication = await paused_completion(h, site)
        publication.muted = True
        h.room.touch("track_muted")
        await h.settle()
        assert h.holds == [True]
        publication.muted = False
        h.room.touch("track_unmuted")
        assert h.holds == [True]
        gated.gate.set()
        await done(h)
        assert site.transfers == 1


async def test_a_a_reconnecting_room_keeps_the_hold_with_the_participant_still_listed(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        gated, _pub = await paused_completion(h, site)
        connection(h, rtc.ConnectionState.CONN_RECONNECTING)
        await h.settle()
        assert h.holds == [True]
        # Even a list that no longer shows the person is only a cache while reconnecting.
        h.room.participants.pop(STAFF_USER)
        h.room.touch("track_unsubscribed")
        assert h.holds == [True]
        gated.gate.set()
        await h.settle()


async def test_a_staff_who_rejoins_before_the_reply_holds_again_and_the_handoff_completes(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        gated, _pub = await paused_completion(h, site)
        h.room.leave(STAFF_USER)
        assert h.holds == [True, False]
        h.room.join(STAFF_USER, live_mic())
        assert h.holds == [True, False, True]
        gated.gate.set()
        await done(h)
        assert h.handoff.transferred and h.transfers == ["transferred"]
        assert h.holds == [True, False, True]  # never released: the AI closes
        assert site.transfers == 1 and h.notes == []


async def test_a_no_retry_sleep_after_the_staff_member_has_left(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=1.0) as h:
        gated = GatedTrusted(h.call.trusted)
        h.handoff._trusted = cast(Any, gated)
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_after.append(httpx2.ReadTimeout(LOST))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.wait_for(gated.entered.wait(), 3)
        h.room.leave(STAFF_USER)
        gated.gate.set()
        await h.settle(0.4)  # well inside the 1 s retry delay
        assert h.notes == [STATUS_INSTRUCTIONS["unconfirmed"]]
        assert count(site, COMPLETE) == 1


# --- FIX B: the unknown outcome at close -------------------------------------------------------


async def test_b_a_timed_out_completion_with_the_staff_gone_is_flagged_at_shutdown(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=0.3) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_after.append(httpx2.ReadTimeout(LOST))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD + 0.1)
        h.room.leave(STAFF_USER)
        await asyncio.sleep(0.5)  # unconfirmed, the grant is still valid
        assert h.notes == [STATUS_INSTRUCTIONS["unconfirmed"]]
        await shutdown_sequence(h)
        assert HANDOFF_UNCONFIRMED_TEXT in logged_summary(site)


async def test_b_a_caller_who_hangs_up_during_a_pending_completion_is_flagged(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _gated, _pub = await paused_completion(h, site)  # the reply never arrives
        await shutdown_sequence(h, disconnected=True)
        assert HANDOFF_UNCONFIRMED_TEXT in logged_summary(site)


async def test_b_a_refused_completion_is_not_flagged_at_shutdown(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        gated, _pub = await paused_completion(h, site)
        site.now += GRANT_TTL + timedelta(seconds=1)  # the server refuses an expired grant
        gated.gate.set()
        await h.settle()
        assert h.notes == [STATUS_INSTRUCTIONS["refused"]]
        await shutdown_sequence(h)
        assert HANDOFF_UNCONFIRMED_TEXT not in logged_summary(site)


async def test_b_a_replaced_grant_with_an_unknown_send_is_flagged_at_shutdown(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        first = await request_grant(site, ticket, STAFF_USER)
        assert await h.handoff.present(first) is not None
        site.fail_before.extend(httpx2.ConnectError(LOST) for _ in range(4))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD / 2)
        h.handoff._hold = 30  # no further cycle of the first grant
        await h.settle()  # the first grant sent and its outcome is unknown
        site.fail_before.clear()
        release_grant(site, first)  # the server refuses a second person while it is pending
        second = await request_grant(site, ticket, OTHER_STAFF)
        assert await h.handoff.present(second) is not None  # replaced
        await shutdown_sequence(h)
        assert HANDOFF_UNCONFIRMED_TEXT in logged_summary(site)


async def test_b_a_committed_handoff_is_not_flagged(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        h.handoff.finalize_evidence()
        await h.handoff.aclose()
        assert HANDOFF_UNCONFIRMED_TEXT not in logged_summary(site)


async def test_b_a_call_without_a_handoff_is_not_flagged(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        await shutdown_sequence(h)
        assert HANDOFF_UNCONFIRMED_TEXT not in logged_summary(site)
