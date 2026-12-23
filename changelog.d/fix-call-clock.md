## Unreleased: the call clock starts at zero

- The worker's call clock now counts from the creation of the call's LiveKit adapter, a moment
  before the call's state machine is made. Before, it gave the host's uptime, and the call state
  machine reads its timers as times on that clock: on a host that had been up for more than 130
  seconds, the first input of a call ended it at once as `no_show`.
- The connect timeout is armed as the call is set up, so a call that nobody joins ends 130 seconds
  after its clock starts. Before, its timer was armed only by the first input.
