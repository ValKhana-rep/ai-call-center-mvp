## Unreleased: a worker reconnect is not a leave; a lost room ends the call (R2b)

- A worker that loses its room now ends the call at once (`room.lost`, reason `provider_error`),
  also during a staff call, and deletes the room, so the guest is not left alone in it.
- A full reconnect of the worker is no longer read as everybody leaving. A leave with no reason
  waits 0.5 s, nobody counts as gone while the worker is away, and the new list decides when it is
  back. The call ends after 60 s without a connection.
- The disconnect of a planned shutdown is no lost room.
- A handoff commit that arrives after the staff member has left returns the guest to the AI (row
  T34), instead of leaving them in the hold.
- A failed grant whose first step was answered asks for no second removal, so the silence check is
  not used up.
