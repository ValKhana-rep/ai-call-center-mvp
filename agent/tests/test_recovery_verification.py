"""S1-5: the verification read for the recovery seed, against the contract fake (no network).

The state comes from the server only. Anything but ``verified`` clears the runtime's local
verification, so the runtime's own tools refuse too.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from receptionist import recovery
from receptionist.contract import CallOutcome
from receptionist.frappe_client import FrappeClient
from receptionist.recovery import VERIFICATION_SENTENCES, read_verification, verification_status
from receptionist.secrets import Secret
from tests.conftest import SESSION_TOKEN
from tests.contract_fake import FakeSite


def _local_verified(trusted: FrappeClient) -> None:
    trusted.session.set(
        Secret(SESSION_TOKEN), verified_until=datetime.now(UTC) + timedelta(minutes=10)
    )


def _server_verified(site: FakeSite) -> None:
    state = site.sessions[SESSION_TOKEN]
    state.state = "verified"
    state.verified = True
    state.verified_at = site.now
    state.last_activity_at = site.now
    state.verification_expires_at = site.now + timedelta(minutes=10)


async def test_verified_maps_and_keeps_local_verification(
    site: FakeSite, trusted: FrappeClient
) -> None:
    _server_verified(site)
    _local_verified(trusted)
    assert await read_verification(trusted) == "verified"
    assert trusted.session.is_verified() is True


async def test_lapsed_clears_local_verification(site: FakeSite, trusted: FrappeClient) -> None:
    state = site.sessions[SESSION_TOKEN]
    state.state = "anonymous"
    state.verified = False
    state.verified_at = site.now - timedelta(minutes=30)
    state.verification_expires_at = site.now - timedelta(minutes=1)
    _local_verified(trusted)
    assert await read_verification(trusted) == "lapsed"
    assert trusted.session.is_verified() is False


async def test_not_verified_clears(site: FakeSite, trusted: FrappeClient) -> None:
    _local_verified(trusted)
    assert await read_verification(trusted) == "not_verified"
    assert trusted.session.is_verified() is False


async def test_refusal_or_exception_is_unknown_and_clears(
    monkeypatch: pytest.MonkeyPatch, site: FakeSite, trusted: FrappeClient
) -> None:
    _local_verified(trusted)

    async def refused(method: str, *args: object, **kwargs: object) -> CallOutcome:
        return CallOutcome(method=method, status="rejected", code="forbidden")

    monkeypatch.setattr(trusted, "call", refused)
    assert await read_verification(trusted) == "unknown"
    assert trusted.session.is_verified() is False

    _local_verified(trusted)

    async def broken(method: str, *args: object, **kwargs: object) -> CallOutcome:
        raise RuntimeError("MARKER-transport")

    monkeypatch.setattr(trusted, "call", broken)
    assert await read_verification(trusted) == "unknown"
    assert trusted.session.is_verified() is False


def test_status_mapping_from_the_server_fields() -> None:
    assert verification_status({"verified": True, "was_verified": True}) == "verified"
    assert verification_status({"verified": False, "was_verified": True}) == "lapsed"
    assert verification_status({"verified": False, "was_verified": False}) == "not_verified"
    assert verification_status({}) == "not_verified"


def test_sentences_cover_every_status() -> None:
    assert set(VERIFICATION_SENTENCES) == {"verified", "lapsed", "not_verified", "unknown"}
    assert recovery.VERIFICATION_SENTENCES["lapsed"].endswith("verify_customer.")
