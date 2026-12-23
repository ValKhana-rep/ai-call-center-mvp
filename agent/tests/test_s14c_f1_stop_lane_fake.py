"""S1-4c F1 (review round 2, B4): the stop lane's scenario runs in the normal suite against the
contract fake, so the lane cannot rot between live runs. The writes must be reached in the row's
order (mark, clear, call log end, transcript, end_session); an expected order that differs must fail
the order check. The live lane runs the same scenario against the Frappe site."""

from __future__ import annotations

import asyncio
from typing import Any

from lane.test_s14c_f1_stop_lane import STOP_CHECKS, STOP_ORDER, stop_scenario
from lane.test_s14c_unanswered_lane import RecoveryLedger

from tests.session_support import open_call


async def test_the_stop_scenario_reaches_every_write_in_the_row_order_on_the_fake_site(
    site: Any, credential: Any, trusted_credential: Any
) -> None:
    ledger = RecoveryLedger()
    await asyncio.wait_for(
        stop_scenario(
            ledger,
            lambda ref: open_call(site, credential, trusted_credential, ref=ref, start=False),
        ),
        timeout=120,
    )
    assert ledger.failures(STOP_CHECKS) == []


async def test_a_wrong_expected_order_fails_the_order_check_on_the_fake_site(
    site: Any, credential: Any, trusted_credential: Any
) -> None:
    ledger = RecoveryLedger()
    await asyncio.wait_for(
        stop_scenario(
            ledger,
            lambda ref: open_call(site, credential, trusted_credential, ref=ref, start=False),
            expected_order=tuple(reversed(STOP_ORDER)),
        ),
        timeout=120,
    )
    assert ledger.results["stop.order_run"] is False
    assert "stop.order_run" in ledger.failures(STOP_CHECKS)
