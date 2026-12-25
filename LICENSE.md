# Licence

This repository is **mixed-licence and source-available. It is not entirely open source.** Each part is licensed as listed below. Per-file licensing is declared in [`REUSE.toml`](REUSE.toml). The licence texts are in [`LICENSES/`](LICENSES/).

Copyright notice for owner-authored code: `Copyright (c) 2026 Jovaughn Bennett (ValKhana project)`

This ownership claim does not extend to third-party software, upstream Frappe products, ERPNext or independently owned third-party contributions. Preserve all applicable upstream copyright notices and licensing obligations.

## 1. Which licence applies

| Part of the repository | Licence | Text |
|---|---|---|
| `apps/ai_call_center/` (the Frappe app); the image recipe `deploy/compose/Containerfile.ai-call-center` and the build inputs of that image (`deploy/compose/acc-main-entrypoint.sh`, which is `AGPL-3.0-or-later AND MIT`; `deploy/compose/Containerfile.ai-call-center.dockerignore`, `deploy/compose/nginx-acc-logging.conf`, `deploy/compose/nginx-acc-limits.conf`, `deploy/compose/acc-nginx-entrypoint.sh`, `deploy/build-image.sh`, `deploy/check-image-offline.sh`, `deploy/lib/pins.py`, `deploy/pins.json`, `deploy/requirements-bench.txt`); the scripts, CI configuration and tests that install, run or read the app (`deploy/create-site.sh`, `scripts/ci_frappe_site_checks.py`, `scripts/ci_frappe_shards.py`, `.github/workflows/ci.yml`, `tests/test_ci_frappe_shards.py`, `tests/test_name_leak.py`, `tests/test_hooks_single_assignment.py`, `tests/test_docs12_oc13.py`, `tests/n8n_contract.py`, `tests/test_n8n_contract.py`, `tests/test_deploy_pins.py`, `tests/test_kb_tkt2_routing_baseline.py`, `tests/test_sealed_boundary.py`) and the Compose overlay and environment template that configure the app stack and its image (`deploy/compose/compose.noproxy-local.yaml`, `deploy/compose/.env.example`) | GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`) | [`LICENSES/AGPL-3.0-or-later.txt`](LICENSES/AGPL-3.0-or-later.txt); also `apps/ai_call_center/license.txt` |
| Owner-authored components that are independently developed: the voice agent (`agent/`, except the files named below), the n8n workflow exports (`n8n/`), the other deploy scripts and configuration (`deploy/`, except as above), the other CI scripts (`scripts/`), the other tests (`tests/`, except as above), the retired gateway (`src/`), the PR template and CI configuration other than the file named above (`.github/`, `ci/`), documentation (`docs/`, `templates/`) and root files | PolyForm Noncommercial License 1.0.0 (`PolyForm-Noncommercial-1.0.0`) | [`LICENSES/PolyForm-Noncommercial-1.0.0.txt`](LICENSES/PolyForm-Noncommercial-1.0.0.txt) |
| Files adapted from third-party MIT sources, owner changes under PolyForm: `agent/src/receptionist/agent.py`, `agent/.env.example`, `agent/.gitignore`, `agent/pyproject.toml` (original LiveKit starter lines MIT, owner changes PolyForm) | `MIT AND PolyForm-Noncommercial-1.0.0` | [`LICENSES/MIT.txt`](LICENSES/MIT.txt) and the PolyForm text above |
| Third-party files kept under their own licences: `agent/LICENSE-agent-starter` (MIT), `agent/tests/fake_llm.py` and `agent/tests/LICENSE-livekit-agents-tests` (Apache-2.0), `deploy/compose/LICENSE.frappe_docker` (MIT). The Containerfile and `deploy/compose/acc-main-entrypoint.sh` are `AGPL-3.0-or-later AND MIT` because they are partly adapted from frappe_docker (MIT) | MIT or Apache-2.0 as stated in each file | the licence files named in the same row; [`LICENSES/MIT.txt`](LICENSES/MIT.txt), [`LICENSES/Apache-2.0.txt`](LICENSES/Apache-2.0.txt); see [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) |

Where a file is both owner-authored and derived from a third-party file, both licences apply to their respective parts. `agent/src/receptionist/agent.py` is an example: the original starter lines remain MIT, and the owner's changes are PolyForm Noncommercial.

### Basis for the PolyForm components

The PolyForm components were developed independently of the AGPL app. Running a PolyForm component against the app, or using it to provision, test or call the app (over HTTP, through the bench CLI or in a CI job), is interaction, not incorporation. The scripts, CI configuration and tests that install, run or read the app are listed with the AGPL parts above, so that their licence is not in doubt.

The voice agent (`agent/`) calls the app over HTTP and restates its published method list (`agent/src/receptionist/contract.py`). It is licensed as stated in section 1.

## 2. What PolyForm Noncommercial means here

PolyForm Noncommercial 1.0.0 is a **source-available** licence. It is not an open-source licence in the sense of the Open Source Definition. It permits noncommercial purposes, including personal, research, educational, charitable and public-body use, and it permits copying, changes and distribution subject to its terms. **Commercial use of a PolyForm component requires a separate commercial licence from the copyright holder.** The copyright holder reserves the right to grant separate commercial licences for independently owned PolyForm components. Commercial licence contact: Contact the repository owner via GitHub.

The AGPL-licensed parts are free software licensed under AGPL-3.0-or-later and may be used commercially under those terms. The image recipe and build inputs listed in section 1 are AGPL-licensed only. They are not dual-licensed, and the reservation above does not cover them.

## 3. Upstream software not in this repository

The repository does not contain the Frappe Framework, ERPNext, Frappe Helpdesk, Frappe CRM, Telephony, or other upstream software. Their code is fetched at build time at pinned commits (`deploy/pins.json`) and is included only in the image built from the recipe `deploy/compose/Containerfile.ai-call-center`. This repository provides the recipe to build that image. Those components keep their own licences (MIT, GPL-3.0, AGPL-3.0, LGPL-3.0). See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).

Anyone who builds an image from this recipe and distributes it must meet the source obligations of the AGPL, GPL and LGPL components it contains.

## 4. Required Notice

Required Notice: Copyright (c) 2026 Jovaughn Bennett (ValKhana project)

## 5. Warranty

This software is provided as is, without warranty of any kind, to the extent permitted by the applicable licences.
