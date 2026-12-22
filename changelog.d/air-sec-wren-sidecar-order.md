## Unreleased: Wren sidecar origin checks and rate-slot order (security)

- Demo Wren sidecar: invalid requests and cross-site or foreign-origin requests no longer use up the per-minute rate slots. Cross-site and foreign `Origin` posts get `403 origin_refused`; `WREN_ALLOWED_ORIGINS` (optional, default empty) lists extra exact origins.
- Demo Wren sidecar ledger: the open reservation is saved with the spend file and counts as spent after a restart. Old spend files still load.
