"""R9 item 5: the sliding idle windows of SEC-02b (`session_idle_minutes`) and SEC-02e
(`verification_idle_minutes`), both 15 minutes by default, on the contract fake's injectable clock.

Server evidence: `sessions._expiry_reason` (idle: `now - last_activity_at >= idle` ->
`ai_session_idle`, 401 `session_expired`), `sessions.validate_session` (every binding touches
`last_activity_at`), `verification.verification_is_current` (idle measured from the session's
last activity), `verification.completion_recheck` / `reissue_verified_credential` /
`read_delivered_code` (unbound paths: no touch before the check).
"""

from __future__ import annotations

from datetime import timedelta

from receptionist.config import ApiCredential
from receptionist.secrets import Secret
from tests.booking_support import seed_booking
from tests.contract_fake import FakeSite
from tests.session_support import CALLER_EMAIL, Call, open_call, seed_contacts

KB_PARAMS = {"query": "parking"}
PROPOSE_PARAMS = {"action": "book", "slot_id": "slot-20261202-1400-sunrise-sound-bath"}


async def verify_with_key(call: Call, key: str) -> str:
    """Verify the caller through the trusted runtime with a known completion key; returns the
    challenge ID. The rotated credential is adopted by the shared session context."""
    started = await call.client.call("verification.verify_customer", {"contact_ref": CALLER_EMAIL})
    challenge_id = started.data["challenge_id"]
    read = await call.trusted.call(
        "verification.read_verification_token", {"challenge_id": challenge_id}
    )
    code = read.data["verification_token"]
    assert isinstance(code, Secret)
    done = await call.trusted.call(
        "verification.complete_verification",
        {"challenge_id": challenge_id, "verification_token": code.reveal()},
        idempotency_key=key,
    )
    assert done.status == "committed"
    token = done.data["session_token"]
    assert isinstance(token, Secret)
    call.client.session.set(token)
    return str(challenge_id)


async def test_activity_slides_the_session_idle_window(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        for _ in range(3):
            site.now += timedelta(minutes=14, seconds=59)
            assert (await call.client.call("kb.search_kb", KB_PARAMS)).succeeded
        site.now += timedelta(minutes=15)  # `>=` the idle window since the last activity
        outcome = await call.client.call("kb.search_kb", KB_PARAMS)
        assert (outcome.http_status, outcome.code) == (401, "session_expired")
        assert call.client.session.ended  # the runtime drops a session the server expired
        assert call.runtime.state == "ended"


async def test_absolute_expiry_still_applies_to_an_active_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        for _ in range(5):
            site.now += timedelta(minutes=10)
            assert (await call.client.call("kb.search_kb", KB_PARAMS)).succeeded
        site.now += timedelta(minutes=10)  # 60 minutes after the start
        outcome = await call.client.call("kb.search_kb", KB_PARAMS)
        assert (outcome.http_status, outcome.code) == (401, "session_expired")


async def test_idle_session_is_refused_on_every_session_path(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_contacts(site)
    async with open_call(site, credential, trusted_credential) as call:
        started = await call.client.call(
            "verification.verify_customer", {"contact_ref": CALLER_EMAIL}
        )
        challenge_id = started.data["challenge_id"]
        code = site.challenges[challenge_id].code
        site.now += timedelta(minutes=15)
        # Unbound trusted-runtime paths evaluate the idle window too.
        read = await call.trusted.call(
            "verification.read_verification_token", {"challenge_id": challenge_id}
        )
        assert (read.http_status, read.code) == (404, "not_found")  # `no_message`
        done = await call.trusted.call(
            "verification.complete_verification",
            {"challenge_id": challenge_id, "verification_token": code},
            idempotency_key="k-idle-complete",
        )
        assert (done.http_status, done.code) == (401, "session_expired")
        assert site.verifications == 0 and site.challenges[challenge_id].failed_attempts == 0
        # The headerless answer ends the local session context too: later calls are refused
        # locally instead of reaching the server.
        assert call.client.session.ended
        end = await call.trusted.call("session.end_session", {"outcome": "abandoned"})
        assert (end.http_status, end.code) == (None, "session_ended")
    # The idle session no longer holds its external reference: a new call may start.
    async with open_call(site, credential, trusted_credential) as again:
        assert again.runtime.session_id == "AIS-0002"


async def test_idle_session_is_refused_on_a_bound_path(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_contacts(site)
    async with open_call(site, credential, trusted_credential) as call:
        site.now += timedelta(minutes=15)
        # A bound path (the trusted client's `end_session`; the conversational client is covered
        # by the next test).
        end = await call.trusted.call("session.end_session", {"outcome": "abandoned"})
        assert (end.http_status, end.code) == (401, "session_expired")
        assert call.client.session.ended


async def test_idle_verification_is_refused_with_the_default_windows(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # Defaults (15/15): the session idle window refuses first, so an idle verification is
    # answered as the server answers it: 401 `session_expired` on the next bound call.
    seed_contacts(site)
    seed_booking(site)
    async with open_call(site, credential, trusted_credential) as call:
        await verify_with_key(call, "k-complete")
        site.now += timedelta(minutes=14)
        assert (await call.client.call("booking.propose_booking", PROPOSE_PARAMS)).succeeded
        site.now += timedelta(minutes=15)
        outcome = await call.client.call("booking.propose_booking", PROPOSE_PARAMS)
        assert (outcome.http_status, outcome.code) == (401, "session_expired")


async def test_idle_verification_refuses_the_unbound_credential_reissue(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # A shorter `verification_idle_minutes`: the same-key replay of `complete_verification`
    # (unbound, no activity touch) is refused once the verification is idle, although the
    # session itself is still active (`reissue_verified_credential`: 403
    # `verification_not_recoverable`).
    seed_contacts(site)
    site.verification_idle = timedelta(minutes=5)
    async with open_call(site, credential, trusted_credential) as call:
        challenge_id = await verify_with_key(call, "k-complete")
        code = site.challenges[challenge_id].code
        params = {"challenge_id": challenge_id, "verification_token": code}
        site.now += timedelta(minutes=4)
        replay = await call.trusted.call(
            "verification.complete_verification", params, idempotency_key="k-complete"
        )
        assert replay.status == "committed"  # still current: a fresh credential is reissued
        fresh = replay.data["session_token"]
        assert isinstance(fresh, Secret)
        call.client.session.set(fresh)
        site.now += timedelta(minutes=5)
        refused = await call.trusted.call(
            "verification.complete_verification", params, idempotency_key="k-complete"
        )
        assert (refused.http_status, refused.code) == (403, "policy_refused")
        assert "session_token" not in refused.data
        assert site.verifications == 1


async def test_a_bound_call_after_the_verification_idle_gap_is_refused_anonymously(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # Mirrors main (SEC-02e `sessions.end_idle_verification`): the verification idle gap is judged
    # BEFORE the bound request's activity touch. A gap of `verification_idle_minutes` ends the
    # verification (the session stays usable); the verified-only call is refused 403
    # `policy_refused`, and the touch then restarts the activity clock.
    seed_contacts(site)
    seed_booking(site)
    site.verification_idle = timedelta(minutes=5)
    async with open_call(site, credential, trusted_credential) as call:
        await verify_with_key(call, "k-complete")
        site.now += timedelta(minutes=10)
        refused = await call.client.call("booking.propose_booking", PROPOSE_PARAMS)
        assert (refused.http_status, refused.code) == (403, "policy_refused")
        assert (await call.client.call("kb.search_kb", KB_PARAMS)).succeeded  # session still usable
