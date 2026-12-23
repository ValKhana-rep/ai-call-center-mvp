## Unreleased: the call clock's endings are tested on the real clock

- The tests of a call that nobody joins now run the real entrypoint, supervisor and adapter, and
  check that the call settles once and deletes its room once, also after the job has shut down. A
  failure that is only logged and audited, such as a failed effect, write or room deletion, now
  fails them. Tests only: the worker is unchanged.
- The tests also pin that a join at the connect deadline is too late, that a join stamped just
  before the deadline still wins behind a slow step, and that a connect timeout during the first
  model session's start ends the call once and closes that session if it starts late.
