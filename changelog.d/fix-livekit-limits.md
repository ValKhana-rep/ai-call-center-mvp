## Unreleased: limits on LiveKit calls (R2b)

- Every LiveKit API call of the call worker now has a time limit, so a stalled request can no
  longer freeze a call for minutes: revoke and mute 2 s, microphone grant 2 s with one retry,
  removal 2 s with three more tries outside the call's lock, room metadata 3 s, unpublishing the
  worker's own track 2 s, deleting the room 5 s with two more tries outside the lock.
- A handoff completes only after the server has confirmed the staff member's microphone grant.
  A grant that fails twice is revoked and the person removed (a request that timed out may have
  worked): during an admission the guest is back in the hold and nothing is committed; after the
  commit the guest goes back to the AI at once, with no reconnect grace; the call log still
  says the handoff happened, and the ticket's handoff status is cleared as when any staff member
  leaves.
- No second staff member gets the microphone before the first is shown to be silent.
- After a failed grant the AI is not heard until the staff member is shown to be silent; if that
  never happens the call ends.
- A late retry never removes or grants after a newer step for the same person, nor for a
  connection that a newer one has replaced.
- The spend guard's maximum duration counts from the connected call, not from the first AI
  session, so waiting for the guest no longer shortens it.
- A room-metadata write that fails is sent again (3 tries, always the newest state), so one API
  error no longer keeps a transfer from going live.
