## Unreleased: limits on LiveKit calls (R2b)

- A call whose job shuts down before the final writes now still sends the unanswered mark and the
  live-call clear for an open escalation.
- Every LiveKit API call of the call worker now has a time limit, so a stalled request can no
  longer freeze a call for minutes: revoke and mute 2 s, microphone grant 2 s with one retry,
  removal 2 s with three more tries outside the call's lock, room metadata 3 s, unpublishing the
  worker's own track 2 s, deleting the room 5 s with two more tries outside the lock.
- A microphone grant that fails twice counts as the staff member having left (during an admission:
  a failed admission). The worker also revokes and removes, because a request that timed out may
  have worked.
- A late retry never removes or grants after a newer step for the same person.
- A worker that loses its room now ends the call at once (`room.lost`, reason `provider_error`),
  also during a staff call, and deletes the room, so the guest is not left alone in it.
- The spend guard's maximum duration counts from the connected call, not from the first AI
  session, so waiting for the guest no longer shortens it.
- A room-metadata write that fails is sent again (3 tries, always the newest state), so one API
  error no longer keeps a transfer from going live.
