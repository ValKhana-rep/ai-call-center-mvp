"""Reviewer note on PR #19's head: the server ends a verification after an idle gap
(`sessions.end_idle_verification`, judged BEFORE the activity touch) and refuses the next
verified-only call with 403 `policy_refused` (`verification_required`, docs/12 §1.9). The agent
then drops its local verified state (it keeps `ever_verified`) and does not retry."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from receptionist.config import ApiCredential
from receptionist.tools import KeyLedger, get_my_profile, update_profile_field
from receptionist.verification import VerificationRuntime
from tests.contract_fake import FakeSite
from tests.profile_support import GET_PROFILE, seed_profile
from tests.session_support import CALLER_EMAIL
from tests.test_round5_stale_replies import verifying
from tests.test_verification import deliver, entry_of, view

# With the defaults (session idle 15, verification idle 15) the session window refuses first
# (401 `session_expired`, handled elsewhere); a verification idle window SHORTER than the session's
# is what makes the server refuse with 403 `policy_refused` while the session stays usable.
VERIFICATION_IDLE = timedelta(minutes=5)
IDLE = timedelta(minutes=6)


def loads(text: str) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(text)
    return result


def clock_of(site: FakeSite) -> Any:
    def clock() -> datetime:
        return site.now

    return clock


async def verify_caller(site: FakeSite, runtime: VerificationRuntime) -> None:
    await runtime.tools.verify_customer(CALLER_EMAIL)
    assert await entry_of(runtime).submit(deliver(site)) == "verified"


def summary_of(site: FakeSite) -> str:
    (log,) = site.call_logs.values()
    return log.summary


async def test_an_idle_ended_verification_is_dropped_locally_and_not_retried(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.verification_idle = VERIFICATION_IDLE
    seed_profile(site)
    async with verifying(site, credential, trusted_credential) as (call, runtime):
        clock = clock_of(site)
        await verify_caller(site, runtime)
        assert runtime.tools.check_verification() == view("verified")
        site.now += IDLE  # nothing was sent for 6 minutes: the server ends the verification
        # The local state still says verified (absolute expiry not reached): the call is sent.
        refused = loads(await get_my_profile(call.client, clock=clock))
        assert (
            refused["status"] == "rejected" and refused["code"] == "profile_verification_required"
        )
        assert [r.path for r in site.requests].count(GET_PROFILE) == 1  # refused once, not retried
        assert not call.client.session.is_verified(site.now)
        assert call.client.session.ever_verified  # the evidence of an earlier validated adoption
        assert runtime.tools.check_verification() == view("not_verified")
        # Guided to verify again: a second verification in the same call works.
        await verify_caller(site, runtime)
        assert loads(await get_my_profile(call.client, clock=clock))["status"] == "ok"


async def test_an_idle_ended_verification_refuses_the_update_once_and_clears_the_state(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.verification_idle = VERIFICATION_IDLE
    seed_profile(site)
    async with verifying(site, credential, trusted_credential) as (call, runtime):
        clock = clock_of(site)
        await verify_caller(site, runtime)
        version = loads(await get_my_profile(call.client, clock=clock))["data"]["version"]
        site.now += IDLE
        ledger = KeyLedger()
        result = loads(
            await update_profile_field(
                call.client, ledger, "display_name", "Updated Caller", version, clock=clock
            )
        )
        assert result["status"] == "rejected" and result["code"] == "profile_verification_required"
        assert not call.client.session.is_verified(site.now)
        assert call.client.session.ever_verified
        sent = len(site.requests)
        again = loads(
            await update_profile_field(
                call.client, ledger, "display_name", "Updated Caller", version, clock=clock
            )
        )
        assert again["code"] == "profile_verification_required"
        assert len(site.requests) == sent  # refused locally now: nothing sent, no retry


async def test_the_summary_still_says_yes_after_the_verification_ended_idle(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.verification_idle = VERIFICATION_IDLE
    seed_profile(site)
    async with verifying(site, credential, trusted_credential) as (call, runtime):
        await verify_caller(site, runtime)
        site.now += IDLE
        await call.runtime.close()
    assert "Caller verified: yes." in summary_of(site)


async def test_a_second_verification_in_one_call_reads_yes(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.verification_idle = VERIFICATION_IDLE
    seed_profile(site)
    async with verifying(site, credential, trusted_credential) as (call, runtime):
        clock = clock_of(site)
        await verify_caller(site, runtime)
        site.now += IDLE
        assert loads(await get_my_profile(call.client, clock=clock))["status"] == "rejected"
        await verify_caller(site, runtime)
        assert loads(await get_my_profile(call.client, clock=clock))["status"] == "ok"
        await call.runtime.close()
    assert "Caller verified: yes." in summary_of(site)
