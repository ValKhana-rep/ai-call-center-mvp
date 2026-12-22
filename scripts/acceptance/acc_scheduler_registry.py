"""Registry of every ai_call_center scheduler_events hook (S3-13).

tests/test_scheduler_registry.py fails when hooks.py and this registry differ in either direction,
so adding, removing or re-timing a scheduled job needs an entry here in the same change.
Back-office acceptance checks (S3-7, BO-d) can take their expected job list from SCHEDULED_JOBS.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True)
class ScheduledJob:
    """One scheduler_events entry: dotted handler path, hooks.py frequency key, nominal interval."""

    path: str
    frequency: str
    interval_seconds: int
    purpose: str


SCHEDULED_JOBS: Final[tuple[ScheduledJob, ...]] = (
    ScheduledJob(
        path="ai_call_center.seeding.ensure_holiday_list",
        frequency="daily",
        interval_seconds=86400,
        purpose="Keep the business holiday list present.",
    ),
    ScheduledJob(
        path="ai_call_center.callback_details.purge",
        frequency="daily",
        interval_seconds=86400,
        purpose="Empty the caller's name and number 30 days after saving or 7 after resolution.",
    ),
    ScheduledJob(
        path="ai_call_center.management.sweep_proposals",
        frequency="hourly",
        interval_seconds=3600,
        purpose="NOD-02c: expire or revoke lapsed management proposals, with audit.",
    ),
    ScheduledJob(
        path="ai_call_center.delivery.run_scheduled",
        frequency="* * * * *",
        interval_seconds=60,
        purpose="AUTO-02: lease expiry, reconcile and due retries of outbound events.",
    ),
    ScheduledJob(
        path="ai_call_center.staff_sessions.retry_pending",
        frequency="* * * * *",
        interval_seconds=60,
        purpose="SEC-02d: repeat a staff-session revocation that did not complete.",
    ),
    ScheduledJob(
        path="ai_call_center.api.calls.clear_stale_live",
        frequency="*/5 * * * *",
        interval_seconds=300,
        purpose="S1-9: clear stale customer-on-the-line flags (acc_call_live).",
    ),
    ScheduledJob(
        path="ai_call_center.flow_watchdog.check_flow_daemon",
        frequency="*/5 * * * *",
        interval_seconds=300,
        purpose="S1-14: Flow daemon health alarm; starts nothing and never raises.",
    ),
)


def scheduled_job_paths() -> tuple[str, ...]:
    """Dotted handler paths of every registered job, in registry order."""
    return tuple(job.path for job in SCHEDULED_JOBS)
