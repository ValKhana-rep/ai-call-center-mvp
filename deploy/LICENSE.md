# Licence for this directory

Mixed licence. Per-file licences are declared in [`../REUSE.toml`](../REUSE.toml).

- **AGPL-3.0-or-later**, text in [`../LICENSES/AGPL-3.0-or-later.txt`](../LICENSES/AGPL-3.0-or-later.txt):
  - the image recipe and the build inputs of the image it builds, which contains the AGPL app and AGPL/GPL upstream software: `compose/Containerfile.ai-call-center` (partly derived from frappe_docker, MIT, notice in `compose/LICENSE.frappe_docker`; `AGPL-3.0-or-later AND MIT`), `compose/Containerfile.ai-call-center.dockerignore`, `compose/nginx-acc-logging.conf`, `compose/nginx-acc-limits.conf`, `compose/acc-nginx-entrypoint.sh` (repo-owned wrapper), `compose/acc-main-entrypoint.sh` (derived from frappe_docker `resources/core/main-entrypoint.sh`, MIT, notice in `compose/LICENSE.frappe_docker`; `AGPL-3.0-or-later AND MIT`), `build-image.sh`, `check-image-offline.sh`, `lib/pins.py`, `pins.json`, `requirements-bench.txt`;
  - `create-site.sh`, which installs the AGPL app on a site through the bench CLI.
  - `compose/compose.noproxy-local.yaml` (overlay of the `frontend` service, which runs the app image) and `compose/.env.example` (environment template for the app stack: `CUSTOM_IMAGE`, `CUSTOM_TAG`, site name, Gunicorn settings).

  Except where `AND MIT` is noted above, these files are licensed AGPL-3.0-or-later only. They are not dual-licensed.
- `compose/LICENSE.frappe_docker`: **MIT** (Copyright (c) 2017 Frappe Technologies Pvt. Ltd.).
- All other owner-authored files in this directory (`lib/envfile.py`, `requirements-bench.in`, `compose/compose.pins.yaml` and `compose/compose.n8n.yaml`, which only pin or configure the third-party MariaDB, Redis and n8n services and do not run or configure the app image, documentation): **PolyForm Noncommercial License 1.0.0**, text in [`../LICENSES/PolyForm-Noncommercial-1.0.0.txt`](../LICENSES/PolyForm-Noncommercial-1.0.0.txt).

Copyright (c) 2026 Jovaughn Bennett (ValKhana project) for owner-authored code. Upstream notices are in [`../THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md).
