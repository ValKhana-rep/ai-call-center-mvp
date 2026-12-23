## Unreleased: the call clock starts at zero

- The worker's call clock now counts from the start of the call. Before, it gave the host's uptime,
  and the call state machine reads its timers as times on that clock: on a host that had been up
  for more than 130 seconds, the first input of a call ended it at once as `no_show`.
- The connect timeout is armed when the call starts, so a call that nobody joins ends after 130
  seconds. Before, its timer was armed only by the first input.
