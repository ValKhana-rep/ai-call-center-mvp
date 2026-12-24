"""P-365 and the stale note (R2b PR 2b-2). Synthetic data only."""

from __future__ import annotations

import asyncio

from receptionist.config import ApiCredential
from receptionist.handoff import STATUS_INSTRUCTIONS
from tests.contract_fake import FakeSite
from tests.handoff_support import (
    OTHER_STAFF,
    STAFF_USER,
    handoff_call,
    live_mic,
    request_grant,
)
from tests.test_handoff import ready


async def test_no_refused_note_about_an_older_admission_once_a_newer_one_exists(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    """P-365: A's completion is refused and A's removal still waits when B is admitted."""
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        removing, release = asyncio.Event(), asyncio.Event()

        async def remove(identity: str) -> None:
            removing.set()
            await release.wait()

        h.handoff._remove = remove
        assert await h.handoff.present(token) is not None
        site.staff_authorized.discard(STAFF_USER)  # authorization lost after the validation
        h.room.join(STAFF_USER, live_mic())
        await asyncio.wait_for(removing.wait(), 3)
        newer = await request_grant(site, await h.escalate(), OTHER_STAFF)
        assert await h.handoff.present(newer) is not None
        release.set()
        await h.settle()
        assert h.notes == []


async def test_a_stale_round_leaves_a_waiting_note_alone(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        h.handoff._ai_held = True
        h.handoff._note = STATUS_INSTRUCTIONS["unconfirmed"]
        h.handoff._tell("stale")  # nothing was sent: it has no text of its own
        assert h.handoff._note == STATUS_INSTRUCTIONS["unconfirmed"]
