# Licence for this directory

Mixed licence. Per-file licences are declared in [`../REUSE.toml`](../REUSE.toml).

- The tests that install, run or read the AGPL app are **AGPL-3.0-or-later** (see [`../LICENSES/AGPL-3.0-or-later.txt`](../LICENSES/AGPL-3.0-or-later.txt)): `test_kb_tkt2_routing_baseline.py` and `test_sealed_boundary.py` (they execute app modules), `test_deploy_pins.py` (it imports `deploy/lib/pins.py`), `test_ci_frappe_shards.py` (it reads the app's test modules), `test_name_leak.py` (it executes the app's `name_leak.py` helper), `test_hooks_single_assignment.py` and `test_docs12_oc13.py` (they read app source), and `n8n_contract.py` and `test_n8n_contract.py` (they read app DocType files).
- All other owner-authored tests and fixtures: **PolyForm Noncommercial License 1.0.0** (`PolyForm-Noncommercial-1.0.0`), text in [`../LICENSES/PolyForm-Noncommercial-1.0.0.txt`](../LICENSES/PolyForm-Noncommercial-1.0.0.txt).

Copyright (c) 2026 Jovaughn Bennett (ValKhana project).
