## Unreleased: license register pins match deploy/pins.json (WF:P-96)

- `docs/10_UPSTREAM_AND_LICENSE_REGISTER.md` pinned rows now match `deploy/pins.json` on `origin/main` (after #152 moved ERPNext to 16.64.0): Frappe v16.65.0 (`314dec4`), ERPNext v16.64.0 (`d227589`, frappe floor ≥ 16.60), Frappe CRM v16.8.0 (`b625726`), Helpdesk v16.3.0 (`937f42f`), Telephony `develop` (`99c0c3b`). Release dates come from the GitHub release records. Line citations are unchanged.
- Evidence: the ERPNext row cites ci run 51006986320 at a72a4d9 (the #152 pin change); the Frappe, CRM, Helpdesk and Telephony rows cite the same run (all current pins, unchanged since) instead of the WF-02 run that tested the old pins.
