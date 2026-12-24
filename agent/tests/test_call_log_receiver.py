"""S1-4c PR C review R2-P2: the call log's receiver across a real second handoff, and a diverged
completion. The receiver is the staff user of the last committed handoff.complete, so it is the
second staff member after a second transfer, and after a diverged completion the staff user
of the consumed grant."""

from __future__ import annotations

import asyncio

from receptionist.config import ApiCredential
from receptionist.handoff import STATUS_INSTRUCTIONS
from receptionist.session_runtime import HANDOFF_DIVERGENCE_TEXT
from tests.contract_fake import FakeSite
from tests.handoff_support import (
    END_LOG,
    OTHER_STAFF,
    STAFF_USER,
    handoff_call,
    live_mic,
    request_grant,
)
from tests.session_support import finish
from tests.test_handoff import done, ready
from tests.test_review_round8 import RETRY, armed


async def _wait_for_transfers(h: object, count: int) -> None:
    for _ in range(300):
        if len(h.transfers) >= count:  # type: ignore[attr-defined]
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the transfer did not happen")


async def test_a_second_handoff_in_the_same_call_names_the_second_receiver(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, close_on_transfer=False) as h:
        # The first staff member completes the handoff and leaves.
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        assert h.handoff.completed_staff_user == STAFF_USER
        h.room.leave(STAFF_USER)
        # The AI takes over again and escalates a second time, to the other staff member.
        h.handoff.reopen()
        second_ticket = await h.escalate()
        second_token = await request_grant(site, second_ticket, OTHER_STAFF)
        assert await h.handoff.present(second_token) is not None
        h.room.join(OTHER_STAFF, live_mic())
        await _wait_for_transfers(h, 2)
        assert h.handoff.completed_staff_user == OTHER_STAFF
        assert site.transfers == 2
        await finish(h.call)
    (end,) = [r for r in site.requests if r.path == END_LOG]
    assert end.params["staff_user"] == OTHER_STAFF  # the receiver of the last committed completion


async def test_a_diverged_completion_is_flagged_and_names_the_consumed_grants_staff_user(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # The server committed the handoff to this staff member (the grant is consumed), but the person
    # had left: the call is not transferred and the summary says so. The receiver is the consumed
    # grant's staff user (call-logs.md section 4), never a person the server did not consume.
    async with handoff_call(
        site, credential, trusted_credential, retry_seconds=RETRY, close_on_transfer=False
    ) as h:
        wire = await armed(h, site, gate_first=True)
        h.room.join(STAFF_USER, live_mic())
        await asyncio.wait_for(wire.entered.wait(), 3)
        h.room.leave(STAFF_USER)  # the person is gone when the server answers
        wire.gate.set()  # the server commits the transfer to the grant's staff user
        await h.settle(0.3)
        assert not h.handoff.transferred
        assert h.handoff.completed_staff_user == STAFF_USER
        assert h.notes == [STATUS_INSTRUCTIONS["diverged"]]
        await finish(h.call)
    (end,) = [r for r in site.requests if r.path == END_LOG]
    assert end.params["staff_user"] == STAFF_USER
    assert HANDOFF_DIVERGENCE_TEXT in end.params["summary"]
    assert "Handoff: transferred." not in end.params["summary"]
