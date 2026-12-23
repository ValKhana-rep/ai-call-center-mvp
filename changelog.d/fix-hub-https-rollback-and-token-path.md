## Unreleased: the HTTPS runbook's rollback and the worker mounts

- Rollback: after an nginx dump that differs, the runbook says how to finish. It saves the first
  dump once, and every further capture is a full run of block R3 (P-323).
- The website's call-token path works through Tailscale Serve: the mount's target now carries the
  worker's full route. Serve removes the mount path, so a bare target gave the worker an unknown path.
- The staff mount is narrowed from `/acc-worker` to `/acc-worker/handoff`. The external addresses stay
  the same, and no other route of the worker's listener is reachable through it. `check.sh` refuses any
  other mount or target path.
- The runbook checks the installed Tailscale version's path handling with a scratch mount first.
- The Hub HTTPS test suite runs in CI and fails when node or bash is missing.
