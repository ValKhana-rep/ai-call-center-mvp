# AH-04: spa booking

Status: **partly driven** by the lane test `agent/lane/test_ah04_lane.py`
(`test_ah04_lane_books_over_the_real_frappe_site`). The lane runs it in the `acc-lane` CI job.

Since BL-01 the lane cannot read the verification code (`verification code read needs a test-inbox
identity, parked by the owner`). Steps 4 to 6 and their checks are recorded as `not_run`; the code for
them stays in the test. A lane PASS is not booking evidence.

## What the lane drives

One call from a caller to the spa, with the real HTTP transport to the Frappe site:

1. Start the call session (`runtime.start()`).
2. The caller gives the seeded contact's email. `verify_customer` runs and starts the challenge. Entering
   the code (state `verified`) is not run.
3. `find_slots` for the service `sunrise-sound-bath`, on a weekday two calendar days ahead in the
   business time zone (`America/Jamaica`). A weekend date moves to Monday. The date is picked from
   the current time when the test starts.
4. `propose_booking` with action `book` for the first slot returned. The proposal must be `committed`.
5. The harness directly approves the pending confirmation. Browser UI is outside this check.
6. `book` for the same slot. The booking must be `committed`.
7. The call is closed. The records are read back as Administrator.

The first `book` response is dropped once by `FaultOnceTransport`. The client's single retry must
resend the same `Idempotency-Key`.

## What is checked

These are the verdict check ids, as the test asserts them.

| Check id | Asserts |
| --- | --- |
| `seed.contact` | Exactly one Contact has the seeded email. Any other count gives `seed_missing:contact (N)`. |
| `seed.time_zone` | System Settings `time_zone` is `America/Jamaica`. |
| `session.started` | `runtime.start()` returns true. |
| `verify.entered` | The trusted runtime enters the state `verified`. |
| `find.slot_found` | `find_slots` returns at least one slot. |
| `find.timezone` | The `find_slots` data reports `America/Jamaica`. |
| `propose.committed` | `propose_booking` returns status `committed`. |
| `booking.committed` | `book` returns status `committed`. |
| `book.retry_same_key` | The first `book` response was dropped, and `booking.book` was sent exactly twice with the same `Idempotency-Key`. |
| `appointment.count` | Exactly one Appointment has `ai_service_code` `sunrise-sound-bath` and the slot's start time as `scheduled_time` (site time zone, naive). Status is not filtered here. |
| `appointment.status` | That Appointment's status is `Open`. |
| `appointment.operation` | The Appointment's `ai_operation` names exactly one AI Operation row. The test does not compare it with the operation id from the response. |
| `event.duration` | The linked Event's length in minutes equals the slot's `ends_at` minus `starts_at`. |
| `session.count` | Exactly one AI Session has this run's `external_session_ref`. |
| `call_log.count` | Exactly one TP Call Log named `AI-CALL-<AI Session name>` exists. |

A count of 2 on `appointment.count` is how a retry that committed twice would show up.

## Verdict

PASS needs all 15 checks above present, each `ok` or `not_run`. `verify.entered`, `propose.committed`,
`booking.committed`, `book.retry_same_key`, `appointment.*` and `event.duration` are currently `not_run`
and a PASS does not cover them. The first failed check ID is kept as
`first_failure`. `incomplete` appears only when checks are missing and no failure was recorded. See `SKILL.md` for the verdict format.

## Not covered here

- The full `ah-check` (lifecycle events, CRM Call Log, transcript). Not wired in this lane yet.
- The dining request ticket. See `dining-request-ticket.md`.
- Other slot services and other caller identities.
