# Guard stop with a pending escalation

Status: **partly driven**. Test: `agent/lane/test_s14c_f1_stop_lane.py`
(`test_a_guard_stop_with_a_pending_escalation_ends_in_row_order`).

## What the lane drives

- The real `CallSupervisor` state machine: the call connects, asks for a person (live, two recipients),
  and then the test submits a spend-guard stop event.
- The supervisor's own finalization runs the end writes. The lane records the order they ran in (names
  only, consecutive repeats counted once) and compares it with `STOP_ORDER`.
- Afterwards it checks that the escalation is marked and cleared, the call log ends, the transcript is
  stored, and the session ends.

## Still fake

- The supervisor's non-database ports are stubs: no room, no participant removal, no LiveKit, no audio. The
  floor and the lifecycle are no-ops. The `frappe.*` effects are not stubs: they go to the worker's real
  handlers and to the real site.
- The stop is injected by the test, not a real spend.
- The clock and the sleeps are real. The scenario has a 60-second window (`STOP_WINDOW_S`).
- The normal suite runs the same scenario against a contract fake
  (`agent/tests/test_s14c_f1_stop_lane_fake.py`), so the write order is also checked there.

Required ids: `STOP_CHECKS` in `test_s14c_f1_stop_lane.py`.
