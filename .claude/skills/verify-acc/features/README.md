# ACC verification lane: features

Index of the feature files for the ACC verification lane (`agent/lane/`, job `acc-lane`). Each file
says what the lane drives and what it checks. Status meanings:

- **proven**: the lane drives this path and asserts it in `agent/lane/test_ah04_lane.py`.
- **partly driven**: the lane drives some steps of this feature, and the rest is not driven yet.
- **not driven yet**: no lane step touches this feature.

| File | Status | Notes |
| --- | --- | --- |
| `spa-booking.md` | proven | AH-04: verify, find, propose, confirm, book, read-back. Lane-owned checks only. |
| `caller-verification.md` | partly driven | Only the verified path of AH-04 is driven. Other cases are not driven yet. |
| `dining-request-ticket.md` | not driven yet | The lane does not drive this. Full `ah-check` and the ticket come in a later lane PR. |
