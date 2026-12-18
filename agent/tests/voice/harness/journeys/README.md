# Web journeys (S3-8)

WJ-01..WJ-06 check the website, the Helpdesk portal and the staff Desk as a guest and as Front Desk staff would use them. The suite runs in the ACC harness because it needs the Helpdesk portal, the staff Desk and two Playwright contexts. The website repo keeps its own offline Wren checks.

## Running

```
npm run journeys:plan                      # default: --offline, plan JSON only, exits 0
node journeys/run-journeys.mjs --live --run-tag acc-ah-protocol-r<N>-<YYYYMMDD> [--journeys WJ-01,WJ-03] [--env-file <path>] [--out <dir>]
```

- `--offline` (default) validates the arguments and prints the journeys, roles, env key **names** and budgets. It launches no browser, makes no network call and writes no file.
- `--live` needs `ACC_JOURNEY_TARGET=preview`, a round run tag (`^acc-ah-protocol-r\d+-\d{8}$`; the baseline and `synthetic` tags are refused), and the credentials named below. Values come from the environment or `--env-file`, never from a flag.
- `DEBUG` and `NODE_DEBUG` are refused (exit 2), as in `lib/guard.mjs`.
- Exit codes: `0` all good; `1` a FAIL; `2` refused before the run; `3` the leak check removed files; `5` no FAIL but a required journey is BLOCKED.

## Environment key names

| Key | Use |
|---|---|
| `ACC_JOURNEY_TARGET` | must equal `preview` |
| `ACC_PREVIEW_FRAPPE_URL` | Frappe site origin (Desk, Helpdesk, `/help`) |
| `ACC_PREVIEW_SITE_URL` | connected website root; same origin as Frappe |
| `ACC_PREVIEW_SITE_URL_INSECURE` | optional: an `http:` non-localhost URL of the same site (WJ-05) |
| `ACC_GUEST_A_USER`, `ACC_GUEST_A_PASSWORD` | guest A (WJ-01..05) |
| `ACC_GUEST_B_USER`, `ACC_GUEST_B_PASSWORD` | guest B (WJ-03) |
| `ACC_STAFF_USER`, `ACC_STAFF_PASSWORD` | D-05 Front Desk agent (WJ-01, WJ-02, WJ-06) |

Credentials are required only for the roles of the selected journeys. Session cookies stay in the browser contexts; nothing is written with `storageState`.

## Journeys

| ID | Required | Roles | Result when not ready |
|---|---|---|---|
| WJ-01 | yes | guestA, staff | BLOCKED `s3_9_not_deployed` if the reserve form (website #28, ACC #110) is not on Preview |
| WJ-02 | yes | guestA, staff | falls back without the `Complaint` type (step `complaint_type_unavailable`) |
| WJ-03 | yes | guestA, guestB | BLOCKED `guest_b_has_no_ticket`; read-only clients |
| WJ-04 | no | guestA | runs on a fresh page; asserts zero live Wren POSTs |
| WJ-05 | yes | guestA | insecure-context variant; mic-denied is `NOT_REACHABLE` (`token_before_mic`) |
| WJ-06 | no | staff | BLOCKED `flow_selector_pending` until `flow-panel.mjs` holds the pinned selectors (OQ-3) |

Live order: WJ-03, WJ-04, WJ-05, WJ-01, WJ-02, WJ-06.

## Guards (no paid call)

Every journey context aborts `**/azure-haven/api/call-token*`, `…handoff.request_grant*`, `…call_panel.join_config*` and `**/acc-worker/**`, and counts each attempt. An attempt fails the journey with `call_attempt`. Cross-origin requests are aborted and counted, which is not a FAIL. The Wren POST budget is one per run (`MAX_LIVE_WREN_POSTS`).

## Tags and data

Journey tickets get the `synthetic` tag and the run tag. They never get `azure-haven-synthetic`, so the S3-6 reset can remove them. No users are created, nothing is reset, WJ-03 writes nothing, and a guest never sets `priority`, `agent_group`, `_assign` or an `ai_*` field.

## Evidence

`out-journeys/<run-tag>-<UTC stamp>/` holds `report.json` (names, counts, statuses, booleans and reason codes only) and masked PNG screenshots in `shots/`. There is no video, HAR or trace. The existing leak guard scans every file; a leak deletes the file and leaves only a refusal report.

## Files

- `config.mjs`: IDs, roles, the run-tag rule, env key names, argument parsing and live config.
- `contexts.mjs`: two-context helper (`CONVERGE(S2-8)`; OQ-2).
- `driver.mjs`, `frappe.mjs`: narrow page adapter and native REST client (read-only mode).
- `guards.mjs`, `access.mjs`: request guards, isolation classifiers, code-leak checks.
- `evidence.mjs`, `staff-leg.mjs`, `flow-panel.mjs`: reports, the staff fixture (mirrors S3-11), the Flow selectors.
- `wj-01.mjs` .. `wj-06.mjs`, `run-journeys.mjs`.

Unit tests are in `test/journeys.test.mjs` (fakes only). They run under `npm test`. CI runs them once S3-13 adds the harness tests to the `agent` job (OQ-1).
