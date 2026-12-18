"""Back-office round check functions (S3-7). Pure: no site, no network, no credentials, no files.

Sibling to `acc_voice_records.py`. The Council ruling for S3-7 is that this task supplies CHECK
FUNCTIONS only. The Hub-side collection that fills their inputs, and the preflight runner that
calls P-18 and P-19 (S2-9), are wired elsewhere. Flow question check (c) moved to S3-14.

Every function takes plain data the collector already read (dicts, lists, counts) and returns a
result dict:

    {"check": ID, "status": "PASS" | "FAIL", "failures": [codes], "counts": {...}}

Failure codes and counts carry NAMES and COUNTS only: no record bodies, no transcript content, no
environment values, no keys. Malformed input is a FAIL inside the result, except where a caller
passes an impossible argument (wrong principal set, naive/aware clock mix). Those raise ValueError
so a harness bug cannot read as a pass.

Checks:
  (a) check_kpi_ground_truth      AI Operations KPIs equal the snapshot diff (KPI = truth).
  (b) check_n8n_deliveries        AI Event Delivery rows delivered, none stuck, no lifecycle rows.
  (d) check_scheduled_jobs        Required scheduler jobs ran within their interval.
  (e) check_transcript_deny       Flow, Insights and n8n users are denied transcript reads.
                                  System Manager and Administrator are allowed readers (owner O7),
                                  so they are refused as samples here, never checked as denied.
  (f) check_no_email_queue        No Email Queue rows in the round window.
  P-18 check_p18_preflight        Flow daemon and pilot, scheduler, n8n health, Insights
                                  compliance, HD Ticket Types and SLA rows.
  P-19 check_p19_spend_lines      Flow OpenRouter spend line kept separate from the Wren Anthropic
                                  cap and the voice budget.

Preconditions:
  OC-6 (`Appointment.ai_cancelled_at`) must be installed on the site under test. Without it
  `appointments_cancelled` has no value, so check (a) fails closed and names the missing field.

`run_backoffice_checks(bundle)` runs all of them over one bundle and fails closed when a section is
missing.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, TypeGuard

STATUS_PASS = "PASS"  # noqa: S105 - a row status, not a password
STATUS_FAIL = "FAIL"

# (a) KPI-GT: the count KPIs that must equal the snapshot diff. Every name here must be supplied
# in the expected diff; a missing name is a FAIL, so the check cannot pass vacuously. The collector
# (S2-8/S2-9) must supply a snapshot diff for all five keys; omit an undiffable key, never zero it.
GROUND_TRUTH_KPIS: tuple[str, ...] = (
    "sessions_total",
    "call_logs",
    "tickets_created_by_ai",
    "bookings_committed",
    "appointments_cancelled",
)

# (b) n8n delivery states (ai_call_center.delivery, docs/12 section 4.1).
DELIVERED_STATE = "delivered"
DEAD_LETTER_STATE = "dead_letter"
STUCK_STATES: frozenset[str] = frozenset({"pending", "leased", "accepted", "retry_wait", "unknown"})
# Lifecycle telemetry is `AI Action Log` rows, action `call.lifecycle` (events contract, sec. 1).
# No `call.*` event may ever reach `AI Event Delivery`, so any such delivery row is a failure.
LIFECYCLE_EVENT_PREFIX = "call."
DEFAULT_MIN_DELIVERY_ROWS = 1

# (d) A job passes when its last run is at most its interval plus this grace (seconds). The grace
# covers the scheduler tick and the time the round check takes to read the job.
SCHEDULER_GRACE_SECONDS = 300  # a last run further in the future than this is clock skew (FAIL)

# (e) Transcript deny principals (labels for the three service and staff accounts sampled).
TRANSCRIPT_DENY_PRINCIPALS: tuple[str, ...] = ("flow", "insights", "n8n")
# Allowed transcript readers (owner O7). They are never sampled as denied, and sampling them is a
# programming error.
TRANSCRIPT_ALLOWED_READERS: frozenset[str] = frozenset({"System Manager", "Administrator"})

# P-18 rules: (fact key, rule kind). Kinds: "true" = must be True; "zero" = integer 0 (not a
# bool); "min1" = integer of at least 1.
P18_RULES: tuple[tuple[str, str], ...] = (
    ("flow_daemon_running", "true"),
    ("flow_pilot_enabled", "true"),
    ("scheduler_enabled", "true"),
    ("n8n_healthy", "true"),
    ("insights_assert_compliant_clean", "true"),
    ("insights_allow_download", "zero"),
    ("hd_ticket_types", "min1"),
    ("sla_rows", "min1"),
)

# P-19 spend lines: the Flow line must not share a ledger with any other budget line.
P19_FLOW_LINE = "flow_openrouter"
P19_OTHER_LINES: tuple[str, ...] = ("wren_anthropic", "voice")


def _result(check_id: str, failures: Sequence[str], counts: Mapping[str, int]) -> dict[str, Any]:
    return {
        "check": check_id,
        "status": STATUS_FAIL if failures else STATUS_PASS,
        "failures": sorted(failures),
        "counts": dict(counts),
    }


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_naive_site_time(value: object) -> datetime | None:
    """Parse a naive site-clock timestamp string (Frappe stores these). Anything else is None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return None if parsed.tzinfo is not None else parsed


def check_kpi_ground_truth(
    kpis: Mapping[str, object], expected: Mapping[str, object]
) -> dict[str, Any]:
    """(a) Every ground-truth KPI equals its snapshot diff. `kpis` are the report values; `expected`
    are the diffs the collector computed from the two snapshots."""
    failures: list[str] = []
    compared = 0
    for key in GROUND_TRUTH_KPIS:
        diff = expected.get(key)
        if not _is_int(diff):
            failures.append(f"no_snapshot_diff:{key}")
            continue
        report = kpis.get(key)
        if not _is_int(report) or report < 0:
            if key == "appointments_cancelled" and report is None:
                failures.append(f"kpi_not_a_count:{key} (OC-6 ai_cancelled_at not installed)")
            else:
                failures.append(f"kpi_not_a_count:{key}")
            continue
        compared += 1
        if report != diff:
            failures.append(f"kpi_mismatch:{key}")
    return _result("BO-a-kpi-ground-truth", failures, {"compared": compared})


def check_n8n_deliveries(
    rows: Sequence[Mapping[str, Any]], min_rows: int = DEFAULT_MIN_DELIVERY_ROWS
) -> dict[str, Any]:
    """(b) Every `AI Event Delivery` row in the round is `delivered`, none is stuck or dead, and no
    row carries a lifecycle event. Fewer than `min_rows` rows fails (a round with no n8n traffic
    must not pass by default)."""
    if not _is_int(min_rows) or min_rows < 0:
        raise ValueError("min_rows must be a non-negative integer")
    failures: list[str] = []
    delivered = stuck = dead = lifecycle = malformed = 0
    for index, row in enumerate(rows):
        name = row.get("name") if isinstance(row, Mapping) else None
        status = row.get("delivery_status") if isinstance(row, Mapping) else None
        event = row.get("event_type") if isinstance(row, Mapping) else None
        if not isinstance(name, str) or not isinstance(status, str) or not isinstance(event, str):
            malformed += 1
            failures.append(f"malformed_row:{index}")
            continue
        if event.startswith(LIFECYCLE_EVENT_PREFIX):
            lifecycle += 1
            failures.append(f"lifecycle_row:{name}")
        if status == DELIVERED_STATE:
            delivered += 1
        elif status == DEAD_LETTER_STATE:
            dead += 1
            failures.append(f"dead_letter:{name}")
        elif status in STUCK_STATES:
            stuck += 1
            failures.append(f"stuck:{status}:{name}")
        else:
            failures.append(f"unknown_state:{name}")
    if len(rows) < min_rows:
        failures.append(f"too_few_rows:{len(rows)}<{min_rows}")
    counts = {
        "rows": len(rows),
        "delivered": delivered,
        "stuck": stuck,
        "dead_letter": dead,
        "lifecycle": lifecycle,
        "malformed": malformed,
    }
    return _result("BO-b-n8n-deliveries", failures, counts)


def check_scheduled_jobs(
    jobs: Sequence[Mapping[str, Any]], expected_jobs: Sequence[str], now: datetime
) -> dict[str, Any]:
    """(d) Every expected scheduled job has a last run within its interval plus the grace.

    `now` and every `last_execution` are naive site-clock datetimes (Frappe storage). An aware
    `now` is a programming error and raises. Each job is a mapping with `name`, `last_execution`
    (naive timestamp string or None) and `interval_seconds` (positive int)."""
    if not isinstance(now, datetime) or now.tzinfo is not None:
        raise ValueError("now must be a naive site-clock datetime")
    by_name: dict[str, Mapping[str, Any]] = {}
    failures: list[str] = []
    for index, job in enumerate(jobs):
        name = job.get("name") if isinstance(job, Mapping) else None
        if not isinstance(name, str) or not name:
            failures.append(f"malformed_job:{index}")
            continue
        by_name[name] = job
    ran = 0
    for name in expected_jobs:
        entry = by_name.get(name)
        if entry is None:
            failures.append(f"job_missing:{name}")
            continue
        last = entry.get("last_execution")
        interval = entry.get("interval_seconds")
        if last is None:
            failures.append(f"never_ran:{name}")
            continue
        if not _is_int(interval) or interval <= 0:
            failures.append(f"bad_interval:{name}")
            continue
        last_run = _is_naive_site_time(last)
        if last_run is None:
            failures.append(f"bad_timestamp:{name}")
            continue
        age = (now - last_run).total_seconds()
        if age < -SCHEDULER_GRACE_SECONDS:
            failures.append(f"clock_skew:{name}")
        elif age > interval + SCHEDULER_GRACE_SECONDS:
            failures.append(f"overdue:{name}")
        else:
            ran += 1
    return _result(
        "BO-d-scheduled-jobs", failures, {"expected": len(expected_jobs), "ran_in_interval": ran}
    )


def check_transcript_deny(samples: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """(e) Each deny principal (flow, insights, n8n) was refused: `read_allowed` is False and
    `rows_visible` is 0. Principals must be exactly TRANSCRIPT_DENY_PRINCIPALS. A reader from
    TRANSCRIPT_ALLOWED_READERS in the sample set raises, because owner O7 allows those roles to
    read, so a deny sample for them is meaningless."""
    readers = sorted(TRANSCRIPT_ALLOWED_READERS.intersection(samples))
    if readers:
        raise ValueError("allowed transcript readers are not sampled as denied (owner O7)")
    unexpected = sorted(set(samples) - set(TRANSCRIPT_DENY_PRINCIPALS))
    if unexpected:
        raise ValueError("transcript deny sample has an unexpected principal label")
    failures: list[str] = []
    for principal in TRANSCRIPT_DENY_PRINCIPALS:
        sample = samples.get(principal)
        if not isinstance(sample, Mapping):
            failures.append(f"sample_missing:{principal}")
            continue
        allowed = sample.get("read_allowed")
        rows = sample.get("rows_visible")
        if not isinstance(allowed, bool) or not _is_int(rows):
            failures.append(f"malformed_sample:{principal}")
            continue
        if allowed:
            failures.append(f"transcript_readable:{principal}")
        if rows != 0:
            failures.append(f"transcript_rows_visible:{principal}:{rows}")
    counts = {"principals": len(TRANSCRIPT_DENY_PRINCIPALS)}
    return _result("BO-e-transcript-deny", failures, counts)


def check_no_email_queue(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """(f) The round window holds no Email Queue rows. Each row is named in the failures."""
    failures: list[str] = []
    for index, row in enumerate(rows):
        name = row.get("name") if isinstance(row, Mapping) else None
        if not isinstance(name, str) or not name:
            failures.append(f"malformed_row:{index}")
            continue
        failures.append(f"email_queue_row:{name}")
    return _result("BO-f-email-queue", failures, {"rows": len(rows)})


def check_p18_preflight(facts: Mapping[str, Any]) -> dict[str, Any]:
    """P-18: Flow daemon and pilot on, scheduler on, n8n healthy, Insights compliance clean with
    `allow_download` 0, and HD Ticket Types and SLA rows present. Each fact is named in the
    failures when it is missing or wrong."""
    failures: list[str] = []
    for key, kind in P18_RULES:
        if key not in facts:
            failures.append(f"missing:{key}")
            continue
        value = facts[key]
        if kind == "true":
            ok = value is True
        elif kind == "zero":
            ok = _is_int(value) and value == 0
        else:
            ok = _is_int(value) and value >= 1
        if not ok:
            failures.append(f"failed:{key}")
    return _result("P-18", failures, {"facts": len(P18_RULES)})


def check_p19_spend_lines(lines: Mapping[str, Any]) -> dict[str, Any]:
    """P-19: the Flow OpenRouter spend line exists and shares no ledger with the Wren Anthropic cap
    or the voice budget. `lines` maps a line label to its ledger identifier. Ledger identifiers are
    never copied into the result."""
    failures: list[str] = []
    for label in (P19_FLOW_LINE, *P19_OTHER_LINES):
        if label not in lines:
            failures.append(f"missing_line:{label}")
        elif not isinstance(lines[label], str) or not lines[label]:
            failures.append(f"malformed_line:{label}")
    flow_ledger = lines.get(P19_FLOW_LINE)
    if isinstance(flow_ledger, str) and flow_ledger:
        for other in P19_OTHER_LINES:
            if lines.get(other) == flow_ledger:
                failures.append(f"shared_ledger:{P19_FLOW_LINE}:{other}")
    return _result("P-19", failures, {"lines": len(lines)})


def run_backoffice_checks(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """Run every check over one bundle. A missing section, or input the checks refuse, is a FAIL for
    that check, never a skip. Expected keys of `bundle`:

      kpis                {"kpis": {...}, "expected": {...}}
      n8n_rows            [delivery rows]
      scheduled           {"jobs": [...], "expected_jobs": [...], "now": naive datetime}
      transcript_samples  {principal label: {"read_allowed": bool, "rows_visible": int}}
      email_queue_rows    [rows]
      preflight_facts     {fact key: value}
      spend_lines         {line label: ledger id}
    """
    results: list[dict[str, Any]] = []

    def run(check_id: str, section: str, call: Any) -> None:
        if section not in bundle:
            results.append(_result(check_id, [f"section_missing:{section}"], {}))
            return
        try:
            results.append(call(bundle[section]))
        except (ValueError, TypeError, KeyError, AttributeError):
            results.append(_result(check_id, [f"invalid_input:{section}"], {}))

    run(
        "BO-a-kpi-ground-truth",
        "kpis",
        lambda s: check_kpi_ground_truth(s["kpis"], s["expected"]),
    )
    run("BO-b-n8n-deliveries", "n8n_rows", check_n8n_deliveries)
    run(
        "BO-d-scheduled-jobs",
        "scheduled",
        lambda s: check_scheduled_jobs(s["jobs"], s["expected_jobs"], s["now"]),
    )
    run("BO-e-transcript-deny", "transcript_samples", check_transcript_deny)
    run("BO-f-email-queue", "email_queue_rows", check_no_email_queue)
    run("P-18", "preflight_facts", check_p18_preflight)
    run("P-19", "spend_lines", check_p19_spend_lines)
    status = STATUS_PASS if all(r["status"] == STATUS_PASS for r in results) else STATUS_FAIL
    return {"status": status, "checks": results}
