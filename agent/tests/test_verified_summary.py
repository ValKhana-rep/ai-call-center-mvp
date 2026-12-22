"""Owner decision 2026-12-02 on limitation (ix): the call-log summary says "Caller verified: yes"
only when the runtime adopted a validated verification; a state it cannot establish reads
"unknown", never "yes"."""

from __future__ import annotations

import httpx2

from receptionist.config import ApiCredential
from receptionist.contract import CallOutcome
from receptionist.session_runtime import SessionEvidence
from receptionist.verification import VerificationRuntime
from tests.contract_fake import FakeSite
from tests.session_support import CALLER_EMAIL, connect_log, finish, open_call, seed_contacts
from tests.test_verification import deliver, entry_of

COMPLETE = "verification.complete_verification"


def logged_summary(site: FakeSite) -> str:
    logs = list(site.call_logs.values())
    assert len(logs) == 1
    return logs[0].summary


async def test_a_validated_verification_reads_yes(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_contacts(site)
    async with open_call(site, credential, trusted_credential, ref="room-synthetic-0007") as call:
        await connect_log(call)
        runtime = VerificationRuntime(call.client, call.trusted, clock=lambda: site.now)
        await runtime.tools.verify_customer(CALLER_EMAIL)
        assert await entry_of(runtime).submit(deliver(site)) == "verified"
        await finish(call)
    assert "Caller verified: yes." in logged_summary(site)


async def test_a_refused_completion_reads_no(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_contacts(site)
    async with open_call(site, credential, trusted_credential, ref="room-synthetic-0007") as call:
        await connect_log(call)
        runtime = VerificationRuntime(call.client, call.trusted, clock=lambda: site.now)
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = deliver(site)
        wrong = f"{(int(code) + 1) % 1_000_000:06d}"
        assert await entry_of(runtime).submit(wrong) == "rejected"
        await finish(call)
    assert "Caller verified: no." in logged_summary(site)


async def test_no_attempt_reads_no(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_contacts(site)
    async with open_call(site, credential, trusted_credential, ref="room-synthetic-0007") as call:
        await connect_log(call)
        await finish(call)
    assert "Caller verified: no." in logged_summary(site)


async def test_a_malformed_success_reply_reads_unknown_never_yes(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # The (ix) scenario: the envelope reports success but lacks the fields the runtime needs, so
    # nothing is adopted and the session stays unverified.
    seed_contacts(site)
    async with open_call(site, credential, trusted_credential, ref="room-synthetic-0007") as call:
        await connect_log(call)
        runtime = VerificationRuntime(call.client, call.trusted, clock=lambda: site.now)
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = deliver(site)
        site.raw_response = httpx2.Response(
            200, json={"message": {"status": "committed", "data": {"verified": True}}}
        )
        assert await entry_of(runtime).submit(code) == "unknown"
        site.raw_response = None
        assert not call.trusted.session.is_verified()
        await finish(call)
    text = logged_summary(site)
    assert "Caller verified: unknown." in text and "Caller verified: yes" not in text


async def test_an_unanswered_completion_reads_unknown(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_contacts(site)
    async with open_call(site, credential, trusted_credential, ref="room-synthetic-0007") as call:
        await connect_log(call)
        runtime = VerificationRuntime(call.client, call.trusted, clock=lambda: site.now)
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = deliver(site)
        # Both attempts fail before the server sees them (a rotated credential would make the
        # call log itself unauthenticated): the completion was sent and never answered.
        site.fail_before.extend([httpx2.ConnectError("down"), httpx2.ConnectError("down")])
        assert await entry_of(runtime).submit(code) == "unknown"
        await finish(call)
    assert "Caller verified: unknown." in logged_summary(site)


def completion(status: str, code: str | None = None) -> CallOutcome:
    return CallOutcome(method=COMPLETE, status=status, code=code, idempotency_key="k")  # type: ignore[arg-type]


def test_the_evidence_states() -> None:
    evidence = SessionEvidence()
    assert evidence.verification(adopted=False) == "no"
    evidence.begin(COMPLETE, "k")  # sent, never answered (cancelled)
    assert evidence.verification(adopted=False) == "unknown"
    evidence.begin(COMPLETE, "k")  # the same completion sent again
    evidence.observe(completion("rejected", "policy_refused"))  # says nothing about the first
    assert evidence.verification(adopted=False) == "unknown"
    evidence = SessionEvidence()
    evidence.begin(COMPLETE, "k")
    evidence.observe(completion("rejected", "policy_refused"))  # a definite answer to a first send
    assert evidence.verification(adopted=False) == "no"
    evidence.observe(completion("committed"))  # an envelope success that nothing adopted
    assert evidence.verification(adopted=False) == "unknown"
    assert evidence.verification(adopted=True) == "yes"
