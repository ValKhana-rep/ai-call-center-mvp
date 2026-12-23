## Unreleased: a worker reconnect is not a leave; a lost room ends the call (R2b)

- A worker that loses its room now ends the call at once (`room.lost`, reason `provider_error`),
  also during a staff call, and deletes the room, so the guest is not left alone in it.
