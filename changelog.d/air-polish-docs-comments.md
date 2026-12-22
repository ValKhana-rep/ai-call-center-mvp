## Unreleased: docs: notification limit wording, spend docstring and changelog cleanup

- The client timeout limit in `docs/receptionist/contracts/notifications.md` applies to the tracked request only.
- The `_on_state` docstring in `agent/src/receptionist/spend.py` describes the reply-start and reply-finish edges. Docstring only; no code changes.
- `CHANGELOG.md` keeps one "T0-2 contract knock-on (S1-3)" section; the stale copy and the duplicate voice worker section are removed.
- `changelog.d/docs-changelog-d-and-cleanup.md` A3 now says the blank-line fix is applied, since the L-21 calendar heading is on origin/main.
