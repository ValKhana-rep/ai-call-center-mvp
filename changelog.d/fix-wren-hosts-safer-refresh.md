## Unreleased: Wren chat host allow-list and safer refresh

- The Demo Wren sidecar requires `WREN_ALLOWED_HOSTS`, an exact list of the `Host` values it accepts. A chat request with any other `Host` is refused with `403 host_refused` before the origin check, which closes DNS rebinding on the chat route (L-70). The chat location sets `X-Forwarded-For` and empties the Tailscale identity headers, as the Hub runbook requires.
- `deploy/refresh.sh` builds the release tree so the container user can read it, and proves that before any recreate (P-124). The frontend health check defaults to 30 attempts: about 300 s of probes at most, plus up to 30 s per attempt for the address lookup when `ACC_FRONTEND_URL` is not set (P-129).
- `deploy/refresh/postcheck.py` accepts only the exact synthetic recipient domains `example.com` and `example.test` (P-130).
- The Hub HTTPS runbook gives the rollback order after the real-address steps (trust off, then the plain publish, then the mounts) and says what must hold before the mounts are removed. The licence lists name the files that were missing.
