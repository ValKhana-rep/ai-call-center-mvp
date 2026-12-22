## Unreleased: S1-4c PR B: recovery reset, re-notify and unanswered mark on the worker

- After a recovery to the AI, the worker closes the current escalation: it stops further activation
  requests for it and writes `handoff.reset_after_recovery` (key `reset-<call_key>-<n>`) with the
  reason of the row. The write runs in a tracked task; the call never waits for Frappe.
- The finalizer waits for an in-flight reset and unanswered mark before `end_session`, within the
  finalize window (call-state.md section 4 lists the reset).
- Unanswered escalations are marked with `call_notify.mark_unanswered` (key `unanswered-<call_key>-<n>`).
  At the end of a call the mark is written only when nobody joined and it is not marked yet.
- The re-notify after 30 s is sent with key `renotify-<call_key>-<n>` once the metadata of its epoch is
  written. A `not_live` answer is logged as `renotify.skipped` and is not retried.
- The AI promises a callback only when the caller was verified and the callback record is confirmed
  saved within 3 s. Otherwise the caller hears a line that promises nothing and asks for no name or
  number.
- A warm transfer while one is pending (or while a person is on the call, or a recovery is under way)
  is refused before any Frappe call, with `escalation_unavailable` to the model.
- Deployment: the previous slice (#187, S1-4c PR A) must not be deployed to a site or worker that
  runs calls without this slice.
- The default is unchanged (`HANDOFF_ENDPOINT_ENABLED` is off unless set). Website calls set
  `GUEST_TOKEN_ENABLED`, which requires `HANDOFF_ENDPOINT_ENABLED=true` (`load_guest_token_settings`
  in `agent/src/receptionist/config.py`), so the handoff runs wherever website calls run.
- Fix round 1: a second warm transfer in the same turn is refused with `escalation_unavailable` and no
  Frappe request (the warm path runs under one lock per call); an escalation that was already reset is
  no longer marked `guest_left` at the end of the call; a callback line that waited for its record
  speaks nothing if the floor or the state moved; the finalizer's settle of an in-flight reset or mark
  is run immediately before `end_session` with the whole remaining window (fix round 2).
- Fix round 2: a recovery before the transfer finishes. The hold release of T31 and T61 raises
  `recovery.ready` once it is done (when it fails, the held session is closed and `recovery.failed`
  is raised, so two AI sessions are never in the room), so the call reaches ai_active and
  speaks its recovery line; before this, the call stayed in `ai_recovery`.
- Security review: the activation is sent once per check of the admissions (the client's own transport
  retry is off for it); a hold release that fails leaves the AI silent and the hold on; no reset or
  mark is sent after the finalize window has closed during a retry pause.
- Known window (L-60): while Frappe is unreachable at the T31 recovery, a staff member holding a grant
  from before the recovery is refused by the worker (403 `refused` on the staff page) and the reset
  waits for Frappe. See agent/README.md.
