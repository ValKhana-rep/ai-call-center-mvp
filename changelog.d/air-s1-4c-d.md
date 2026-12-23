## Unreleased: the staff call-action route (S1-4c PR D)

- Staff Hold, Resume, Return to AI and Hang up reach the call. The worker serves `POST /handoff/call-action` on the handoff listener, which exists only with `HANDOFF_ENDPOINT_ENABLED=true`. It verifies the one-use signed capability the Desk asks for (HS256, one-use, 60 s), routes it by its verified room only, and queues it into that call's supervisor, which rechecks it under the call's lock before the state table applies it.
- Refusals follow the contract: `401 invalid_capability`, `403 capability_mismatch`, `409 capability_replayed`, `409 stale_epoch`, `409 action_not_allowed`, `409 hold_window_exhausted`, `409 call_ended`, `503 unavailable`. The body is `{}` or `{"error": "<code>"}`, `Cache-Control: no-store`, and no CORS header.
- Configuration: `ACC_CALL_ACTION_ORIGIN` (one exact origin, no default) and `ACC_CALL_ACTION_KEY_FILE` (read once at start; refused when unreadable, short, or equal to the admission key or the LiveKit secret). A missing or unusable value answers `503` and never stops a call. Deployment (key file, mount, proxy) is a later PR.
- Hold and resume keep the same admission; leaving the admitted states, a change of staff member and the end of the call revoke the call's capabilities.
- `worker.reply` is a wired no-op, so the reply is no longer audited as unhandled.
