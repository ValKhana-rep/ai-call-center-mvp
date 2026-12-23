# ACC verification lane: features

Index of the feature files for the ACC verification lane (`agent/lane/`, job `acc-lane`). Each file
says what the lane drives and what it checks, and what is still fake. Status meanings:

- **proven**: the lane drives this path and asserts it in its test module under `agent/lane/`.
- **partly driven**: the lane drives some steps of this feature, and the rest is not driven yet, or is
  stubbed as the feature file says.
- **not driven yet**: no lane step touches this feature.

| File | Status | Notes |
| --- | --- | --- |
| `spa-booking.md` | proven | AH-04: verify, find, propose, confirm, book, end, read-back. Lane-owned checks only. The only scenario that writes the verdict file. |
| `caller-verification.md` | partly driven | Only the verified path of AH-04 is driven. Other cases are not driven yet. |
| `staff-handoff.md` | partly driven | Ask, live, claim, complete, a hold capability and the clear. No audio, no room; the supervisor is a stub. |
| `recovery-after-escalation.md` | partly driven | An unanswered recovery and a staff-left reset. The admission close is the test's. |
| `guard-stop-pending-escalation.md` | partly driven | A guard stop through the real supervisor state machine, with stub ports. |
| `dining-request-ticket.md` | not driven yet | The current lane does not exercise `request_table` or full `ah-check`. |
