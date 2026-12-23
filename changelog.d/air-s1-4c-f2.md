## Unreleased: caller's channel after a recovery, and bookings after a recovery (S1-4c F2)

- The caller's RPC methods (state, code, choice) are registered once per call. Each request is answered by the AI session
  the supervisor has adopted, and by no other: a session still starting, a closed one, staff on the call, a hold and a
  recovery that is starting get "nothing pending" with no server call.
- A status about a code or a choice is not told to a session that is no longer the call's AI; "verified" still is.
- The recovery seed says that availability must be checked again before a booking is proposed. When a booking, change or
  cancellation was sent and not settled at the close (or its store cannot be read), the booking line says it may already
  have been made and must be looked up first.
- A recovery start that returns after its timeout can no longer move the call on without an AI (P-327).
- The silence keep-alive of a held session stops when that session's close begins, not only when its close event fires
  (P-329).
- Spend guard: a generation opened after a held-back stop is interrupted again; the input and output switches are
  independent (P-330 a, b).
