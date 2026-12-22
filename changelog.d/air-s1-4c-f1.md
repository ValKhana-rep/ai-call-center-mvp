## Unreleased: S1-4c F1 clean endings (spend stop, provider error, bounded AI close)

- A spend-guard stop (the five guard stops) ends the call through the call state machine as the
  new input `spend.stop`: end reason `max_duration`, the model interrupted first, no goodbye line,
  and no model turn after the stop (queued lines and status notes are dropped). While connecting
  it ends like a failed start (no call log). The job's shutdown is only the backstop, used when the
  submit raises or the state is not ended within 10 s; it never cuts off a running finalization.
- A voice provider error with an open AI session ends the call as the new input `session.lost`:
  end reason and notice `provider_error`, logged `Failed`, the same final writes as a guest
  hang-up. Only the call's current session, not closed by the worker, counts; a late error of an
  old session never ends a call in the staff's part (transfer, staff hold).
- The AI session close has a 5 s limit (P-309). Past it the session is silenced before the call
  goes on, its close continues in a tracked task, its usage is charged once at the guard's worst
  case, and no second AI session starts while an old one could still speak.
- A keyed final write (reset, unanswered mark, re-notify) is sent once per check: the client's own
  transport retry can no longer send after the finalize window or after the escalation closed.
- Contract `acc-receptionist/1`: rows T06, C15 and C16 and vectors V42-V57 (86 rows, 57 vectors).
  Room metadata schema, call log status and the worker's end reasons gain `provider_error`. The
  server accepts `provider_error` only with its own line (apps/, separate PR); the worker's
  `call.ended` with that reason is refused until it is merged.
- Stated limitations (agent/README.md): no goodbye after a budget stop or a provider error (L-61);
  the C14 goodbye is probably cut (L-62); the 5 s close limit is reasoned from the pinned SDK and not
  measured against the live provider (L-63). L-4 and L-58 and L-60 are updated.
