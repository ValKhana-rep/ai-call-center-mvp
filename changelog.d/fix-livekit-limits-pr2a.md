## Unreleased: handoff and grant faults (R2b part 2a)

- A short LiveKit fault no longer ends a call: 2 s lie between the recovery tries.
- A completion that commits while the staff member's new connection fails to get the microphone no
  longer leaves the guest in a hold while the record says transferred.
- A person whose admission ended (refused, diverged, expired) is removed before the AI is
  released; one who has left or muted delays nothing.
- A late leave notice of a replaced connection no longer blocks the next resume.
