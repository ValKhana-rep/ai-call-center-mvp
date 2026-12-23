## Unreleased: deployment settings for the staff call buttons (S1-4c PR E)

- The voice worker's compose file passes two settings to the worker, `ACC_CALL_ACTION_KEY_FILE` and `ACC_CALL_ACTION_ORIGIN`. Both default to empty. An empty key file makes the call-action route answer 503. The worker reads its key file from the secrets directory itself; the entrypoint does not load it into the environment.
- New overlay `deploy/compose/compose.call-action.yaml` mounts Frappe's copy of the call-action key, read-only, into `backend` only. It is in no default compose list.
- `deploy/README.md` section 16 covers the two key files and the one-time command that writes them with the right owners, the operator order, turning the feature off, and replacing the key. The feature stays off by default, and the flag is switched on last.
- Hub HTTPS: the worker handoff path is `/acc-worker/handoff`, one mount for the room-token and call-action routes. The separate hold mount is removed from the runbook, the env example and the checks.
- Section 16 has one recreate subsection, used by all three operator procedures. It starts `backend`, then `frontend`, passes the Hub header overlay when that file exists, and checks `/login`, `/api/method/ping` and the identity-header gate. The worker's and Frappe's own users can read their key files. The two handoff paths go in `SAME_ORIGIN_PATHS` with status 405.
