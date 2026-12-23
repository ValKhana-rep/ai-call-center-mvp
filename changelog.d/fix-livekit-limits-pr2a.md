## Unreleased: handoff and grant faults (R2b part 2a)

- A short LiveKit fault no longer ends a call: 2 s lie between the recovery tries.
- A completion that commits while the staff member's new connection fails to get the microphone no
  longer leaves the guest in a hold while the record says transferred.
- A person whose admission ended (refused, diverged, expired) is removed before the AI is
  released. One who has left delays nothing; a mute delays nothing only when the microphone was
  never on or was taken back for certain. A release that has to wait is kept until it is made.
- While the staff member is live, an unanswered completion keeps the AI held until the next round;
  the model is told an outcome only when the AI can speak.
- While the worker reconnects, the handoff keeps the AI held and sends nothing. The floor check
  counts a cached mute as silent, as before, and also an answered revoke or removal.
- A late leave notice of a replaced connection no longer blocks the next resume.
