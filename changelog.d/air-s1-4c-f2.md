## Unreleased: caller's channel after a recovery, and bookings after a recovery (S1-4c F2)

- The caller's RPC methods (state, code, choice) are registered once per call. Each request is answered by the AI session
  the supervisor has adopted, and by no other: a session still starting, a closed one, staff on the call, a hold and a
  recovery that is starting get "nothing pending" with no server call.
- A status about a code or a choice is not told to a session that is no longer the call's AI; "verified" still is.
- The recovery seed says that availability must be checked again before a booking is proposed, and that bookings already
  made still stand (look them up). A booking that committed earlier in the call, or was sent and whose outcome is not
  settled at the close (or whose store cannot be read, or whose close raised or was cancelled), gets a booking line that
  says so and asks for a look-up first. Only an offer that was never sent is "not confirmed; propose it again".
- A recovery start that returns after its timeout can no longer move the call on without an AI: the claim is read again
  after the due timers, inside the same input (P-327).
- The silence keep-alive of a held session stops when that session's close begins, not only when its close event fires
  (P-329).
- Spend guard: a generation opened after a held-back stop is interrupted again; the input and output switches are
  independent (P-330 a, b).
- A recovery session is pending until the state machine accepts its `recovery.ready`; only then does it become the
  call's AI, so the call never has two adopted AI sessions. A timeout, an end or a shutdown that comes first silences,
  closes and counts it. If switching its audio off raises, it can be heard until its close ends (L-81). A first session
  whose start returns after the end is closed too.
- The cleanup of a start that raised no longer cancels a slow RoomIO close; the track is unpublished without waiting
  for it (P-332).
- An AI session whose spend guard cannot be bound never runs: it is silenced, closed and counted as missing usage. A
  recovery start counts as failed and is retried as usual; a first start ends the call.
- A recovery start that fails just after its deadline spends one attempt, not two: the failure is read again after the
  due timers, so the call no longer ends before its own retry ran (P-335).
