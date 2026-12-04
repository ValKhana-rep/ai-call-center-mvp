"""A delayed 403 `policy_refused` on a profile call must not clear a verification that was adopted
under a NEWER credential while the request was in flight (reviewer note, PR #23)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest

from receptionist.config import ApiCredential
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.secrets import Secret
from receptionist.tools import KeyLedger, get_my_profile, update_profile_field

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
REFUSED = httpx2.Response(
    403,
    json={
        "message": {
            "status": "rejected",
            "code": "policy_refused",
            "correlation_id": "c" * 8,
            "retryable": False,
        }
    },
)

Call = Callable[[FrappeClient], Any]


async def get_profile(client: FrappeClient) -> str:
    return await get_my_profile(client, clock=lambda: NOW)


async def update_profile(client: FrappeClient) -> str:
    return await update_profile_field(
        client, KeyLedger(), "display_name", "X", "v1", clock=lambda: NOW
    )


def client_for(session: SessionContext, on_request: Callable[[], None]) -> FrappeClient:
    def handler(request: httpx2.Request) -> httpx2.Response:
        on_request()  # whatever happens while the request is in flight
        return REFUSED

    return FrappeClient(
        "https://frappe.invalid",
        ApiCredential("ai-receptionist", Secret("MARKER-key"), Secret("MARKER-secret")),
        session=session,
        transport=httpx2.MockTransport(handler),
    )


@pytest.mark.parametrize("call", [get_profile, update_profile], ids=["get", "update"])
async def test_a_late_refusal_keeps_a_verification_adopted_in_flight(call: Call) -> None:
    session = SessionContext(Secret("MARKER-old-credential"), verified_until=LATER)

    def reverify_in_flight() -> None:  # the customer re-verifies while the call is out
        session.set(Secret("MARKER-new-credential"), verified_until=LATER + timedelta(hours=1))

    async with client_for(session, reverify_in_flight) as client:
        result = json.loads(await call(client))
    assert (
        result["status"] == "rejected"
    )  # the call itself was refused: nothing was read or written
    assert result["code"] == "policy_refused"
    assert session.is_verified(NOW)  # the new verification stays
    assert session.ever_verified


@pytest.mark.parametrize("call", [get_profile, update_profile], ids=["get", "update"])
async def test_the_ordinary_refusal_still_clears_the_verification(call: Call) -> None:
    session = SessionContext(Secret("MARKER-old-credential"), verified_until=LATER)
    async with client_for(session, lambda: None) as client:
        result = json.loads(await call(client))
    assert result["code"] == "profile_verification_required"
    assert not session.is_verified(NOW)
    assert session.ever_verified  # never cleared
