# ACC verification lane: features

Index of the feature files for the ACC verification lane (`agent/lane/`, job `acc-lane`). Each file
says what the lane drives and what it checks. Status meanings:

- **proven**: the lane drives this path and asserts it in `agent/lane/test_ah04_lane.py`.
- **partly driven**: the lane drives some steps of this feature, and the rest is not driven yet.
- **not driven yet**: no lane step touches this feature.

| File | Status | Notes |
| --- | --- | --- |
| `spa-booking.md` | partly driven | AH-04: find and read-back of the call. Verify, propose, book are `not_run` (BL-01). |
| `caller-verification.md` | partly driven | Only the challenge is started; code entry is `not_run`. |
| `dining-request-ticket.md` | not driven yet | The current lane does not exercise `request_table` or full `ah-check`. |
