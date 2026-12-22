## Unreleased: polish cleanup (comments, docs and tests)

- The pytest wrappers for the harness Node suite now ask Node for the TAP reporter through `NODE_OPTIONS`, so a failing test is named on CI. Node 23 and later print the spec reporter on a non-TTY stdout, which left the `not ok` summary empty. The test list and `npm test` argv are unchanged.
- The wrapper tests cover the TAP failure summary and the reporter request.
- The voice harness README now matches the code: rounds 1 to 4 take 8 calls each, the worker is dispatched by name (the harness mints no token), the deadline is 360, 480 or 540 s with the close starting at the limit, and the marker list includes `after_call4` to `after_call8`.
- The offline inbox message in `run-call.mjs` names only the live requirements. An offline wren run is refused earlier by `modeRefusal`.
- The live WAV gate tests now cover `speak_over`, a missing pinned sha256, and the dated step-9 WAV binding (no date source, unbound run params, edited run params, invalid JSON, and the booking window).
- `without_timing` has direct tests, and the flow ticket-context catalogue cases each start from the seeded appointment.
- The `transcript.py` docstrings say "the codes the caller typed" (the worker holds only typed codes).
- Comments and docs for the booking guard, the staff treatment rules and the ERPNext busy window now match the code.
- docs/12: the Flow section says which migrate finding is expected where the pilot is enabled (`frappe/Flow` under `flow_agents_with_daemon_tools` / `flow_agents_outside_allowed_set`) and that any other agent name is real (P-125, kept as a limitation: the audit stays before the pilot step so running sessions are judged before the pilot agents are reset).
