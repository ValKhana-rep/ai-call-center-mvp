---
name: verify-acc
description: Run or debug the ACC verification lane (acc-lane, covering the AH-04 booking, staff handoff, recovery and guard stop on a fresh Frappe site); use when a lane run fails or to reproduce it
---

# verify-acc

The ACC verification lane runs four scenario groups against a real Frappe site that the CI job
`acc-lane` builds and serves. It lives in `.github/workflows/acc-lane.yml` (job `acc-lane`, and the
advisory job `lane-evidence`) and in `agent/lane/` (`test_ah04_lane.py`, `test_handoff_lane.py`,
`test_s14c_unanswered_lane.py`, `test_s14c_f1_stop_lane.py`; the job runs `pytest lane`).

Scope: lane-owned checks only. The full `ah-check` (`scripts/acceptance/`) is not wired in, and the
dining request ticket (`request_table`) is not driven. A docs-only change gets a recorded no-op PASS
(see Launch). Per-feature status is in `features/README.md`. Check counts go stale, so this file names
the tuples in the code that hold them instead of counting them here: `REQUIRED_CHECKS` (AH-04 in
`test_ah04_lane.py`; handoff and unanswered recovery in their own modules), `STOP_CHECKS` (guard stop) and
`CLEARED_CHECKS` (staff-left reset).

## Launch

- Triggers: `pull_request` to `main`, `merge_group` (`checks_requested`), and `workflow_dispatch`.
- Reproduce on a branch without a PR: `gh workflow run acc-lane.yml --ref <branch>`. Dispatch runs use
  the head commit of that ref and are never cancelled by a newer run. A newer push cancels an older
  pull request run.
- The job is not in the `ci` gate. `ci.yml`, `REQUIRED_JOB_COUNT` and the rulesets do not list it.
- Service containers (MariaDB, Redis) start before the job steps. After checkout the job classifies the
  scope. A pull request or merge-group diff is docs-only when every changed file is `*.md` (any path) or
  under `.claude/skills/`, and no symlink, submodule or other special file changed. It records a
  docs-only PASS with no checks, and skips every heavy step, the cleanup included. A dispatch, an empty
  diff, any other file, or a classification error takes the full path.
- Setup steps, in workflow order (free disk and steps 2 to 6 run only on the full path):
  1. Hosted-runner tripwire (must stay first), checkout with `persist-credentials: false`, then the scope
     classification.
  2. Free disk, then Python 3.14.10 and Node 24.22.3, then Yarn and hash-locked `frappe-bench`
     (`deploy/lib/pins.py validate`, `get`, then the Yarn checksum check).
  3. `pins fetch` of Frappe and every app by commit SHA, `bench init`, `bench get-app` for each,
     `pins verify-apps`, then a copy of `apps/ai_call_center` into the bench. `character_set_server`
     is set to utf8mb4 first.
  4. Hash-locked Flow packages from `deploy/requirements-flow.txt`.
  5. `bench new-site`, `install-app erpnext crm telephony helpdesk ai_call_center`, `migrate`.
     The job fails if Frappe logs a skipped fixture. Then `scripts/ci_frappe_site_checks.py seed`,
     and `allow_tests` set to true.
  6. Lane configuration (below), then gunicorn, then `uv` 0.13.10 and the lane run.
- Lane configuration, on this disposable site only:
  - The encryption key is persisted first. System Settings `time_zone` is `America/Jamaica`, and
    `AI Settings.call_hold_recovery_enabled` is set to 1.
  - API keys are issued with `generate_keys` for the receptionist user, the trusted runtime user,
    Administrator, the inbox person and the staff principal. The job inserts two test-only users, never
    in seed files, Preview or Demo:
    - `lane.inbox@example.test`, holding only the role `AI Test Inbox` (the simulated inbox, BL-01).
    - `lane.agent@example.test`, a Helpdesk agent: role `Agent`, an active `HD Agent` record, and one
      `HD Team Member` row in the `Front Desk` team. The step fails if the membership is not in place
      after `ai_call_center.ticket_setup.setup`.
  - Each secret is masked with `::add-mask::` before any other use. The keys go to
    `RUNNER_TEMP/acc-lane-creds.json` (chmod 600) with five entries: `receptionist`, `trusted_runtime`,
    `administrator`, `test_inbox` and `staff_agent` (which also carries `user`).
  - Call-action key: an empty mode-600 file `RUNNER_TEMP/acc-lane-call-action.key` is created and set as
    site config `ai_call_center_call_action_key_file`. The lane test writes a key into it at run time. The
    worker's reader refuses a file with any group or other bits, or a key shorter than 32 bytes.
  - Environment handed to the test: `ACC_LANE_FRAPPE_URL` (`http://test_site.localhost:8000`),
    `ACC_LANE_CREDS_FILE`, `ACC_LANE_CALL_ACTION_KEY_FILE` (the path of the key file, read by the staff
    capability step; the flag it depends on is `call_hold_recovery_enabled` above) and
    `ACC_LANE_VERDICT_PATH` (`RUNNER_TEMP/lane-verdict.json`).
- Start: `gunicorn` on the loopback address, port 8000, 2 workers, `frappe.app:application`, run from
  the bench `sites` folder. Its PID is saved to `RUNNER_TEMP/gunicorn.pid`. Its log is in
  `RUNNER_TEMP/gunicorn.log` and is never printed.
- Ready: the step polls `/api/method/ping`. Readiness requires HTTP 200 from both token-bearing pings
  (the receptionist and the trusted runtime) over at most 60 attempts, with two-second sleeps. Administrator
  is not pinged; it is used only for read-back. If gunicorn exits, or the attempts run out, the job fails.
  Curl has no explicit timeout, so 120 seconds is approximate.
- The test run is `uv run --directory agent pytest lane` with `UV_FROZEN=1` and `UV_PYTHON_DOWNLOADS=never`.

## Doctor

Check these in order when the lane is not ready or fails before the test starts.

1. Ping: `/api/method/ping` must return 200 for the receptionist and for the trusted runtime within the
   readiness attempts above. A 401 or 403 points at the keys. A connection error points at gunicorn.
2. Gunicorn: the saved PID must still be alive (the start step uses `kill -0` on the PID in
   `gunicorn.pid`). Read `gunicorn.log` for the startup error, and check it for secrets before you paste
   any part of it anywhere.
3. Port 8000: it must belong to our gunicorn. Compare the process listening on that port with the saved
   PID with the OS tools you have. The repo has no script for this check.
4. Time zone: the AH-04 `seed.time_zone` check reads System Settings as Administrator. It must be
   `America/Jamaica`. The `find.timezone` check repeats it on the slot data.
5. Keys: the credentials file must be mode 600. The AH-04 test refuses any other mode on POSIX. Check only
   that the file exists, that its mode is 600, and that each of the five entries (including `test_inbox`
   and `staff_agent`) has an `api_key` and `api_secret`. Keys are masked in the CI log. Never print them,
   never paste them into an issue.
6. Seed: `seed.contact` must find exactly one contact with the seeded email. Any other count yields
   `seed_missing:contact (N)`. The install seed is what provides it.
7. Staff and call-action key: the handoff test stops with `handoff lane environment: ...` when the staff
   entry is missing or the key-file variable is not set. A write or mode failure on the key file stops it
   with the exception class name only (`handoff lane stopped (...)`).

## Drive

Each group is one or more pytest functions in `agent/lane/`. The scenarios use the real HTTP transport to
the site. Their "still fake" notes are what the lane does not prove.

### 1. AH-04 spa booking (`test_ah04_lane.py`)

`test_ah04_lane_books_over_the_real_frappe_site`. The only test that writes `lane-verdict.json`.
It builds the real `FrappeClient` objects (`httpx2`, `trust_env` off) and runs the booking in order:

1. `runtime.start()`.
2. Caller turn with the seeded email. `verify_customer` starts the challenge. Administrator and the
   receptionist are refused by `verification.list_test_messages`. The inbox person reads the code of this
   call's challenge, the lane types it, and the trusted runtime must enter `verified`. The code is never
   written to the verdict or the output.
3. `find_slots` for `sunrise-sound-bath`, two calendar days ahead in `America/Jamaica` (a weekend moves to
   Monday). The date is picked when the test starts.
4. `propose_booking` (action `book`) for the first slot must be `committed`.
5. The harness approves the pending confirmation directly.
6. `book` for that slot must be `committed`. The first `booking.book` response is dropped once by
   `FaultOnceTransport`, so the retry must resend the same `Idempotency-Key`.
7. The call ends. The end is replayed with the same key and body (no second comment), and a `log_call`
   after the start is refused as `policy_refused`.
8. Read-back as Administrator: appointment, operation, event length, AI Session, TP and CRM Call Log.
9. A second, fresh call checks the ticket path: an end with an unknown ticket is refused, then the same
   key without the ticket commits.

Still fake: the model (`FakeLLM` supplies the tool calls), the confirmation (approved by the harness, no
browser UI), and the inbox (the simulated BL-01 inbox on the disposable site, not a mail system). No room
and no audio are used. Meaning of each check: `features/spa-booking.md`. Required ids: `REQUIRED_CHECKS`.

### 2. Staff handoff (`test_handoff_lane.py`)

`test_handoff_lane_ask_live_claim_complete_over_the_real_frappe_site`. The receptionist asks for a person
(`tools.escalate`, warm transfer). The staff principal then makes its own API calls: `join_view`, a grant
that must be refused with 409 before the escalation is live, and the worker's real `frappe.call_live_set`
handler activates it. After that the staff member joins, the trusted runtime validates and completes the
handoff, and the HD Ticket reads `transferred`. The lane then writes a random key into
`ACC_LANE_CALL_ACTION_KEY_FILE`, asks the site for a `hold` capability, and checks that the worker's
verifier accepts it once and refuses the second use. Last, the real clear runs, and a late live-on with a
new key is answered `escalation_closed`.

Still fake: no audio and no room (the room name is made up, in the `acc-call-<ulid>` form). The worker's
effect handlers are real, but the supervisor is a stub that reports the metadata as written and is never
ended. The staff user is the lane's own test agent, and its calls are plain API calls, not Desk clicks.
This test does not write the verdict file. Its failure line names the failed ids (`REQUIRED_CHECKS`).

### 3. Recovery after an escalation (`test_s14c_unanswered_lane.py`)

Two tests on the same site:

- `test_recovery_after_an_unanswered_escalation_over_the_real_frappe_site`: a live escalation, and a staff
  grant taken before the recovery. The test closes admissions (its stand-in for the T31 step), then the
  worker's real `frappe.reset_after_recovery` and `frappe.mark_unanswered` run. The grant must stop working,
  the callback is saved as `requested` with one open ToDo, and a replayed reset adds no second ToDo.
- `test_recovery_after_a_staff_left_reset_over_the_real_frappe_site`: a reset with reason `staff_left`
  clears the pending status. A new grant gets 404 `not_found`, no new AI Handoff Grant row is written,
  and the HD Ticket status is empty.

Still fake: the admission close is the test's, not the supervisor's. The supervisor is a stub, and there is
no room or audio. Required ids: `REQUIRED_CHECKS` and `CLEARED_CHECKS` in the same file.

### 4. Guard stop with a pending escalation (`test_s14c_f1_stop_lane.py`)

`test_a_guard_stop_with_a_pending_escalation_ends_in_row_order`. The real `CallSupervisor` drives the state
machine: the call connects, asks for a person (live, two recipients), and then a spend-guard stop event is
submitted by the test. The supervisor's own finalization runs the end writes. The lane records the order
they ran in (names only, consecutive repeats counted once) and compares it with `STOP_ORDER`. It then checks
that the escalation is marked and cleared, the call log ends, the transcript is stored, and the session ends.

Still fake: the supervisor's non-database ports are stubs (no room, no participant removal, no LiveKit, no
audio; the floor and lifecycle are no-ops). The `frappe.*` effects are not stubs: they go to the worker's
real handlers and to the real site. The stop is injected by the test, not a real spend.
The clock and the sleeps are real, and the scenario has a 60-second window (`STOP_WINDOW_S`). The normal
suite runs the same scenario against a contract fake (`agent/tests/test_s14c_f1_stop_lane_fake.py`), so the
order check runs there too. Required ids: `STOP_CHECKS`.

## Verdict and evidence

- Only the AH-04 test writes `lane-verdict.json`: schema `acc-lane-verdict/1`, scenario `AH-04-lane`,
  `verdict` (PASS or FAIL), `first_failure`, `checks` (sorted by `id`, each with `ok`, `expected` and
  `observed`) and the reserved `exit_map` (0 PASS; 1, 4, 5, 6 FAIL). It has no timestamps and no record
  names, and is written with sorted keys. The test writes it from a `finally` block, and only when
  `ACC_LANE_VERDICT_PATH` is set.
- PASS needs every id in AH-04 `REQUIRED_CHECKS` present and ok, and no failed check. Missing checks with no
  recorded failure give `first_failure: incomplete`. `LaneEnvError` becomes the check `env`. Any other
  exception becomes `scenario` with the exception class name as `observed`.
- The other three groups do not write the verdict. A failing one fails the pytest run, so the
  `Run the AH-04 lane` step (the name is historical; it runs all of `pytest lane`) fails and the job fails,
  even when the AH-04 verdict says PASS. Read the pytest output for them: it names the failed ids only.
- The workflow writes the verdict to the step summary with `if: always()`: a table of check id and ok, and
  a failure unless the verdict is PASS. A missing file is a FAIL. On a docs-only no-op the workflow writes
  the fixed verdict `noop: docs-only` with no checks instead.
- For same-repository PRs, `lane-evidence` posts the advisory commit status `acc-lane/evidence` on the head
  SHA (`ERROR` when the lane is cancelled or skipped) and updates one comment with verdict, digest, checks
  and the latest 50 history rows. No artifact is uploaded.
- An evidence PASS needs the whole acc-lane job to succeed, not only the AH-04 verdict. The comment and the
  summary list only the AH-04 checks. A failure in another group therefore shows as FAIL with
  `First failure: none`: read the pytest output of the `Run the AH-04 lane` step to find it.
- To debug a failure, read the failed check in the verdict and the step summary table first, then the test
  code for that step. Use the local tests under `agent/tests/` only as a reference for the scripted calls.

## Cleanup

- The last step (not run on a docs-only no-op) stops gunicorn by the PID saved in
  `RUNNER_TEMP/gunicorn.pid` and removes `RUNNER_TEMP/acc-lane-creds.json` and
  `RUNNER_TEMP/acc-lane-call-action.key`. Do the same by hand: `kill` the saved PID only, then delete the two
  files.
- Never stop gunicorn by process name, and never kill every process on port 8000.

## Rules

- The lane fails, it never skips. A missing variable, an unreadable credentials file or a failed check is a
  FAIL. A docs-only change records a no-op PASS (`noop: docs-only`) and runs no scenario; that is a
  recorded PASS, not a skip.
- It is not a required check. Wiring it into `ci` or the rulesets is a separate owner decision. Do not
  change `ci.yml`, `REQUIRED_JOB_COUNT` or the rulesets as part of a lane fix.
- A PR that changes `.github/workflows/acc-lane.yml` or `agent/lane/` updates this skill in the same PR
  (AGENTS.md).
- Do not weaken the network guard in `agent/tests/conftest.py`. The lane sits outside `tests/` on purpose.
- Never print, echo or commit an API key, secret or credentials file. Report a key problem by its check id
  or exception class only.
- The lane itself must run on the CI job or on a Linux host that has the bench, not on a laptop. Use the
  local tests under `agent/tests/` only as a reference for the scripted calls.
