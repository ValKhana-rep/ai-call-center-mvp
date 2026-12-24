## Unreleased: what was left before live calls (R2b)

- The backstop of a spend stop or a provider error now waits 20 s (was 10 s), longer than the
  longest steps of a healthy call. A stuck call may live up to 10 s longer after a spend stop.
- The shutdown settles the call first, tries each write once and a failed one once more after the
  room deletion, and now also sends the unanswered mark and the live-flag clear, also after a
  lost room.
- A lost room's stalled deletion delays no record.
- While the worker drains, a new guest call is refused (503).
- A person who must not be in the room is asked to be removed again every second.
- A given-up staff token check, or a finalization that reports late, no longer cuts off the end of
  a call.
- A second connection drop before the staff microphone is subscribed again no longer starts the AI
  beside them.
- No note about an older refused admission once a newer one exists.
