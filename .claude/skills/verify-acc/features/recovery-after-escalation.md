# Recovery after an unanswered escalation, and a staff-left reset

Status: **partly driven**. Tests: `agent/lane/test_s14c_unanswered_lane.py`, two functions:
`test_recovery_after_an_unanswered_escalation_over_the_real_frappe_site` and
`test_recovery_after_a_staff_left_reset_over_the_real_frappe_site`.

## What the lane drives

Unanswered (the first test):

- A live escalation, and a staff grant taken before the recovery.
- The test closes admissions (its stand-in for the T31 step). The worker's real
  `frappe.reset_after_recovery` and `frappe.mark_unanswered` handlers then run.
- The grant must stop working: `join_view` answers 404 `not_found`, a new grant answers 403
  `policy_refused`, and the earlier token is revoked.
- The HD Ticket reads `requested` with type `callback`, with exactly one open ToDo. A replayed reset adds
  no second ToDo.

Staff left (the second test):

- The reset with reason `staff_left` clears the pending status. A new grant answers 404 `not_found`, no new
  AI Handoff Grant row is written, and the HD Ticket status is empty.

## Still fake

- The admission close is the test's, not the supervisor's. The supervisor is a stub.
- No room and no audio.

Required ids: `REQUIRED_CHECKS` and `CLEARED_CHECKS` in `test_s14c_unanswered_lane.py`.
