## Unreleased: voice harness gate tests and cleanup

- Added tests for the live WAV gate (`assertLiveWavs`): a matching WAV is accepted; a placeholder, a sha256 mismatch and a missing manifest entry are each refused.
- The `run-call.mjs` reservation step now throws for a campaign with no reservation path, so no call is dispatched with nothing recorded. A wiring test covers it.
- Removed the unused `deleteRoom` helper and unused imports from the voice harness. Corrected stale comments on the retired demo origin and the deleted PowerShell WAV generator.
- The voice harness README now describes the current harness: turn-taking, token route, per-call deadline, spend guard, worker start and the real test files.
- The pytest wrappers for the harness Node suite (`tests/test_harness_node_suite.py`, `agent/tests/test_harness_node_suite.py`) now print every TAP `not ok` block (name, error, stack) before the output tail when `npm test` fails, so a failing test is named even when the tail is cut.
- An offline run without `--fake-room` that reaches a `verify_code` step now says that offline runs need `--fake-room` (P-148). No behaviour change: the step still fails closed before any call.
