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
