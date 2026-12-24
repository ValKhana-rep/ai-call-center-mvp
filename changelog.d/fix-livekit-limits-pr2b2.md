## Unreleased: what was left before live calls (R2b)

- The backstop of a spend stop or a provider error now waits 20 s (was 10 s), longer than the
  longest steps of a healthy call. A stuck call may live up to 10 s longer after a spend stop.
