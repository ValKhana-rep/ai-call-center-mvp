## Unreleased: call logs at connect and at the true end; calls.log_call retired (S1-4c PR C)

- At `call.connected` the worker calls `calls.start_call_log` (key `start-<call_key>`): the call's
  `TP Call Log` and `CRM Call Log` are created `In Progress`. The write is a tracked task and never
  holds the call's serial queue.
- In the `ended` finalization, before `session.end_session`, the worker calls
  `calls.end_call_log` (key `end-<call_key>`) once: status `Completed` for the guest hang-up, staff
  hang-up and max-duration ends, `Failed` for the other ends and for a call that never reached
  `ended`. The end is retried with the same key and the same body until confirmed. A lost end is
  audited by name and leaves the rows `In Progress` (limitation L-58 in `agent/README.md`).
- `calls.log_call` is no longer sent or published by the worker; the server keeps it, and refuses it
  after a start (`call_already_logged`). The outcome of the call log and of `end_session` is the same
  (frozen once per call).
- Nothing new is stored about an unverified caller: the end carries the same fixed summary as before,
  and the receiver is only the staff user of a committed handoff.
- The voice harness watches the committed `calls.end_call_log` record (not `calls.log_call`) for the
  call-log write before it stops the worker; its README and record checks describe the start and end.
