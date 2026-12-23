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
- The AI session close has two windows (P-309, review round 2 P4). A close still open after 3 s is
  silenced (input and output off) and the call goes on while the close continues in a tracked task;
  a close still open after 8 s in total counts as missing, and its usage is charged once at the
  guard's worst case. A close that ends between 3 s and 8 s is measured normally. A close that
  raises is not a finished close: the session is silenced and its usage is missing for good. No
  second AI session starts while an old one could still speak.
- A recovery session does not start, and is never adopted, once the call has ended or is stopping.
  A start that was running then is silenced and closed, and its usage is measured or charged
  (L-71).
- A worst-case charge past the spend ceiling stops the call when another AI session is open. No
  new session starts once the ceiling rule holds; the call then ends through `spend.stop`.
- A model session start that raises after the SDK began is cleaned up by the worker (the SDK
  closes nothing then), its usage is missing and charged once, and a retry starts only when it is
  silenced or gone (L-73).
- A first session start that raises ends the call also when the caller is already connected
  (`provider_error`); before, the caller heard silence until the call limit.
- A charge past the ceiling during the staff part silences the AI sessions at once.
- While staff have the call, no stop of an AI session ends it (spend ceiling, turn limit, missing
  usage, context breach): the AI is silenced at once and the stop is remembered. It ends the call
  when the call would go back to an AI. The duration limit still ends a staff call (L-72).
- A keyed final write (reset, unanswered mark, re-notify) is sent once per check: the client's own
  transport retry can no longer send after the finalize window or after the escalation closed.
- Contract `acc-receptionist/1`: rows T06, C15 and C16 and vectors V42-V57 (86 rows, 57 vectors).
  Room metadata schema, call log status and the worker's end reasons gain `provider_error`. The
  server accepts `provider_error` only with its own line (apps/, separate PR); the worker's
  `call.ended` with that reason is refused until it is merged.
- Stated limitations (agent/README.md): no goodbye after a budget stop or a provider error (L-65);
  the C14 goodbye is probably cut (L-66); the 3 s silence window and the 8 s close limit are reasoned
  from the pinned SDK and not measured against the live provider (L-67). L-4 and L-58 and L-60 are
  updated.
