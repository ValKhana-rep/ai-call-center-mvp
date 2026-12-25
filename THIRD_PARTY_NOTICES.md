# Third-party notices

Copyright (c) 2026 Jovaughn Bennett (ValKhana project) for owner-authored code.

This ownership claim does not extend to third-party software, upstream Frappe products, ERPNext or independently owned third-party contributions. Preserve all applicable upstream copyright notices and licensing obligations.

This file lists third-party code that is vendored or derived in this repository, and third-party components that the build fetches at pinned versions and includes in the image. Licence texts that must travel with the code are kept in their original files, as listed below. The licence set for this repository is in [`LICENSE.md`](LICENSE.md).

## 1. Vendored or derived in this repository

| Component | Version / source | Licence | Where in this repository | Notice |
|---|---|---|---|---|
| frappe_docker (Containerfile and image entrypoint partly derived from it) | v4.2.0 (`61d35da`) | MIT | `deploy/compose/Containerfile.ai-call-center` (derived); `deploy/compose/acc-main-entrypoint.sh` (derived from `resources/core/main-entrypoint.sh`); `deploy/compose/LICENSE.frappe_docker` | Copyright (c) 2017 Frappe Technologies Pvt. Ltd. Full text in `deploy/compose/LICENSE.frappe_docker`. |
| agent-starter-python (LiveKit examples) | `main` @ `381ac11` | MIT | `agent/src/receptionist/agent.py` (derived header; original starter lines); subsets of `agent/.env.example` and `agent/.gitignore`; the uv/pytest layout of `agent/pyproject.toml`. These four files are `MIT AND PolyForm-Noncommercial-1.0.0` (see `REUSE.toml`) | Copyright (c) 2025 LiveKit, Inc. Full text in `agent/LICENSE-agent-starter`. |
| livekit/agents `tests/fake_io.py`, `fake_realtime.py`, `fake_session.py`, `fake_stt.py`, `fake_tts.py`, `fake_vad.py`, `virtual_time.py` (vendored; header added only) and `room_fakes.py` (three classes from `test_room_io.py`) | tag `livekit-agents@1.8.12` (`3e51568`) | Apache-2.0 | `agent/tests/` | Copyright 2023 LiveKit, Inc. Licence text in `agent/tests/LICENSE-livekit-agents-tests`. |
| livekit/agents `tests/fake_llm.py` (vendored; header changed only) | tag `livekit-agents@1.8.12` (`3e51568`) | Apache-2.0 | `agent/tests/fake_llm.py` | Copyright 2023 LiveKit, Inc. Licence text and the upstream NOTICE are in `agent/tests/LICENSE-livekit-agents-tests`. |
| livekit-client (JS, vendored UMD bundle, hash-checked) | `2.26.2` (npm tarball SHA-512 `SfY8Z/chzonpng1fyRxrzBOwJXeOMf2eDdlaTvKa8Bm8E35c8hPEzDCRT2YiUqQr1lWXPFiW3nWTlhrWWB2TjQ==`; file SHA-256 `98f28b9999472f45fb933b1ee566fefb6abed399f8154345642fce8de4aa2494`) | Apache-2.0 | `apps/ai_call_center/ai_call_center/public/js/call/vendor/livekit-client.umd.js` (used by the shared ACC call core) | Copyright LiveKit, Inc. Licence text in `apps/ai_call_center/ai_call_center/public/js/call/vendor/LICENSE-livekit-client`. Pin and hash check in `apps/ai_call_center/js-tests/test/acc-call-core.test.mjs`. |
| `@anthropic-ai/sdk` (npm) | `1.22.0` (exact pin in `deploy/wren-sidecar/package.json`, locked in `package-lock.json`) | Apache-2.0 as declared in the package (`LICENSE`); `LICENSE-MIT` also ships in the package | `deploy/wren-sidecar/package.json` (installed into the Demo Wren sidecar image) | Copyright Anthropic, PBC. Licence text ships inside the package in the image. |

## 2. Included in the image built from `deploy/compose/Containerfile.ai-call-center`

The image contains the AGPL app (`apps/ai_call_center`) together with the components below. This repository provides the recipe to build the image and does not publish it. Anyone who publishes, pushes or otherwise distributes a built image distributes these components too. Their licences apply to their own code. For the components the build fetches as Git sources (Frappe, ERPNext, Helpdesk, CRM, Telephony, Insights and the frappe_docker resources), the source is the pinned upstream commit in `deploy/pins.json`. The others come as packages or archives (the base image, Debian packages installed with apt, Python packages, tarballs, a `.deb` and a data zip): their source is with their own upstream or with Debian, for the version the image holds. The build inputs (`deploy/compose/Containerfile.ai-call-center.dockerignore` (read by the build, not copied into the image), `deploy/compose/nginx-acc-logging.conf`, `deploy/compose/nginx-acc-limits.conf`, `deploy/compose/acc-nginx-entrypoint.sh`, `deploy/compose/acc-main-entrypoint.sh`, `deploy/lib/pins.py`, `deploy/pins.json`, `deploy/requirements-bench.txt`), the build driver `deploy/build-image.sh` and the offline proof `deploy/check-image-offline.sh` (run by the build, not copied into the image) are AGPL-3.0-or-later (`deploy/compose/acc-main-entrypoint.sh` is `AGPL-3.0-or-later AND MIT`). Not all of them are in the final image: `deploy/lib/pins.py` and `deploy/pins.json` are copied only into the builder stage, and the final stage takes only the Bench tree from that stage. Anyone who distributes a built image has to provide, or offer, the corresponding source (section 6).

| Component | Version / pin | Licence | Notice and obligation |
|---|---|---|---|
| Frappe Framework | v16.65.0 (`314dec4`) | MIT | Notice travels with the upstream source. |
| ERPNext | v16.64.0 (`d227589`) | GPL-3.0 (not "or later") | Corresponding source must be made available for distributed object code (GPL-3.0 §6). The app subclasses ERPNext code at runtime (see `apps/ai_call_center/LICENSE.md` and the component licence matrix, row A1, kept with the owner's licensing package). |
| Frappe Helpdesk | v16.3.0 (`937f42f`) | AGPL-3.0 | Corresponding source (AGPL-3.0 §6). Network users of a modified version get its source (§13). The app subclasses Helpdesk code at runtime. |
| Frappe CRM | v16.8.0 (`b625726`) | AGPL-3.0 | As Helpdesk. |
| Telephony | `develop` @ `99c0c3b` | AGPL-3.0 | As Helpdesk. Pinned to a `develop` commit. |
| Insights | v3.51.2 (`5e46a01`) | AGPL-3.0 (as recorded in `deploy/pins.json`) | As Helpdesk. Installed by the image build from its pinned commit. |
| frappe-flow (hash-locked in `deploy/requirements-flow.txt`) | 0.1.30 | MIT (licence copy in `deploy/licenses/frappe-flow-0.1.30-LICENSE.txt`) | Notice: that licence copy. Installed with `--require-hashes --no-deps`. |
| litellm 1.103.2 (hash-locked in `deploy/requirements-flow.txt`; installed with frappe-flow) | 1.103.2 | MIT: the wheel's `LICENSE` file and its `License-Expression: MIT` field. The wheel has no top-level `enterprise/` directory, so the enterprise clause in that `LICENSE` file has no content to apply to. | Notice: the wheel's `LICENSE`, shipped in its `.dist-info/licenses/` folder. |
| frappe-bench (bench CLI) | 5.31.1 (PyPI, hash-locked in `deploy/requirements-bench.txt`) | GPL-3.0-only | Corresponding source for distributed object code. |
| frappe_docker runtime resources (nginx templates, entrypoint scripts) | v4.2.0 (`61d35da`), copied from the pinned commit; the image entrypoint `deploy/compose/acc-main-entrypoint.sh` is derived from `resources/core/main-entrypoint.sh`; `deploy/compose/acc-nginx-entrypoint.sh` is a repo-owned wrapper around the upstream nginx entrypoint, which is kept unchanged | MIT | Copyright (c) 2017 Frappe Technologies Pvt. Ltd. Copy of the licence in `/usr/share/doc/frappe_docker/LICENSE` inside the image. |
| wkhtmltopdf | 0.12.6.1-3 (sha256-verified `.deb`) | LGPL-3.0 | LGPL notice and source offer for distributed object code. |
| Node.js | 24.22.3 (sha256-verified tarball) | MIT (and bundled third-party licences) | Notice travels with the runtime. |
| Yarn | 1.22.22 (sha512-verified npm tarball) | BSD-2-Clause | Notice travels with the runtime. |
| Python base image (`python:3.14-slim-trixie`) | digest pinned in `deploy/pins.json` (`image.python_base`) and passed to the Containerfile as a build argument | PSF-2.0; the base image also carries GPL Debian packages | Debian package licences apply to the packages in the base image. |
| chromium-headless-shell (Debian package; installed when `INSTALL_CHROMIUM` is not `false`, default `true`) | Version as apt resolves it at build; not pinned | Debian's copyright file for the chromium source package (read from Debian's published stable copy, the same as the unstable one on 2026-12-25; it states no version): mostly BSD-3-clause, with further licences including MIT, ICU, Unicode, Apache-2.0, MPL-1.1, MPL-2.0, GPL-2.0, GPL-2+, GPL-3+, LGPL-2, LGPL-2+, LGPL-2.0+, LGPL-2.1, LGPL-2.1+, BSD-2-clause, zlib, ISC, BSL-1, the Apple licence, Public-domain and Ms-PL (some files offer a choice of licences). The copyright file inside the installed package in an image is the one that applies to that image. | Headless browser package in the image. |
| procps (`ps`, Debian package; used by flow-server's PID check) | Debian package as resolved at build | GPL-2.0-or-later | Debian package licence applies. |
| NLTK data `taggers/averaged_perceptron_tagger_eng` (zip and extracted folder) | nltk_data commit `550b6625bcef1f2abff2ff770a5a0d272c9c6b2a`, sha256-verified zip | MIT (per the index) | Used by Helpdesk search for POS tags. Notice travels with the data. |
| NLTK names `tokenizers/punkt_tab` and `corpora/brown` (placeholders only: each is a zip holding one README text; `tokenizers/punkt_tab/english/` holds four empty files) | Written by the image build (`deploy/compose/Containerfile.ai-call-center`); not NLTK packages, not fetched, not pinned | AGPL-3.0-or-later, the licence REUSE.toml gives the build inputs; the Containerfile that writes them is annotated `AGPL-3.0-or-later AND MIT` for its frappe_docker-derived lines. The placeholder text is the repository's own. | The image holds no NLTK data for these two names. Helpdesk finds the names and downloads nothing, so its noun phrases are unavailable. |

## 3. Pulled by compose or CI, not in the image, not distributed by this repository

| Component | Version / pin | Licence | Use |
|---|---|---|---|
| MariaDB server | 11.8.8 (digest pinned in `deploy/compose/compose.pins.yaml`) | GPL-2.0-only | Site database. Pulled, not vendored. |
| Redis | cache (`redis-cache`): 8.6.8-alpine; queue (`redis-queue`): 7.4.12-alpine (digests pinned in `deploy/compose/compose.pins.yaml`) | cache: RSALv2, SSPLv1 or AGPLv3 (tri-licence); queue: RSALv2 or SSPLv1 (not OSI-approved) | Cache (RediSearch for Helpdesk article search) and queue. Pulled, not vendored. |
| n8n | 2.48.4 (digest pinned in `deploy/compose/compose.n8n.yaml`) | Sustainable Use License (not OSI-approved; internal or non-commercial use) | Optional workflow automation. Pulled, not vendored. Commercial hosting needs separate advice. |
| Nod (`n8n-io/nod`; retired 2026-12-10, not installed) | not yet pinned | Apache-2.0 with NOTICE (Copyright 2026 n8n GmbH) | If a build is pinned later, its NOTICE must be carried with it. |

## 4. Build and CI tooling

GitHub Actions and other CI tools referenced by commit SHA or version (`.github/workflows/ci.yml`) are not distributed by this repository. Their licences are listed in `docs/10_UPSTREAM_AND_LICENSE_REGISTER.md`.

## 5. Python dependencies

Python packages in `uv.lock` and `agent/uv.lock` are not distributed in this repository. Their licences (Apache-2.0, MIT, BSD-3-Clause and others) are recorded in `docs/10_UPSTREAM_AND_LICENSE_REGISTER.md`.

## 6. Source obligations for the image

The image is an aggregate of the AGPL app and the components in section 2. Anyone who distributes a built image must provide, or offer, the corresponding source for the AGPL and GPL components, and the LGPL source offer for wkhtmltopdf. The upstream sources are reached by the pinned SHAs in `deploy/pins.json`. The build removes `.git` from the upstream trees inside the image. The distributor must make sure the source offer stays valid. This is an obligation for counsel and the owner to confirm before any publication.
