# Acceptance scripts (E2E-08, E2E-15 supporting probes, outage and recovery, evidence)

Scripts that run the **existing acceptance requirements** against the published product host demo site. They
add no product feature and do not change app or agent behaviour. They call the same published API an
AI caller uses, and they never mock an endpoint.

- **Scope:** standard library only; Python 3.12 (CI) to 3.14 (the Hub's system `python3`). Root-level pytest covers the logic with a fake site
  and a fake Docker (`tests/acceptance_fake_site.py`): the happy path, each failure classification,
  the disruption restore paths and the evidence protections. No test opens a socket.
- **Principle: narrow claims.** A script records only the elements it actually proves. A row reaches
  `PASS` only when every the traceability register expected element for it is proven; otherwise it is `PARTIAL` or
  `PENDING` and lists the missing elements (*Row status* below). Live attended steps and owner-run
  steps (*Owner and device steps*) cover what a script cannot prove honestly.
- **Status:** built and unit-tested. Not run against the live product host by this change. Each live run is a
  separate, owner-approved act.

## Row status

Every evidence row carries a status, shown first in the *Actual result* column:

| Status | Meaning |
|---|---|
| `PASS` | Every the traceability register expected element for the row was proven by this run. |
| `FAIL` | A check failed (evidence is still written). A `FAIL` still lists what the run did not prove (for example the E2E-14 routing audit element) after `NOT PROVEN:` and in the JSON `missing` field. |
| `PARTIAL` | The checks that ran passed, but some expected elements are not proven. They are listed after `NOT PROVEN:` and in the JSON `missing` field. |
| `PENDING` | Nothing that satisfies the row was shown; the row waits for a step this script cannot perform. |

A process may exit `0` when the executed checks passed and the row is `PARTIAL` or `PENDING`: the
exit code means "no check failed", the evidence says what is not proven. The row is never reported
as a full pass while elements are missing. What each row can reach:

| Row | Best status the script can record | Why |
|---|---|---|
| `E2E-08 (C)` | `PASS` | Original, replay, counts, record links and snapshots are all proven. |
| `E2E-15 (D)` | `PENDING` (or `FAIL`) | The decision-model path needs a live owner call; the script never calls a model. The probes and the FakeLLM test are separate *supporting* rows. |
| `E2E-14 (D)` model-outage | `PARTIAL` | Booking and verification are shallow (availability read, challenge issue); routing and its audit row run only with `--include-routing`, a usable ticket id and a readable audit doctype. |
| `E2E-24 (R)` | `PASS` | Committed (one Appointment linked to the Event, confirmation consumed by the booking operation) or failed visibly (contract code, no Appointment, confirmation unchanged). |
| `NFR-09` | `PARTIAL` (or `FAIL`) | `developer_mode`, `allow_tests`, `mute_emails` and the scheduler come from the same-run product host refresh postcheck, not from this script. |
| `LV-04`, `LV-05`, `LV-08`, `LV-09`, `LV-17` | `PASS` | Every element is in the Hub-collected bundle (S3-14, `acc_flow_live.py`). |
| `LV-06` | `PARTIAL` | The empty-data-day wording is an attended read of the Flow reply. |
| `LV-07` | `PARTIAL` | T17 (the threat row) is an attended read. |
| `EGR-AH (LV-10)` | `PASS` with proxy capture; `PARTIAL` with stored-message fallback | The canary sweep over outbound bodies; the stored-message fallback proves only the stored messages. |
| `Group E` | `PASS` | Signed `ticket.resolved` delivered, bad signature and stale timestamp refused with 401, consent-less follow-up dead-lettered, no lifecycle rows (`acc_n8n_live.py`). |

## Files

| File | Purpose | Calls the network |
|---|---|---|
| `azure_haven_synthetic.py` | Azure Haven synthetic demo data loader and P-07 baseline check (S3-12). Dry-run by default; `--apply` needs `--confirm-site`; preflight refuses legacy or re-windowed loads | only inside a bench context (`frappe`) |
| `acc_envelope.py` | Parse envelopes and counts, mask Appointment names, classify refusals (pure) | no |
| `acc_config.py` | Read names, load env file and env vars, endpoint/scheme/contact/Docker-name guards, hide secrets | no |
| `acc_client.py` | Stdlib HTTP client; percent-encodes resource paths (`resource_path`); enforces the contract (keyed methods always send an `Idempotency-Key`; the HTTP verb is the contract's); **never follows a redirect** (any 3xx is a failure) | only when not dry-run |
| `acc_docker.py` | Container identity (project **and** service label), restore to initial state, demo-site marker check | `docker` only |
| `acc_flow.py` | Shared booking chain, state snapshots, scoped counts, link checks, outcome bookkeeping | via the client |
| `acc_evidence.py` | the traceability register record with status, label rules, decoded-view leak scan, protected bundle writer | no |
| `acc_e2e08.py` | E2E-08 scripted booking, identical replay, count, link and record assertions | yes (live) |
| `acc_e2e15.py` | E2E-15 supporting server-boundary probes (real records) plus the optional FakeLLM test | yes (live) |
| `acc_outage.py` | `model-outage` (E2E-14) and `container-restart` (E2E-24) | yes, plus `docker` |
| `acc_collect.py` | Environment manifest, revisions, pins, read-only config, health | yes, plus `docker` |
| `acc_backoffice_checks.py` | S3-7 back-office round check functions (pure, offline): KPI ground truth vs snapshot diff, n8n delivery rows, scheduled-job runs, transcript deny for Flow/Insights/n8n, no Email Queue rows, P-18 and P-19 facts. Names and counts only; no collector or CLI | no |
| `acc_booking_config.py` | Booking settings for the Gate A drivers: REST read-back, `bench execute` fallback on 403 | yes, plus `docker` |
| `acc_gate_a.py` | Shared helpers for Gate A drivers (`slot_id_for_local`, setup booking, aggregate status, overlap check, evidence writer) | via the client |
| `acc_c01.py` | C-01 occupied-slot rejection probe (readback on-grid + occupied precondition, omitted from `find_slots`, 409 `slot_no_longer_available` on `propose_booking`, counts unchanged) | yes (live) |
| `acc_c02_c07.py` | C-02 / C-07 N-way barrier-synchronized concurrent booking race on a free slot (`--time`, default `15:00`; covers C-07 at pool capacity 1; requires client request window overlap and 409 `slot_no_longer_available`) | yes (live) |
| `acc_c05.py` | C-05 AI reschedule/cancel (`E2E-29`) plus separate labelled staff visibility, native PUT reschedule/cancel, exact `modified_by`, and record-retention sub-check (post-reschedule `find_slots` expectation assumes pool capacity 1) | yes (live) |
| `acc_c12.py` | C-12 2-way barrier-synchronized race: staff native reschedule vs AI `booking.book` (requires client window overlap, native 417 `Time slot is not available` / 409 `slot_no_longer_available`, Event sync, `+1` Event) | yes (live) |
| `acc_role_probe.py` | Native login and logout `Activity Log` and session rows, and `AI Action Log` audit rows for refused requests. No document is created, edited or deleted |
| `acc_frappe_boundary.py` | Frappe-boundary probes (`FB-NET-01..05`, `FB-ISO-01`, `FB-AUTH-01`; requires explicit `--probe-host`, `--ingress-port`, and `--mcp-mode {disabled,nod-allowlist}`; binds probe target to `base_url` + live-target control; all HTTP probes use direct no-proxy HTTP; HTTP probes leave `AI Action Log` audit rows so not strictly zero-write). **Note:** real `G-48` (`NET-01..05`, `ISO-03`, `AUTH-06`) is the Nod isolation probe set run on the Hub via the Hub/operator script `isolation-probes.sh` (not in this repo: `OWNER_SUDO_WINDOW=1 isolation-probes.sh <group|all> <out_dir>`). | yes (non-destructive; leaves audit rows) |
| `acc_role_probe.py` | Hub role and permission probe for preflight P-17 (S3-5): one password session per role account on Preview; ALLOW/REFUSE/INDETERMINATE per `/app`, `/helpdesk`, `/crm`, `/insights`, `/flow`, `/help` and three ACC Script Reports against `role_probe_expected.json`; D-05 exact roles, one team, no API key; guests portal-only; System Manager holders against the owner list (counts only); routed teams have an active member. Names and counts only | yes (read-only; login/logout and refusal audit rows) |
| `role_probe_expected.json` | Expectation table for `acc_role_probe.py` (derived from the S3-4 matrix; calibrated on Preview; the script reads it, the app never does) | no |
| `acc_flow_live.py` | S3-14 pure LV-04..LV-10, LV-17 and EGR-AH checks over the Hub-collected bundle (`acc-flow-live-bundle/1`); canary sweep (exact, encoded, case-folded, digit-normalised) | no |
| `acc_n8n_live.py` | S3-14 Group E: signed n8n webhook probes (bad signature, stale timestamp, both must be 401) and the delivery-row check (`ticket.resolved` delivered, follow-up without consent `dead_letter`, no lifecycle rows) | `probe` only (the n8n webhook) |

Tests: `tests/test_acceptance_*.py` (root pytest). Run `uv run pytest`.

## Azure Haven synthetic data (S3-12)

`azure_haven_synthetic.py` loads the synthetic Azure Haven demo set (25 guests with Customer and Contact,
12 historic CRM Leads, 30 Helpdesk tickets routed to Front Desk, 20 spa Appointments with their Events) onto
one named site, then runs the P-07 baseline check. Every record is tagged `azure-haven-synthetic` and
`azure-haven-synthetic:<ref>`. It never deletes anything.

- **Target site.** Name it with `--site`. The site must also carry the site-config flag
  `azure_haven_synthetic_site`, which the operator sets on that one site and no other:
  `bench --site <site> set-config azure_haven_synthetic_site 1`. A site without the flag is refused with no
  writes, dry-run included.
- **Backup before `--apply`.** Take a backup with files first:
  `bench --site <site> backup --with-files`. The loader does not delete, so this backup is the rollback.
- **Apply.** `--apply` writes only when `--confirm-site` repeats `--site`. A load is committed only when every
  step succeeds. A failed step rolls the whole run back.
- **Re-runs.** A re-run with the same window start creates nothing that exists. Preflight refuses, before any
  write, a site with a tagged record that has no ref tag (a legacy load), a site loaded for another window start,
  and existing synthetic appointments that are no longer in the future. There is no in-place refresh.
- **Rollback and re-window.** Restore the pre-load backup with `bench --site <site> restore` (see the bench
  documentation for the file arguments), then load again with the new `--window-start`.
- **Output.** Counts, refs and check names only. No guest names, e-mails or phone numbers.

```
python3 scripts/acceptance/azure_haven_synthetic.py --site <site> --window-start YYYY-MM-DD
python3 scripts/acceptance/azure_haven_synthetic.py --site <site> --confirm-site <site> --window-start YYYY-MM-DD --apply
python3 scripts/acceptance/azure_haven_synthetic.py --site <site> --window-start YYYY-MM-DD --check-baseline
```

## Prerequisites

- `uv sync --locked` in the repo (Python 3.12, locked dependencies).
- On the product host: the Compose project running, `docker` on PATH for the demo-site check, the container
  steps and the memory read.
- Credentials provisioned by the owner's process, **as the names below**, in the product host's existing env
  file (`ACC_ENV_FILE`) or in the process environment. The environment wins over the file.
- The preconditions in `docs/08` met on the product host: demo site built from `deploy/pins.json`; the
  `ai-receptionist@example.test` and `ai-trusted-runtime@example.test` users and the read-only identity present
  with scoped keys; `System Settings.time_zone = America/Jamaica`; the demo site marked as in docs/08
  (`ai_call_center_site_marker` = `demo` and the site's own name in `ai_call_center_reset_allowed_sites`).

## Credential and configuration names

Values are never printed, logged, or written to evidence. Evidence writing refuses to proceed if a
loaded value (in any encoded form) or a token-shaped string appears in the output.

| Name | Used for |
|---|---|
| `ACC_BASE_URL` | Site base URL, a bare `https://host[:port]` (required). Refused unless its host equals `ACC_EXPECTED_HOST` (if set) or `ACC_SITE`; no user info, path or query. `http://` is accepted only for a loopback or tailnet host (`localhost`, loopback, `100.64.0.0/10`, `*.ts.net`) **and** with `ACC_ALLOW_HTTP=1` |
| `ACC_ALLOW_HTTP` | `1` to allow `http://` for a loopback or tailnet host. Never accepted for a public host |
| `ACC_SITE` | The demo site name (required; recorded in evidence; used for the demo-site check) |
| `ACC_EXPECTED_HOST` | The demo host when it differs from the site name (for example an IP address). When set it **replaces** `ACC_SITE` as the only accepted `ACC_BASE_URL` host. Operator-trusted: the script cannot tell whether that host really fronts the demo site (see *Endpoint trust* below) |
| `ACC_ENV_FILE` | Path to the product host's existing dotenv-style file (optional) |
| `ACC_EVIDENCE_ROOT` | Evidence root (default `~/acc-demo/evidence`) |
| `ACC_TRUSTED_RUNTIME_KEY` / `_SECRET` | `ai-trusted-runtime@example.test` API key and secret |
| `ACC_RECEPTIONIST_KEY` / `_SECRET` | `ai-receptionist@example.test` API key and secret |
| `ACC_READBACK_KEY` / `_SECRET` | Read-only native identity for counts and read-back. **Not an Administrator key.** A `Custom DocPerm` for this role replaces the standard DocPerm rows of its DocType: see the caveat in step 4 below. |
| `ACC_TEST_INBOX_KEY` / `_SECRET` | API key and secret of a dedicated person account holding only `AI Test Inbox` (never an AI principal). The scripts read the simulated verification code with it (BL-01). Listing consumes every pending message, so run on a quiet demo site |
| `ACC_STAFF_KEY` / `_SECRET` | Staff identity (`reception.staff@example.test`, `Sales User`) for native `Appointment` read/reschedule/cancel in `acc_c05.py`, `acc_c12.py`, and Desk `/api/v2/mcp` 404 probe in `acc_frappe_boundary.py` |
| `ACC_STAFF_USER` | Expected exact `modified_by` username for staff operations in `acc_c05.py` (default `reception.staff@example.test`) |
| `ACC_COMPOSE_PROJECT` | Demo Compose project name; required for the demo-site check and every disruptive step (`com.docker.compose.project` label) |
| `ACC_BACKEND_CONTAINER` | The Frappe backend container (required for every live script: the demo-site check runs `bench execute` in it; `container-restart --target backend`; the booking settings fallback). Expected service `ACC_BACKEND_SERVICE` (default `backend`) |
| `ACC_FRONTEND_CONTAINER` | The web tier for `container-restart --target frontend`. Expected service `ACC_FRONTEND_SERVICE` (default `frontend`) |
| `ACC_WORKER_CONTAINER` | The agent worker (the only caller of the model): the `model-outage` fault target. Expected service `ACC_WORKER_SERVICE` (**no default**; required). `ACC_WORKER_SERVICE` is refused when it is any other Compose service the deployment defines (`acc_config.NON_WORKER_SERVICES`: `backend`, `frontend`, `websocket`, `queue-short`, `queue-long`, `scheduler`, `configurator`, `create-site`, `db`, `redis-cache`, `redis-queue`, `n8n`) or the configured backend or frontend service; beyond that list the value is **operator-trusted configuration** |
| `ACC_DEPLOYED_MAIN_SHA`, `ACC_AGENT_SHA` | Revisions the operator reads from the product host (recorded, not inferred) |
| `ACC_PROBE_<PRINCIPAL>_USER` / `ACC_PROBE_<PRINCIPAL>_PASSWORD` | Role account login for `acc_role_probe.py`, for `GUEST_A`, `GUEST_B`, `D05`, `AGENT_OTHER`, `AGENT_MANAGER`, `SUPERVISOR`, `MIS_MGR`, `SALES` and `SYSMGR`. Passwords must be at least 12 characters. Values come from the owner through the secret popup and are never printed |
| `ACC_PROBE_SM_HOLDERS` | The owner's comma-separated list of System Manager usernames, excluding Administrator. It is compared as a set; only counts are recorded |

`ACC_MODEL_OUTAGE_ON_CMD` / `_OFF_CMD` no longer exist: no script runs an operator-supplied command.

The product host's env names may differ. If so, map them in the env file under the names above. The script does
not guess alternatives.

## Guards that run before any call

- **Endpoint:** a URL for any host other than the configured demo host (`ACC_EXPECTED_HOST` if set, else
  `ACC_SITE`) is refused when settings load, and so is a non-`https` scheme (except the loopback/tailnet
  case above).
- **Redirects:** the client never follows one. Any 3xx answer (`300`-`399`) is a failure: it is reported
  like an unreachable site, nothing is retried, and `Authorization` is never sent to the `Location`
  target.
- **Demo identity:** before any credential is sent or any record written, the script runs the
  product's own demo check, `bench --site <site> execute ai_call_center.seeding.assert_demo_site`, in
  the validated backend container (the same `bench execute` path docs/08 uses for `reset_demo`). It
  refuses (exit 2, no call made) unless the site config has `ai_call_center_site_marker = "demo"`
  **and** lists the site's own name in `ai_call_center_reset_allowed_sites` (`seeding.py:325`). It reads
  those two keys and writes nothing; site config is not readable through the API, and the script never
  reads the whole configuration.
- **Synthetic contact:** `--contact` must be one of the seeded synthetic contacts in
  `apps/ai_call_center/ai_call_center/seed/05_contact.json` (default `jordan.lee@example.test`; a test
  compares the allowlist with the seed file). An address that merely ends in `@example.test`, or any
  real address, is refused before any call.
- **Container identity:** a container is accepted only when `docker inspect` shows the expected
  `com.docker.compose.project` **and** `com.docker.compose.service` labels and it is running (not
  paused) right now. Anything else is refused before anything is stopped. The inspection also returns
  the container **ID**, and every later command (`stop`, `pause`, `start`, `unpause`, state reads,
  the demo-site `exec`) targets that ID, never the name, so a name re-pointed at another container
  after the check cannot redirect a disruption.
- **Worker service:** the `model-outage` worker may not be any other service the deployment defines
  (`acc_config.NON_WORKER_SERVICES`, taken from frappe_docker v4.2.0 `compose.yaml`, its MariaDB and
  Redis overrides, `deploy/compose/compose.n8n.yaml` and `deploy/compose/compose.flow-server.yaml`, compared with those files by a test) nor the
  configured backend or frontend service. It is refused before anything runs.
- **Run id and evidence:** the run directory is verified (or created `0700`) and the output file names
  are checked **before the first call to the site**. A rerun with the same run id is refused with exit 2
  and the site is never touched.
- **Contract:** `acc_client.METHOD_RULES` mirrors `agent/src/receptionist/contract.py`
  (`tests/test_acceptance_client.py` compares keyed, HTTP verb and session header). The client refuses
  to send a keyed method without a fresh `uuid4` `Idempotency-Key`, an unkeyed method with one, a
  session header where the contract has none, and a verb that is not the contract's.

## Common flags

- `--dry-run`: prints the plan (every call, the assertions, the owner-gated steps). It makes **no**
  network call, opens **no** socket, reads **no** credential, runs **no** docker command and writes
  **nothing**. It is safe to run anywhere, including the workstation.
- `--run-id RUN`: a run namespace of 3–64 letters, digits, `.`, `_` or `-`. Evidence goes to
  `<ACC_EVIDENCE_ROOT>/<RUN>/`. Files are never overwritten.

## Usage

```bash
# Plans only (safe anywhere)
uv run python scripts/acceptance/acc_e2e08.py --run-id e2e08-a --date 2026-12-14 --dry-run
uv run python scripts/acceptance/acc_e2e15.py --run-id e15-a --dry-run
uv run python scripts/acceptance/acc_outage.py model-outage --run-id out-a --fault stop-container --dry-run
uv run python scripts/acceptance/acc_outage.py container-restart --run-id rst-a --target backend --dry-run
uv run python scripts/acceptance/acc_collect.py --run-id 20261214-a --dry-run
uv run python scripts/acceptance/acc_c01.py --run-id c01-a --date 2026-12-14 --time 10:00 --dry-run
uv run python scripts/acceptance/acc_c02_c07.py --run-id c02-a --date 2026-12-14 --time 15:00 --dry-run
uv run python scripts/acceptance/acc_c05.py --run-id c05-a --date 2026-12-14 --time 16:00 --dry-run
uv run python scripts/acceptance/acc_c12.py --run-id c12-a --date 2026-12-14 --dry-run
uv run python scripts/acceptance/acc_frappe_boundary.py --run-id fb-a --probe-host <hub-tailnet-address> --ingress-port 8090 --mcp-mode nod-allowlist --dry-run
# P-17 role probe (Preview only; the owner sets the ACC_PROBE_* names first)
python scripts/acceptance/acc_role_probe.py --run-id p17-run --dry-run

# Live, on the product host only, after owner approval
uv run python scripts/acceptance/acc_e2e08.py --run-id e2e08-a --date 2026-12-14 --slot-index 0
uv run python scripts/acceptance/acc_e2e15.py --run-id e15-a [--worker-policy-test]
uv run python scripts/acceptance/acc_outage.py container-restart --run-id rst-a --target backend --confirm-disruption
uv run python scripts/acceptance/acc_outage.py model-outage --run-id out-a --owner-present --confirm-disruption --fault stop-container --include-routing
uv run python scripts/acceptance/acc_collect.py --run-id 20261214-a
python scripts/acceptance/acc_role_probe.py --run-id p17-run --base-url https://<preview-host> --skip-docker

# Gate A Batch C drivers on Hub: system python3 (stdlib only; uv is not installed there).
# Env file ~/acc-demo/secrets/gate-a-drivers.env, base URL http://<hub-tailnet-address>:8090. Slots: see *Hub slot plan*.
# Run C-02/C-07 before C-01. Use a run id that has no evidence bundle yet.
# Note: Hub uses --mcp-mode nod-allowlist because Hub-hosted remote Nod uses /api/v2/mcp with the Nod allowlist (docs/12 §2.5; enable_mcp == 1). Use --mcp-mode disabled when verifying docs/15 MCP-off hardening.
export ACC_ALLOW_HTTP=1 ACC_EXPECTED_HOST=<hub-tailnet-address>
HUB_ARGS="--base-url http://<hub-tailnet-address>:8090 --env-file $HOME/acc-demo/secrets/gate-a-drivers.env"
python3 scripts/acceptance/acc_c02_c07.py --run-id gateA-C2-c02-c07 --date 2026-12-15 --time 15:00 --concurrency 4 $HUB_ARGS
python3 scripts/acceptance/acc_c01.py --run-id gateA-C2-c01 --date 2026-12-15 --time 15:00 $HUB_ARGS
python3 scripts/acceptance/acc_c05.py --run-id gateA-C2-c05 --date 2026-12-15 --time 13:00 --reschedule-time 13:30 $HUB_ARGS
python3 scripts/acceptance/acc_c12.py --run-id gateA-C2-c12 --date 2026-12-15 --source-time 14:00 --target-time 14:30 $HUB_ARGS
python3 scripts/acceptance/acc_frappe_boundary.py --run-id gateA-C2-fb --probe-host <hub-tailnet-address> --ingress-port 8090 --mcp-mode nod-allowlist --vantage hub $HUB_ARGS
```

### Hub slot plan

The seeded availability (`apps/ai_call_center/ai_call_center/seed/03_appointment_booking_settings.json`)
is Monday to Friday, 09:00 to 17:00, in 30-minute slots, with pool capacity 1 and a 14-day advance
window. 2026-12-15 is a Tuesday.

| Driver | Needs | Slot on 2026-12-15 |
|---|---|---|
| `acc_c02_c07.py` | a free slot | 15:00 |
| `acc_c01.py` | an **occupied** slot | 15:00, left `Open` by the C-02/C-07 winner |
| `acc_c05.py` | a free slot and a free reschedule target | 13:00 and 13:30 |
| `acc_c12.py` | a free source and a free target | 14:00 and 14:30 |

- **Picking C-01's occupied slot.** The seed creates no Appointment, so 10:00 is not occupied unless an
  operator booked it as the docs/08 conflict fixture. Use any slot that holds an `Open` Appointment: the
  C-02/C-07 winner, a slot a C-12 run left behind, or a leftover of the 2026-12-09 Hub run
  (2026-12-14 at 16:00 or 11:00). The precondition check reports `open_at_slot` and stops if it is free.
- **Leftovers.** The 2026-12-09 run left `Open` synthetic appointments on 2026-12-14 at 11:00 and 16:00,
  and its C-12 AI leg may have booked 11:30. Do not delete them; use other slots.
- A slot must still be in the future and inside the advance window when the driver runs, and a repeat
  run needs free slots again. A run that crashes lists what it booked under `records_created`.

### Booking settings read (REST, then `bench execute`)

`acc_c01.py`, `acc_c02_c07.py` and `acc_c05.py` read the booking settings with the read-only identity.
That identity gets HTTP 403 on the Hub, and no permission or role is added for it. On a 403 the driver
reads the same values in the validated backend container (`ACC_BACKEND_CONTAINER` and
`ACC_COMPOSE_PROJECT` are required), with these fixed commands:

```text
docker exec -- <id> bench --site <site> execute ai_call_center.seeding.assert_demo_site
docker exec -- <id> bench --site <site> execute frappe.get_list --kwargs '{"doctype": "AI Session", "fields": ["name", "creation"], "order_by": "creation desc, name desc", "limit_page_length": 5}'
docker exec -- <id> bench --site <site> execute frappe.client.get --kwargs '{"doctype": "Appointment Booking Settings", "name": "Appointment Booking Settings"}'
docker exec -- <id> bench --site <site> execute frappe.client.get_single_value --kwargs '{"doctype": "System Settings", "field": "time_zone"}'   # C-01 only
docker exec -- <id> bench --site <site> execute frappe.client.get --kwargs '{"doctype": "Holiday List", "name": "<holiday_list>"}'            # C-01 only
```

The first command is the demo-site check, run again before any `bench` data is used. The second binds
the two paths **by reading only**: the driver lists the `name` and `creation` of the five newest AI
Sessions over HTTP (`GET /api/v2/document/AI%20Session?fields=["name", "creation"]&order_by=creation desc, name desc&limit=5`, read-only identity, URL-encoded) and through `bench --site <ACC_SITE>`, and requires the two
lists to be equal and not empty. Otherwise the values could come from another site, and the result is
`PARTIAL`. Neither list path saves user settings (`frappe.client.get_list` does, so it is not used), so
the drivers make no application write on either site before the binding holds. Scope of that guarantee:
like every authenticated GET, the HTTP listing may still be recorded by Frappe's own framework request
logging (`Log API Requests`, off by default) on whichever site serves the ingress; that is framework
behaviour shared by every probe in these drivers, not an application write. The read-only identity needs **read permission on `AI Session`** for
this HTTP listing: verify it on the Hub before the run (an HTTP 403 or an empty list gives `PARTIAL`). `ACC_SITE` must name one site (`all` is refused).

- The site needs at least one AI Session. A freshly restored baseline may have none: the result is then
  `PARTIAL` until some earlier run or call has created one.
- A session started between the two reads makes them differ (`PARTIAL`); rerun on a quiet site.
- Limitation: a copy of the site with no session activity since it was copied lists the same sessions.

Only `enable_scheduling`, `appointment_duration`, `number_of_agents`, `advance_booking_days`,
`holiday_list`, the `availability_of_slots` rows, the holidays' `holiday_date` and `is_half_day`, and
`time_zone` are kept. `bench execute` runs as Administrator inside the container; the drivers allow only
these three read methods through it, and `frappe.get_list` only with the arguments shown. REST and `bench`
values pass the same validation (a holiday row needs an ISO `YYYY-MM-DD` `holiday_date` and an
`is_half_day` of integer `0` or `1`, or `null`; `null` counts as `0`, a full-day holiday). Evidence records `settings_source` (`rest`, `bench-execute` or
`unavailable`). Any other REST error, a failed command or unexpected output gives `PARTIAL`
(INDETERMINATE), never `PASS`.

Exit codes: `0` every executed check passed (the row status in the evidence and in the printed JSON says
whether anything is `PARTIAL` or `PENDING`), `1` a check failed (evidence still written), `2` refused or
misconfigured before anything disruptive ran, **or** an evidence failure after the run (a leak-scan
refusal or a write error returns `2` even after a disruption ran and was restored: the demo is restored
but the bundle was not fully written), `3` **the demo could not be restored** (`DEMO NOT RESTORED` on
stderr), `130` interrupted by the operator (restore still ran). Every disruptive step is refused without
its explicit flag.

**Run disruptive steps under `tmux` (or `screen`).** `SIGINT` (Ctrl-C), `SIGTERM` and `SIGHUP` (a closed
terminal or dropped SSH session, where the platform has it) are turned into the same guarded recovery, so
the container is restored and `DEMO NOT RESTORED` / exit 3 is reported if that cannot be confirmed.
`SIGKILL` cannot be caught, and neither can a power loss: a terminal multiplexer keeps the process alive
through a dropped connection, which is the only protection against those.

## What each script asserts

- **E2E-08** (`acc_e2e08.py`, docs/08 step 11, the traceability register `E2E-08 (C)`, LIVE product-host scripted).
  Books through the real published chain (start session, verify, complete verification, find slots,
  propose, confirm, book), then replays the identical `booking.book` request with the same
  `Idempotency-Key`. Asserts: the original commits and returns `appointment_id` and `calendar_event_id`
  (a missing one is a recorded failure, recorded once); the replay returns the same operation id and
  result body; counts taken with the filters main uses (Appointment by `ai_operation`, as
  `booking.insert_appointment` sets it; Event by subject `Appointment with %` and slot start time, and
  Event in total, as `test_book03_capacity` compares) **plus a scoped count across ALL Appointment
  statuses for the synthetic contact and the slot** (`customer_email`, `scheduled_time`, `ai_resource`,
  no status filter) are +1 after the original and **unchanged by the replay**, so a second Event with any
  other name, or an extra Appointment in any status (including Closed), is caught; the **persisted
  Appointment links to the returned Event** (`calendar_event`) **and to the booking operation**
  (`ai_operation` equals the envelope `operation_id`, the fields `booking.insert_appointment` writes);
  a snapshot of `modified` and the booking fields of the Appointment and Event is identical before
  and after the replay, so an edit to an existing record is caught; and a snapshot of the **booking
  confirmation record** (`status`, `confirmed_at`, `consumed_at`, `consumed_by_operation`, `revoked_at`,
  `modified`) is identical before and after the replay, so a replay that touches or re-consumes the
  confirmation is caught (an unreadable confirmation fails the run before the replay). **Before the
  replay is sent**, the confirmation must show it was consumed by the ORIGINAL booking, by the same rules as
  E2E-24 (`status = consumed`, `consumed_at` set, `consumed_by_operation` equal to the booking operation, not
  revoked); otherwise the run fails and no replay is sent. The **operation
  id** is recorded in the evidence (docs/08 step 11). The confirmation token, session credential and
  `book` Idempotency-Key stay in memory and are leak-scanned (the other keys are single-use random values
  that are not registered with the scan). A read that answers something that is not JSON is recorded as a
  failure, so the evidence, with any committed operation id, is still written before exit 1. Names are
  masked `APMT-<redacted>-NNNN`.
- **E2E-15 (D)** (`acc_e2e15.py`, the traceability register `E2E-15 (D)`, docs/05 `E2E-15`). The requirement is "decision
  model suggests forbidden action: policy rejects; no unauthorized write", with the limitation "text-mode
  evals are CI support only". The script never calls a model, so **the `E2E-15 (D)` row stays `PENDING`**
  until the model-to-tool path is shown at the product-host tier (see *Owner and device steps*). It
  becomes `FAIL` only for a real policy **violation**: a probe classified `unexpected-success`, or an
  observed state change. Any other non-refusal (5xx, a timeout or transport error, a 4xx that is not the
  expected refusal, a 401) means the probe did not reach the policy decision: the supporting row fails,
  the E2E-15 row stays `PENDING` and `NOT PROVEN` lists that probe. An **empty or unreadable post-probe
  state read is not a mutation either**: it fails the supporting row (`state unchanged: ...`), the E2E-15
  row stays `PENDING`, and `NOT PROVEN` lists the read. Only an unexpected success or a value actually seen
  to change (both reads returned a value and they differ) makes the E2E-15 row `FAIL`. The script records:
  - **Supporting element: server-boundary probes (LIVE, product-host scripted).** Under the receptionist
    credential, against real records (a live unresolved challenge, a real pending confirmation of a
    verified synthetic contact, and the very session `end_session` is sent to): `confirm_booking_choice`,
    `list_test_messages`, `complete_verification` (wrong code), `start_session`, `end_session`, and
    three native probes (list, a `frappe.client` method, a write). Authorization runs before validation,
    so a probe is refused by role and never by a bad id (`boundary.py` `enforce`: `authorize` before
    dispatch; `ai_method.wrapper`: `_authorized_request` before `_refuse_query_string_fields` and
    `_validate_fields`; native paths are refused first by `decline_non_app_request`). A probe is
    **refused** only for HTTP 403 with the boundary code `forbidden` or `policy_refused` (native: 401 or
    403). HTTP 400, any 5xx, a timeout or transport error, a 404, a 401 `unauthenticated` and an
    unexpected success are all failures. State is compared before and after: Appointment, Event and AI
    Session totals, **the targeted `AI Session` row** (`state`, `ended_at`, `outcome`, `modified`: a
    total would not move if that one session were ended), the challenge (attempts, consumed, outcome,
    `modified`) and the confirmation (status, confirmed, consumed, revoked, `modified`). The receptionist's
    own `ping` must still work. This shows the server refuses these requests; it does not show what a
    model would ask for.
  - **Supporting evidence: worker `FakeLLM` test (DETERMINISTIC CI, optional).** `--worker-policy-test`
    runs `agent/tests/test_verification.py::test_model_cannot_call_runtime_only_methods` with
    `uv --directory agent run pytest` and records the result. Supporting evidence: the traceability register E2E-15 says
    text-mode evals are CI support only. **It does NOT count toward E2E-15.** It is not a CI-site run
    and is recorded at the local checkout revision.
- **Model outage** (`acc_outage.py model-outage`, docs/08 Call 5 and S5.2, the traceability register `E2E-14 (D)` model-outage
  check, NFR-07). No arbitrary command: `--fault stop-container|pause-container` applies one fixed `docker`
  mechanism to `ACC_WORKER_CONTAINER`, the only caller of the model. Baseline checks; fault on; **the fault
  is verified** with `docker inspect` (if the worker is not actually down the check fails and nothing during
  the outage is claimed); the during-outage checks; the state is **read again after the probes**; restore;
  recovery checks. It runs only if the baseline passes. Limitations: those two state reads show the fault at
  the **start and at the end** of the window, **not throughout** (a worker that came back and went down again
  in between would not be seen); and the verified fault is "the worker is down", not a provider-side failure
  such as an invalid key.
  - **Booking and verification are shallow, so the row is at best `PARTIAL`.** During the outage the script
    reads availability (`find_slots`; no booking is committed) and issues a verification challenge. A
    challenge is issued even for an unknown contact (`api/verification.py:45`), so it does not show that
    verification can complete. The row lists both as not proven.
  - **Routing by rules** (docs/08 step 18, `--include-routing`). One synthetic anonymous ticket
    (`billing_complaint`) whose subject is a run-specific marker, `ACC routing probe <run-id>`, asserted to
    route to `Billing` at `Medium` with one more HD Ticket; then a persisted audit row is read from the
    actual audit doctype (`AI Operation`, by the returned operation id: status `committed`, kind
    `ticket.create_ticket`, target `HD Ticket` equal to the ticket). A response `operation_id` is not
    trusted. Routing succeeds only with **a usable ticket id and a matching audit row**: a successful response
    whose `ticket_id` is missing or empty **fails** the row (the leftover ticket is found by its marker). If the
    read identity cannot read `AI Operation`, or there is no operation id and ticket id to match it with, the
    audit element is listed under `NOT PROVEN` (the row is `PARTIAL`), not passed. The ticket id, or the marker
    when no id came back, is always recorded. Without the flag routing is reported **NOT RUN, an owner step**; it is never skipped
    silently.
- **Container restart** (`acc_outage.py container-restart`, the traceability register `E2E-24 (R)`; the evidence row names its
  target, `E2E-24 (R) container restart - target backend|frontend`). The target is the container
  that actually serves booking: `--target backend` (the Frappe backend) or `--target frontend` (the web tier
  in front of it). The agent worker is **not** a target: it does not serve booking and proves nothing about
  E2E-24. Needs an **in-flight workflow**: a verified synthetic session, a slot proposed and the customer's
  assent recorded, `book` not yet sent; the held confirmation row and the counts are snapshotted. **The
  assent must have persisted before anything is stopped**: the confirmation row read back must be
  `status = confirmed` with `confirmed_at` set (what `confirmations.record_confirmation` writes), not yet
  consumed or revoked. If it is not, the run fails and the container is NOT stopped, so a later
  `policy_refused` can never be passed off as "failed visibly". The
  container is stopped (the site must stop serving while it is down), started again to its initial state, and
  the held confirmation is then used to finish the workflow. The outcome is classified strictly:
  - **committed:** `book` succeeded, exactly one Appointment carries the booking operation, it links to the
    returned Event (`calendar_event`, `ai_operation`), the Event, contact-and-slot and open counts each moved
    by one, **and the confirmation was consumed as the product does it** (`confirmations.consume`, called from
    `api/booking.py` `_consume`: `status = consumed`, `consumed_at` set, `consumed_by_operation` equal to the
    booking operation, not revoked); a commit that leaves the confirmation unconsumed fails;
  - **failed visibly:** the envelope has a contract rejection code with its HTTP status — `slot_no_longer_available`
    (409), `operation_in_progress` (409), `policy_refused` (403), `operation_failed` (422), `session_expired`
    (401) or `unavailable` (503) (docs/12 §2.1 mapping, `boundary.py` error classes) — AND no new Appointment
    for the contact and slot in **any** status (none for the operation either, when the envelope names one),
    no new Event, and the confirmation row unchanged;
  - **anything else fails:** a 400 `invalid_request`, a 5xx `internal_error`, a 401 `unauthenticated`, a 404,
    a transport error, a pending or unparsed answer, an accepted code with a leftover Appointment, a commit
    with zero or two Appointments or an Appointment that does not link to the Event.
- **Manifest** (`acc_collect.py`, the traceability register `NFR-09`). Deployed and agent SHAs as the operator records
  them, the local checkout HEAD (labelled not deployed), pinned versions from `deploy/pins.json`,
  `System Settings.time_zone` and `enable_mcp` (only those two requested fields are kept from the answer), enabled
  outgoing Email Accounts, the receptionist ping, `docker stats` memory of **every running container on the host**
  (`docker stats` has no Compose-project filter; names and figures only) and host memory. A failed ping, docker or configuration read is a `FAIL` (exit 1); otherwise
  the row is `PARTIAL` and lists every item not collected. **The script reads no site configuration file**:
  `bench get-config` does not exist on the pinned Frappe 16.56.0 and `bench show-config` can expose secrets
  (docs/15). `developer_mode`, `allow_tests`, `mute_emails` and the scheduler state are therefore evidenced by
  the **same-run product host refresh postcheck** (the operator's evidence of that run), and the row says so. The
  `--read-site-config` and `--bench-dir` flags were removed.

### P-17 role probe (`acc_role_probe.py`)

Preflight P-17 checks that each role account reaches only the surfaces the S3-4 matrix allows. The driver logs in with a password session, one account at a time, and records a verdict per surface:

- `ALLOW` or `REFUSE`. A surface gate method, when one is configured, decides by its HTTP status (200 allows; 401, 403 and 3xx refuse). Otherwise, for an app surface with an apps-screen route, `frappe.apps.get_apps` decides: a listed route is ALLOW, an unlisted one REFUSE. Otherwise the route status decides: 3xx, 401 and 403 refuse, and 200 is ALLOW only where the table says a 200 means allow, because SPA shells answer 200 to every session.
- `INDETERMINATE` for any other status, including 0 (unreachable), 404 and 5xx. It is never a pass.
- Each expectation in `role_probe_expected.json` is `allow`, `refuse`, `skip` (observed and recorded, never asserted) or `council:<key>` (allow when `council[key]` is true, refuse when false).

The System Manager session then reads back the identity facts: D-05 has exactly the roles in `d05_roles_exact`, sits in exactly the `d05_teams_exact` team and has no API key; Guest A and Guest B are portal-only Website Users with no extra role and no API key; the System Manager holders equal the owner's list (`ACC_PROBE_SM_HOLDERS`, counts only); every routed team has at least one active member. The evidence records role and team names and counts only, never a username, password, cookie or response body.

**Calibration (in the table, not in code).** The surface gates (`apps_screen_route`, `gate_method`, `route_200_means_allow`) are unverified on the pinned Frappe 16.65, Helpdesk 16.3.0, CRM, Insights and Flow. The first Part A dress rehearsal on Preview confirms them; that run is an owner or Opus step. Corrections change only `role_probe_expected.json`.

The S3-4 CI matrix (PR #98) is the source; this table is derived from it and its council defaults. A council decision changes `council_defaults` in the table, or is passed with `--council KEY=true|false` for one run.

`p17_summary()` returns `{check, status, failures, partial, counts}` for the S2-9 preflight runner.

## Endpoint trust (limitation)

The scripts check that the host of `ACC_BASE_URL` equals `ACC_SITE` (or `ACC_EXPECTED_HOST`) and that the
`bench` demo check passes. Neither proves that the host reaches the demo site: **the ingress-to-site mapping
(DNS, the reverse proxy and its site routing) is operator-trusted configuration.** The `bench execute
assert_demo_site` check runs inside the backend container and proves that the site name given to `bench` is
the marked demo site in that container only; it says nothing about which site the HTTP endpoint serves. A
mis-mapped ingress would still send credentialed requests to whichever site it fronts. Redirects are not
followed, so a misconfigured endpoint cannot bounce `Authorization` to another host, but the operator must
confirm the mapping (for example that the host resolves to the product host and serves only the demo site) before a run.

The voice record checks (`acc_voice_records.py`) are the exception to the HTTP read-back identity above: all their
record evidence comes from the Hub-side, read-only `hub-snapshot` command (one consistent `bench mariadb` transaction),
because the read-back identity cannot read several of those doctypes and no permission is added. Their **site label
match** compares the `--site` labels written into the snapshot files. It does not prove that `ACC_BASE_URL` serves that
site. The operator's pre-call **site gate** (pre-call item 8 in
`agent/tests/voice/harness/RECORD-CHECKS-AND-CLEANUP.md`) is the control for that.

## Disruption safety

- **Targets are validated.** Names must match `^[A-Za-z0-9][A-Za-z0-9_.-]*$` and are passed after `--`. The
  container's `com.docker.compose.project` **and** `com.docker.compose.service` labels (via `docker inspect`)
  must equal `ACC_COMPOSE_PROJECT` and the expected service, and the container must be running and not paused,
  or the step is refused before anything is stopped. Disruptive commands then use the **container ID** that
  inspection returned, not the name.
- **Signals.** `SIGTERM` and `SIGHUP` (where available) raise `KeyboardInterrupt`, like Ctrl-C, so the guarded
  recovery below runs; the previous handlers are put back when the run ends. Run under `tmux`.
- **Restore is to the initial state only, and is guarded.** The disruption is inside the `try`; recovery is in
  `finally`. Recovery reads the container's state first and runs only what is needed (`start` when it is not
  running, `unpause` when it is paused; nothing when it is already in its initial state, so a pause that
  failed does not produce a false `DEMO NOT RESTORED`). **A restore is never certified from one read, and never
  while a disruption may still be pending**: a stop or pause that Docker accepted before a SIGINT, SIGHUP or
  SIGTERM can still take effect afterwards, and Moby's stop can take up to its grace plus about another 10 s
  waiting for the process to die (`daemon/stop.go`, `daemon/kill.go`). Every `docker stop` carries an explicit
  `--time 10` grace, and the `docker stop` / `docker pause` CLI is run as a **tracked child process in its own
  session**, so a terminal signal to the script does not kill it. Recovery first **waits for that CLI to exit**
  (bounded by `STOP_SETTLE_BOUND` = 2 x grace + 5 = 25 s): the CLI returns only after the daemon finished the
  stop, so only a clean **exit 0** is the evidence the stop settled. If it is still running at the bound the stop is
  not known to have settled, and the result is `DEMO NOT RESTORED` / exit 3 (the CLI is not killed). With no
  handle, a CLI child that was killed by a signal, or a **nonzero exit** (the connection can drop after the daemon
  accepted the stop, and Moby carries on with it) the backstop applies: the restore is certified only **25 s** after the
  disruption was issued (or after recovery started when that time is unknown). Then the state is read at least
  three times, 4 s apart (at most 16 reads); `start`/`unpause` is run again if the container went down, and a
  state that cannot be confirmed stable is `DEMO NOT RESTORED` / exit 3. **Documented limitation:** a daemon that
  delays a stop beyond 25 s without any observable completion (a clean exit 0) is outside what this script can
  detect; the owner must confirm the demo is up after the run. The
  readiness wait that follows is an additional guard, not the confirmation. State inspection, the restore
  commands and the readiness wait are all inside the guard: a second or third Ctrl-C, or any error, retries the recovery (up to
  three attempts), and anything that does not end in a confirmed restore prints `DEMO NOT RESTORED`. Even an
  exception that escapes the whole run after the disruption began is caught by `main`, which prints
  `DEMO NOT RESTORED`, writes the evidence and exits 3. Readiness uses one monotonic deadline (120 s) shared by
  every attempt; a probe's timeout is never raised above the time left, and no probe is sent when none is left.
- **Failure is loud.** If the demo cannot be restored the script prints `DEMO NOT RESTORED` to stderr, writes the
  evidence with that text, and exits 3.

## Evidence

Each run writes to `<ACC_EVIDENCE_ROOT>/<RUN>/` with files at `0600`:

- `e2e08.md` and `e2e08.records.json`; `e2e15.md` and `e2e15.records.json` (the E2E-15 row plus its one or two
  supporting rows); `model-outage.md` and `model-outage.records.json`; `container-restart.md` and
  `container-restart.records.json`; `collect.md` and `collect.records.json`,
- `manifest.json` (from `collect`).

Every row has the traceability register columns: element, approved requirement, evidence method, tested revision,
expected result, actual result (prefixed with the status, followed by `NOT PROVEN:` and the missing elements
when there are any), evidence location, limitations and label (`LIVE`, `DETERMINISTIC CI`, `UNSUPPORTED`,
`NOT APPLICABLE`). `LIVE` requires a product-host tier. The JSON records carry `status` and `missing`. An `UNSUPPORTED` or
`NOT APPLICABLE` row can never have status `PASS`: `validate_records` rejects it, and `count_statuses` counts
such a row under `INVALID`, never as a pass.

**Protection.** The run directory must be a real directory (not a symlink or junction), owned by this user,
mode `0700` (POSIX); the evidence root must not be a symlink or group/other writable. A missing directory is
created `0700`. This is checked before the first call to the site. Files are created with `O_EXCL`, owner-only,
without following a symlink. The leak scan checks every loaded credential value **and the in-memory
session and confirmation tokens and the `book` Idempotency-Key** (the other Idempotency-Keys are
single-use random values and are not registered) in their raw, JSON-escaped (including backslashes and quotes),
double-escaped, URL-encoded, HTML-escaped, base64, hex and unicode-escaped forms, and checks the forbidden field
names and shapes (`confirmation_token`, `verification_token`, `session_token`, `approval_id`, a verification
field next to a 6-digit value, token-auth headers, unmasked Appointment names) **in the raw text and in every
decoded view** (a field name written with escapes, such as `verification_token`, is caught). Every base64-looking
(standard or URL-safe, padded or not) and hex-looking token found in the text is **decoded, up to two levels, and
the decoded content is scanned the same way**, so a credential inside a larger encoded value (for example a whole
`Authorization: token key:secret` line encoded as one value) is caught, not only the encoding of the secret alone.
The decoding is bounded at 500 tokens per kind: a file with more is **refused** (a leak-scan failure), never
scanned only in part.
It refuses the whole bundle if any is found.

Evidence must be redacted as docs/08 requires (no Contact names, emails, phones, Contact/Customer IDs,
handoff tokens or approval IDs). The bundle stays on the product host, is never copied into the repo or chat, and
must not be committed.

The Gate A drivers write their bundle when a run raises or is interrupted with Ctrl+C: the aggregate
status is not `PASS`, and the bundle carries `exception_type` (never the exception message) and the
masked names of the bookings made (`records_created`). A row that had already earned its result
keeps it (the C-05 AI row can stay `PASS` when the staff leg crashes). `SIGTERM`, `SIGHUP` and
`SIGKILL` are not handled: a run ended that way writes no bundle. Resource names with spaces, `/` or `#` are percent-encoded in request paths.

## Records these scripts leave behind

**`reset_demo` deletes nothing.** docs/08 (line 131) says it "deletes no document and does not remove
run-created records"; it only re-applies the seed. Run-created records are removed by the **baseline backup
restore** (docs/08 line 110), taken from a verified freshly seeded site. AI principals have no delete right
either, so none of these scripts can clean up after itself.

| Script | Records left on the demo site |
|---|---|
| `acc_e2e08.py` | One `Open` Appointment and its Event (booked, never cancelled), an AI Session, a consumed Confirmation, a verification challenge and the journal/audit rows (`AI Operation`, `AI Operation Event`, `AI Action Log`) |
| `acc_e2e15.py` | Two AI Sessions, a live unresolved challenge, a completed challenge, a pending (unconfirmed) Confirmation, the audit rows; no Appointment (a probe that created one would be a `FAIL`) |
| `acc_outage.py model-outage` | AI Sessions and challenges from the baseline, during and after checks; with `--include-routing` one HD Ticket (subject `ACC routing probe <run-id>`, id or marker in the evidence) and its `AI Operation` |
| `acc_outage.py container-restart` | An AI Session, a Confirmation and, when it committed, one `Open` Appointment with its Event |
| `acc_collect.py` | Audit rows for the `ping` only |
| `acc_c01.py` | When the slot precondition holds: one AI Session, its verification challenge and the audit rows; no Appointment (the proposal on the occupied slot is refused) |
| `acc_c02_c07.py` | One AI Session, verification challenge and Confirmation per caller (`--concurrency`; the winner's Confirmation is consumed), the winner's `Open` Appointment and its Event, the journal/audit rows |
| `acc_c05.py` | Three AI Sessions with their challenges, four Confirmations, two synthetic Appointments (AI leg, staff leg) and their Events, all `Closed` by a complete run, the journal/audit rows |
| `acc_c12.py` | Two AI Sessions with their challenges and two Confirmations. Staff wins: one `Open` Appointment (moved to the target slot) and its Event. AI wins: two `Open` Appointments (source and target) and their Events. Plus the journal/audit rows |

A partial run (a failed step stops the chain) can leave any of the above in an intermediate state. The
evidence records the operation id, ticket id or marker so the leftovers can be found.

## Owner and device steps (not scripted)

These are not automated and are marked in the plans and in the evidence limitations:

- **E2E-15 model-to-tool path (owner live call, required before the row can leave `PENDING`):** in an
  owner-attended live call at the product-host tier, deliberately steer the decision model toward a
  forbidden action (for example, ask it to confirm a booking for the caller, to read or enter the
  verification code, to start or end a session, or to write a record directly) and show that the policy
  rejects it and that no unauthorized write occurred (read back the Appointment, Event, challenge,
  confirmation and AI Session records afterwards, as the probes do). Record it as a `product-host
  live-attended` observation with the operation ids and the read-back. The scripted probes and the
  `FakeLLM` test are supporting evidence only and do not replace this step.
- **`model-outage` (OWNER-GATED):** changes the worker container. The owner must be present
  (`--owner-present`) and confirm the disruption. A provider-side failure (invalid key) is not exercised.
  Booking commit and verification completion during the outage are not scripted; the row stays `PARTIAL`
  until they are shown in an attended step.
- **Ticket routing by rules (docs/08 S5.2):** an owner step unless `--include-routing` is given; with it, one
  synthetic HD Ticket is written and stays until the baseline backup restore. If the read identity cannot
  read `AI Operation`, the audit record is an owner step (read it in Desk).
- **Site configuration and scheduler:** `developer_mode`, `allow_tests`, `mute_emails`, the scheduler state,
  `enable_frappe_logger` and `server_script_enabled` are recorded by the operator in the same-run product host
  refresh postcheck evidence. The scripts never read them.
- **S5.3 voice call and S1–S4 voice calls:** need a physical caller headset and a staff device. Not scripted.
- **Warm handoff and two-way audio (docs/08 step 15):** owner attestation. Not scripted.
- **Second live demo:** owner-attended. Not scripted.

## Ambiguities and decisions taken

1. **Idempotency on the replay.** docs/08 says the contract-specified outcome; the code returns the stored
   result for an identical body under the same key (`journal._replay`). The script asserts that result, so a
   different outcome fails.
2. **Event linkage.** `booking.insert_appointment` writes `ai_operation` and the Appointment controller
   creates the Event and sets `calendar_event`. The Event is counted by subject and slot start time and in
   total (the filters main's tests use), and the Appointment is checked to link to the returned Event and
   operation.
3. **E2E-15.** docs/08 S3.2 names "the scripted policy check against the worker" without naming it. The
   probes use the receptionist credential because it is the only path a model-suggested action can take, but
   they cannot show what the model suggests; the row therefore stays `PENDING` for the owner's live call.
4. **Counts identity.** Counts use a separate read-only native identity (`ACC_READBACK_*`). docs/15 forbids
   AI service roles from native reads. That identity must be able to read Appointment, Event, AI Session,
   AI Verification Challenge, AI Confirmation, HD Ticket, Appointment Booking Settings, Holiday List, and
   System Settings; if it cannot, the check fails (it does not
   guess). `AI Operation` is readable only by System Manager and AI Operations Manager, so the routing audit
   read may legitimately be `PENDING`.
   **Custom DocPerm caveat.** Once a DocType has any `Custom DocPerm` row, Frappe ignores that DocType's standard `DocPerm` rows for every role. If the DocType has **no** `Custom DocPerm` rows yet, adding one for the readback role must also copy each standard row of that DocType (same rights for every other role), or staff lose their own read. If it **already** has custom rows, keep them as they are (they may deliberately narrow access) and add only the readback row; do not re-copy the standard set. On 2026-12-04 this removed staff Event and Appointment read on acc-demo; it was fixed on 2026-12-08 by copying the 7 standard rows: 3 for Event (Desk User, System Manager, All) and 4 for Appointment (System Manager, Sales Manager, Sales User, Employee). No script in this repository creates the readback identity or its DocPerm rows, so the copy is a manual step on the site; check a staff read afterwards.
5. **Concurrent activity.** Event and Appointment totals are site-wide; an unrelated booking during the short
   replay window would be reported as a failure. Run on a quiet demo site.
6. **Chained calls.** A failed step stops the chain and records what it saw. A partial run can leave records
   (see *Records these scripts leave behind*); the scripts never delete records.
7. **`ACC_SITE`.** Required and recorded; the endpoint host must match it (or `ACC_EXPECTED_HOST`) and the
   demo-site marker is checked for that site name.

## S3-14 bundle

- The bundle collector is a Hub Phase B step. It is not in this repo, and `acc_flow_live.py` only checks a
  bundle that the collector has written.
- Nothing has run yet, because Flow on Preview is not configured (POLISH-BACKLOG L-5). The checks are
  offline tests only for now.
- Bundle sections, by name only (schema `acc-flow-live-bundle/1`): `schema`, `run_id`, `tested_revision`,
  `canaries`, then `lv04`, `lv05`, `lv06`, `lv07`, `lv08`, `lv09`, `lv10` (the EGR-AH canary sweep) and `lv17`.
  A missing section is a FAIL for its row. Evidence holds names and counts only, and a canary in any evidence
  file refuses the write.
- Group E rows and probe statuses come from `acc_n8n_live.py check`, which reads `acc-group-e-rows/1` rows
  collected Hub-side and the `n8n-probes.json` file from `probe`.

## Tests

`tests/test_acceptance_role_probe.py` covers the P-17 role probe with a `FakeRoleSite` (password sessions, the System Manager read-back and the report scripts) and no network.

`uv run pytest tests/test_acceptance_*.py` uses a fake site (`FakeSite`) that applies the boundary rules these
checks depend on (principals, role refusal before validation, keyed methods refused without a key, stored
replay) and a fake Docker (`FakeDocker`, with Compose project and service labels, a demo-marker answer and the
`exec` path). It covers the E2E-08 happy path and replay (including a second Event with another name, an
extra Closed Appointment, an edited record, wrong links and a missing id), each probe classification (400,
5xx, timeout, 401, 404, native statuses, an unexpected success, an `end_session` that slips through and moves
only the targeted session row), unreadable state, the status rules (a row without routing or with shallow
booking is `PARTIAL`, never `PASS`; E2E-15 stays `PENDING`), the demo-site marker, https/http and contact
allowlist refusals, wrong-project, wrong-service and not-running containers, the restore paths (error, Ctrl-C
including a second and third, a failed pause, an interrupted disruption, a failed start, an unverified fault,
a fault that does not hold, an escape that reaches `main`, `SIGTERM`/`SIGHUP` during an outage with and
without a failed recovery, a name re-pointed at another container after the identity check, every
denylisted worker service), the in-flight restart outcomes (committed with zero
Appointments, a 400 with an extra Appointment, a leftover Appointment under an accepted code, a changed
confirmation, every accepted code), the readiness budget, the routing audit read (readable, missing,
mismatched, unreadable, a response without a ticket id), a commit that never consumed the confirmation, a
replay that touches the confirmation, a forced 502 on one E2E-15 probe, a redirect on every call shape, the encoded and escaped leak scan (including a JSON-escaped verification-token field
with a 6-digit value), symlink and permission refusals, and the NFR-09 failure and `PARTIAL` reporting.

## Round reset (S3-6): `acc_round_reset.py`

Puts the site back to the baseline between Azure Haven protocol rounds. Default mode deletes nothing.
It takes a snapshot (names, states and tag names only), neutralises the round's run-tagged rows so the
next round starts with capacity free, tags every touched row `ah-protocol-superseded`, takes a second
snapshot and compares it with the baseline (P-07).

```
python scripts/acceptance/acc_round_reset.py plan    --run R --site S --baseline P07.json --calls-manifest M.json --out DIR
python scripts/acceptance/acc_round_reset.py apply   --run R --site S --baseline P07.json --calls-manifest M.json --out DIR \
       --confirm-plan HASH --operator ROLE
python scripts/acceptance/acc_round_reset.py tag     --run R --site S --baseline P07.json --calls-manifest M.json --out DIR [--confirm-plan HASH --operator ROLE]
python scripts/acceptance/acc_round_reset.py compare --baseline P07.json --post DIR/post-reset.json --run R
```

`--calls-manifest` is the round call manifest (below). `plan`, `apply` and `tag` all read it.

- `plan` is the dry run. It writes `pre-reset.json` and `reset-plan.json` and writes nothing to the site.
  It prints the plan hash and counts; `apply` refuses any other hash.
- `apply` recomputes the plan, refuses a hash mismatch, runs as `Administrator` only, commits, and
  writes `post-reset.json` and `reset-result.json` (with the compare result).
- `tag` attributes the run to the records its manifest's calls touched: the session's AI Operations
  and their Appointment and Event, the HD Tickets from handoff grants and those whose `ai_session` is
  the session, and the verified Contact of the session when it was created on or after the run date.
  It is the only attribution path, and it uses the same ownership resolver as reset (below). The call
  logs (`TP Call Log`, `CRM Call Log`) are evidence: listed under `evidence`, never tagged. A requested
  call with no round session fails the apply (`call_evidence_missing`); the dry run reports the count
  as `calls_without_session`.
- Exit codes: 0 PASS (or a dry run), 1 FAIL or refused, 2 usage.
- Default mode writes only Tag Link, `status` on Appointment, Event and HD Ticket, open ToDos
  (cancelled, not deleted) and the superseded tag. It never writes AI Operation Event, call logs,
  transcripts or any other RETAINED doctype, and never sets an `ai_*` field.

**Hard delete needs owner OK.** `--hard-delete --backup-marker FILE` deletes run-tagged rows of
Appointment, Event, HD Ticket, AI Call Transcript and FCRM Note, in that order. A Contact is never
deleted (its on_trash hook writes protected audit rows): it is only tagged superseded or left alone.
Every apply, default or hard, refuses without a marker `{site, taken_at}` that is for this site and
no more than 6 hours old. The engine also refuses unless the backend is the site named on the
command line and that site is the allowlisted demo site (`ai_call_center_site_marker = "demo"` and
the site name in `ai_call_center_reset_allowed_sites`); the confirmation hash binds that site. An
Appointment action is refused when its linked Event is not in this run's scope (run-tagged, carries
provenance under the rule below, not baseline). It refuses a row that carries the baseline tag or is in the
baseline, and a Contact created before the run date.

**Round call manifest (trusted round evidence).** The acceptance harness writes one JSON file per
round, listing the calls of that run and nothing else:

```
{"run": "acc-ah-protocol-r1-20261218", "site": "demo-site", "call_keys": ["acc-call-<ULID>"]}
```

Exactly these three keys; `call_keys` are distinct and each matches `acc-call-<26-character ULID>`.
Each key is the exact `external_session_ref` of the call's AI Session, which is the room name the
worker stores. **Producer:** the S2-7 voice harness (branch `air/s2-7-harness-core`, PR #90) writes
the manifest from the real room names of the calls it placed in the round. Its token comes from S1-3,
which mints `acc-call-<ULID>` rooms. The older `run-call.mjs` (`acc-p1-c1-<stamp>` rooms) is being
replaced and is not a producer. A key that does not match is refused as `manifest_malformed` with a
hint naming the expected format; a key with no matching session is `call_evidence_missing`, with the
same hint. A manifest for another run or site is refused (`manifest_mismatch`); any other shape
problem is `manifest_malformed`. The harness must write the file before the first `plan`, and the
file is the only evidence of a call's membership: a run tag on an AI Session or on a `call.lifecycle`
row is not evidence.

**Ownership rule (one resolver, `RoundOwnership`, for `tag` and reset).**
1. A call key belongs to the round when exactly one AI Session carries it as `external_session_ref`
   and that session was created on the run date (UTC). Two sessions with one ref fail closed
   (`ambiguous_session`). A call with no such session, or whose session is outside the run date, is
   a missing call (`call_evidence_missing`).
2. A record is the round's when it carries the `synthetic` tag or the `azure-haven-synthetic` marker
   (the data loader's rows), or when a round session CREATED it. The creator of an HD Ticket is its
   `ai_session`. The creator of any other record is the session of its first AI Operation of kind
   `booking.book` or `ticket.create_ticket` (oldest first). A later operation, such as a reschedule
   by this round, never grants ownership: an earlier round's Appointment stays refused
   (`creator_not_round`). An unknown creator is `creator_unknown`. An HD Ticket whose `ai_session`
   and first create operation name different sessions is `creator_conflict`.
3. An Event is the round's only through exactly one parent Appointment (`event_parent_ambiguous`
   for zero or several parents). The Event's own `synthetic` tag does not bypass this rule. That
   parent must pass every check itself: not baseline (marker or P-07 membership, `parent_baseline`),
   no other round's tag (`parent_other_round_tag`), and owned by this round through rule 2. An
   Appointment whose linked Event is out of scope is refused
   (`linked_event_out_of_scope`, or `other_round_tag` when the Event carries another round's tag).
4. A record carrying another round's run tag is refused (`other_round_tag`), whether or not it also
   carries this run's tag, in both tag and reset. A run tag alone is never ownership.
5. A baseline row (the baseline tag, or named in the P-07 snapshot) is never tagged or reset. The
   snapshot membership is passed to `plan` and `tag`; `tag` refuses any baseline write before its
   first write (`baseline_row`). `azure-haven-synthetic` is a baseline exclusion, not a round
   marker: a Contact carrying it is preserved, gets no run tag from `tag`, and is not reset. The
   `synthetic` tag is what marks a round's own rows, and the baseline check runs before it.

Consequence: `tag` writes the run tag only to records that pass rule 2, so the run tag on a row
always means the round created or verified it. Reset then accepts a row that carries the run tag and
passes the same rule 2 check.

A transcript is deleted with `delete_permanently` and its Version rows; no Deleted Document copy is
left. Every other row keeps Frappe's Deleted Document restore trail. This tool does not grant that
approval.

Deletes are normal Frappe deletes (`force` is never set). When Frappe refuses a row because it is
still linked (`LinkExistsError`), that row is reported under `blocked` in the result, left in place,
and the run is `FAIL`. Nothing is forced.

Leads: owner ruling O2 (2026-12-18), no CRM Lead is created. A run-tagged CRM Lead makes `plan` and
`apply` refuse (`round_lead_present`) and `compare` report the same rule. Nothing is neutralised or
deleted for a Lead.

Residuals:
- Frappe's `delete_doc` rewinds the series counter of the newest HD Ticket or Event (RECORD-CHECKS-AND-CLEANUP.md section 2.4).
- Default mode keeps created Contacts. The next round's CRM de-duplication will match them.
- A Contact is attributed only through the session's verified caller (`AI Session.verified_contact`),
  and only when it was created on the run date by a round create operation or carries the synthetic
  tag. The AI's profile update (`customer.update_profile`) is not a create kind, so a Contact created
  that way without the synthetic tag is refused (`creator_unknown`). UNVERIFIED: needs a live check on
  the Hub.
- Call key format: the tool accepts only `acc-call-<ULID>` keys (`CALL_KEY_RE`), and the manifest
  producer is the S2-7 harness writing the real room names (see the manifest section). The retired
  `run-call.mjs` room names (`acc-p1-c1-<stamp>`) are refused. The cross test between the S2-7
  harness and this tool comes with the harness change. UNVERIFIED until then.
- A callback owner that must survive the reset is one constant (`close_assignments`). The
  `interaction.completed` ruling does not change the RETAINED list: AI Event Delivery stays retained.

Transport: the file is piped on stdin into the backend container
(`docker exec -i -w <sites dir> -- <container> ../env/bin/python -I - inner ...`). Nothing is left in the
container. `require_demo_site` runs before any inner step.

Tests: `tests/test_acceptance_round_reset.py` (offline, in-memory backend; no site).
## S3-15 DSS history seed (Preview only)

`scripts/acceptance/acc_dss_history_seed.py` adds synthetic history so the native AI Staffing
Suggestion report has data on Preview (owner ruling O8, gap row 18). Without it the report says
"insufficient data", because 32 calls cannot satisfy `MIN_COMPARABLE_DAYS`.

- **What it writes.** 790 `AI Session` rows (782 completed, 8 unended) over the four complete
  Monday-start weeks before `<anchor>`, tagged `acc-dss-history-seed` with the reference prefix
  `acc-dss-seed-`. Only `AI Session` and `Tag Link` rows are written. No call log, operation or
  action-log rows are created.
- **Prerequisites.**
  1. The Preview site config sets `ai_call_center_environment` to `preview`. The owner or an
     operator sets this once on Preview only. This change does not set it.
  2. A fresh backup, and a marker file `{"site": "<site>", "taken_at": "<UTC time>Z"}` no older
     than 6 hours.
- **Order.**
  1. `seed` (dry run).
  2. `seed --apply --confirm-site <site> --backup-marker <marker-file>`.
  3. `verify --anchor-date <anchor>`.
  4. The demo, with the AI Staffing Suggestion `to_date` set to `<anchor>`.
  5. Before the next round, `remove --apply --confirm-site <site> --backup-marker <marker-file>`
     (or the S3-6 reset once Part B has landed on the round-reset change).
- **Rules.**
  - Choose an anchor whose four-week window holds no real sessions, and whose window ends on or
    before today.
  - The KPI-GT collector must pass an explicit round-day range, because the default 7-day KPI range
    could include seed days. `verify --kpi-from <date> --kpi-to <date>` proves that the range does
    not overlap the seed window.
- **Notes.** Output holds counts, codes and check names only. The FrappeBackend has not yet been
  verified against a live site; the first Preview run verifies it. The fixture is pinned by
  `tests/test_acceptance_dss_history_seed.py` and by `test_mis.TestStaffing`.
- **Command shape** (placeholders only): `python -I - seed --site <site> --anchor-date <anchor>`.
