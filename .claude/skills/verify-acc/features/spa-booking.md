# AH-04: spa booking

Status: **proven** by the lane test `agent/lane/test_ah04_lane.py`
(`test_ah04_lane_books_over_the_real_frappe_site`). The lane runs it in the `acc-lane` CI job.

## What the lane drives

One call from a caller to the spa, with the real HTTP transport to the Frappe site:

1. Start the call session (`runtime.start()`).
2. The caller gives the seeded contact's email. `verify_customer` runs, the lane's inbox person reads
   the code from the simulated test inbox, and the lane types it, so the trusted runtime
   enters the `verified` state. See `caller-verification.md`.
3. `find_slots` for the service `sunrise-sound-bath`, on a weekday two calendar days ahead in the
   business time zone (`America/Jamaica`). A weekend date moves to Monday. The date is picked from
   the current time when the test starts.
4. `propose_booking` with action `book` for the first slot returned. The proposal must be `committed`.
5. The harness directly approves the pending confirmation. Browser UI is outside this check.
6. `book` for the same slot. The booking must be `committed`.
7. The call ends. The end is replayed with the same key and body, and must add no second comment. A
   `log_call` after the start is refused as `policy_refused`.
8. The records are read back as Administrator.
9. A second, fresh call checks the ticket path: an end with an unknown ticket is refused (nothing is
   written), then the same key without the ticket commits.

The first `book` response is dropped once by `FaultOnceTransport`. The client's single retry must
resend the same `Idempotency-Key`.

## What is checked

The ids below are the verdict check ids, as the test asserts them. The complete list is
`REQUIRED_CHECKS` in `test_ah04_lane.py`; a recorded check that is not ok also fails the run.

| Check id | Asserts |
| --- | --- |
| `seed.contact` | Exactly one Contact has the seeded email. Any other count gives `seed_missing:contact (N)`. |
| `seed.time_zone` | System Settings `time_zone` is `America/Jamaica`. |
| `session.started` | `runtime.start()` returns true. |
| `verify.entered` | The trusted runtime enters the state `verified`. |
| `inbox.admin_refused` | `verification.list_test_messages` answers Administrator with HTTP 403. |
| `inbox.ai_refused` | `verification.list_test_messages` answers the AI receptionist with HTTP 403. |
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
| `call_log.status` | That TP Call Log is `Completed`. |
| `call_log.ended` | The writer's end reached `ended` with the end parameters recorded. |
| `call_log.replay_no_second_comment` | The replayed end adds no second comment to the TP Call Log. |
| `call_log.log_call_refused` | A `log_call` after the start answers `rejected` with `policy_refused`. |
| `call_log.ticket_refused` | An end with an unknown ticket answers `rejected` with `policy_refused` (second call). |
| `call_log.end_replay` | The replayed end answers committed. Recorded, but not in `REQUIRED_CHECKS`; a not-ok value still fails the run. |
| `call_log.ticket_retry_committed` | The same end key without the ticket commits, and the TP Call Log is `Completed`. |
| `crm_call_log.count` | Exactly one CRM Call Log named `AI-CRM-CALL-<AI Session name>` exists. |
| `crm_call_log.placeholders` | Its `from` and `to` are both `0` (no real number). |

A count of 2 on `appointment.count` is how a retry that committed twice would show up.

## Verdict

PASS needs every id in `REQUIRED_CHECKS` present and `ok`, and no failed check. The first failed check
ID is kept as `first_failure`. `incomplete` appears only when checks are missing and no failure was
recorded. See `SKILL.md` for the verdict format.

## Not covered here

- The full `ah-check` (lifecycle events and the transcript). Not wired in this lane yet.
- The dining request ticket. See `dining-request-ticket.md`.
- Other slot services and other caller identities.
