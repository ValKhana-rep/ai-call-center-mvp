## Unreleased: comment and docs corrections after #158 (polish)

- Corrected stale comments and docstrings so they match the code: the voice harness round sub-cap (enforced on every round), the AH minutes charge (not capped at the reservation), the staff token mint (no publish right; the worker grants the microphone), and the `join_eligible` docstring (no `join_view` reader). No code changed.
- Fixed the harness README per-call deadline (the scenario's `max_seconds`, 360-600 s for AH scenarios) and split the S1-8w call-transcript paragraph out of the agent README's transcripts bullet, rejoining the broken sentence.
- `changelog.d/air-polish-cascade-hours.md`: the Reuse line now says #162 already covers `changelog.d/**` (the cascade PR made no REUSE change in the end).
