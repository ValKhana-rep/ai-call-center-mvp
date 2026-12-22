---
name: verify-acc
description: Run or debug the ACC verification lane (AH-04 spa booking on a fresh Frappe site); use when a lane run fails or to reproduce it
---

# verify-acc

The ACC verification lane runs the AH-04 spa booking against a real Frappe site that the CI job builds
and serves. It lives in `.github/workflows/acc-lane.yml` (job `acc-lane`) and `agent/lane/`.

Scope today (lane PR 2): lane-owned checks only. The full `ah-check` (`scripts/acceptance/`) is not
wired in yet, and the dining request ticket is not driven. A docs-only change gets a recorded no-op
PASS (see Launch). See `features/README.md`.

## Launch

- Triggers: `pull_request` to `main`, `merge_group` (`checks_requested`), and `workflow_dispatch`.
- Reproduce on a branch without a PR: `gh workflow run acc-lane.yml --ref <branch>`. Dispatch runs use
  the head commit of that ref and are never cancelled by a newer run.
- The job is not in the `ci` gate. `ci.yml`, `REQUIRED_JOB_COUNT` and the rulesets do not list it.
- Service containers (MariaDB, Redis) precede the job steps. After checkout, the job classifies scope.
  Eligible PR and merge-group diffs containing only regular Markdown or `.claude/skills/` files record a
  docs-only PASS with empty checks and bypass setup, pytest and cleanup. Dispatch, empty diffs,
  special-file changes and classification errors take the full path. All 15 checks apply to the full
  scenario.
- Setup steps, in workflow order:
  1. Hosted-runner tripwire (must stay first), checkout with `persist-credentials: false`, then the scope
     classification. Free disk and the steps below run only on the full path.
  2. Python 3.14.10 and Node 24.22.3, then Yarn and hash-locked `frappe-bench`
     (`deploy/lib/pins.py validate`, `get`, then the Yarn checksum check).
  3. MariaDB and Redis service containers (digest-pinned), plus `character_set_server` utf8mb4.
  4. `pins fetch` of Frappe and every app by commit SHA, `bench init`, `bench get-app` for each,
     `pins verify-apps`, then a copy of `apps/ai_call_center` into the bench.
  5. Hash-locked Flow packages from `deploy/requirements-flow.txt`.
  6. `bench new-site`, `install-app erpnext crm telephony helpdesk ai_call_center`, `migrate`.
     The job fails if Frappe logs a skipped fixture. Then `scripts/ci_frappe_site_checks.py seed`,
     and `allow_tests` set to true.
  7. Lane configuration (below), then gunicorn, then `uv` 0.13.10 and the lane run.
- Lane configuration: the encryption key is persisted first. System Settings `time_zone` is set to
  `America/Jamaica`. API keys are issued with `generate_keys` for the receptionist user, the trusted
  runtime user and Administrator. Each secret is masked with `::add-mask::` before any other use.
  The keys go to `RUNNER_TEMP/acc-lane-creds.json` (chmod 600).
- Environment handed to the test: `ACC_LANE_FRAPPE_URL` (the test site on port 8000),
  `ACC_LANE_CREDS_FILE` and `ACC_LANE_VERDICT_PATH` (`RUNNER_TEMP/lane-verdict.json`).
- Start: `gunicorn -b` on the loopback address, port 8000, 2 workers, `frappe.app:application`, run
  from the bench `sites` folder. Its PID is saved to `RUNNER_TEMP/gunicorn.pid`. Its log is in
  `RUNNER_TEMP/gunicorn.log` and is never printed.
- Ready: the step polls `/api/method/ping`. Readiness requires HTTP 200 from both token-bearing pings
  over at most 60 attempts, with two-second sleeps. Ready means both the receptionist and the trusted
  runtime return HTTP 200 with their own token. Administrator is not pinged; it is used only for
  read-back. If gunicorn exits, or the attempts run out, the job fails. Curl has no explicit timeout,
  so 120 seconds is approximate.
- The test run is `uv run --directory agent pytest lane` with `UV_FROZEN=1`.

## Doctor

Check these in order when the lane is not ready or fails before the test starts.

1. Ping: `/api/method/ping` must return 200 for the receptionist and for the trusted runtime within the
   readiness attempts above. A 401 or
   403 points at the keys. A connection error points at gunicorn.
2. Gunicorn: the saved PID must still be alive (the start step uses `kill -0` on the PID in
   `gunicorn.pid`). Read `gunicorn.log` for the startup error, and check it for secrets before you
   paste any part of it anywhere.
3. Port 8000: it must belong to our gunicorn. Compare the process listening on that port with the
   saved PID with the OS tools you have. The repo has no script for this check.
4. Time zone: the lane's `seed.time_zone` check reads System Settings as Administrator. It must be
   `America/Jamaica`. The `find.timezone` check repeats it on the slot data.
5. Keys: the credentials file must be mode 600. The test refuses any other mode on POSIX. Keys are
   masked in the CI log. Never print them, never paste them into an issue. Check only that the file
   exists and its mode is 600, and that each of the three roles has an `api_key` and `api_secret`.
6. Seed: `seed.contact` must find exactly one contact with the seeded email. Any contact count other than
   one yields `seed_missing:contact (N)`. The install seed is what provides it.

## Drive

What `agent/lane/test_ah04_lane.py` does, in order:

- It builds the real `FrappeClient` objects over the real HTTP transport (`httpx2`, `trust_env` off).
  Only the model is fake: `FakeLLM` supplies the tool calls for each caller turn.
- `FaultOnceTransport` wraps the real transport. It forwards the first `booking.book` request, drops
  the response, and raises a read timeout. `FrappeClient`'s one retry must resend the same
  `Idempotency-Key`. Every send is recorded as (path, key).
- Scenario steps:
  1. `runtime.start()`.
  2. Caller turn: the verification request with the seeded email. `verify_customer` runs and starts the
     challenge. The code is not entered (BL-01): see "Not run" below.
  3. `find_slots` for the service `sunrise-sound-bath` on a weekday two calendar days ahead in the
     business time zone (`America/Jamaica`). A weekend date moves to Monday.
  4. Only with a verified caller (currently not run): `propose_booking` with action `book` for the first
     slot. It must return `committed`.
  5. The harness directly approves the pending confirmation. Browser UI is outside this check.
  6. `book` for that slot. It must return `committed`.
  7. The call is closed. Read-back then runs as Administrator. `session.count` and `call_log.count` run
     whether or not the call booked.
- Not run: `verify.entered`, `propose.committed`, `booking.committed`, `book.retry_same_key`,
  `appointment.count`, `appointment.status`, `appointment.operation` and `event.duration` need a verified
  caller. The code is only in the simulated test inbox, which serves a person holding `AI Test Inbox` and
  refuses Administrator and the AI principals, so no identity the lane holds can read it. Reason recorded:
  `verification code read needs a test-inbox identity, parked by the owner`. Do not add a role,
  credential or other read path to make them run.
- Checks (the verdict's `id` values): `seed.contact`, `seed.time_zone`, `session.started`,
  `verify.entered`, `find.slot_found`, `find.timezone`, `propose.committed`, `booking.committed`,
  `book.retry_same_key`, `appointment.count`, `appointment.status`, `appointment.operation`,
  `event.duration`, `session.count`, `call_log.count`. All 15 must be present, each ok or `not_run`, for
  PASS on the full scenario. A PASS does not cover the `not_run` checks. A docs-only no-op records no checks.
  The meaning of each is in `features/spa-booking.md`.
- The first failed check ID is kept as `first_failure`. Use `incomplete` only when checks are missing
  and no failure was recorded. `LaneEnvError` (for example a missing environment variable, or a
  credentials file not in mode 600) becomes the check `env`. Other exceptions, including an unreadable
  or malformed credentials file, become `scenario` with the exception class name as `observed`. The
  verdict file is written only when its path is set.

To debug a failure, read the failed check in the verdict and the step summary table first, then the
test code for that step. Use the local tests under `agent/tests/` only as a reference for the scripted
calls. The lane itself must run on the CI job or on a Linux host that has the bench, not on a laptop.

## Evidence

- `lane-verdict.json` has schema `acc-lane-verdict/1` and scenario `AH-04-lane`. It holds `verdict`
  (PASS or FAIL), `first_failure`, `checks` (sorted by `id`, each with `ok`, `expected`, `observed`;
  `ok` is true, false or `"not_run"`, with the reason in `observed`)
  and the reserved `exit_map` (0 PASS; 1, 4, 5, 6 FAIL). It has no timestamps and no record names,
  and is written with sorted keys, so the same outcome gives the same bytes.
- The scenario writes it from a `finally` block. On a docs-only no-op, the workflow writes the fixed
  no-op verdict instead (`noop: docs-only`, no checks). The summary step runs `if: always()`, writes a table
  (check id and ok) to `GITHUB_STEP_SUMMARY`, and fails the job unless the verdict is PASS. A missing
  file is a FAIL.
- For same-repository PRs, `lane-evidence` posts advisory `acc-lane/evidence` on the PR head SHA and
  updates one comment with verdict, digest, checks and the latest 50 history rows. No artifact is
  uploaded.

## Cleanup

- The last step (not run on a docs-only no-op) stops gunicorn by the PID saved in `RUNNER_TEMP/gunicorn.pid` and removes the
  credentials file. Do the same by hand: `kill` the saved PID only, then delete the credentials file.
- Never stop gunicorn by process name, and never kill every process on port 8000.

## Rules

- The lane fails, it never skips. A missing variable, an unreadable credentials file or a failed check
  is a FAIL. A docs-only change records a no-op PASS (`noop: docs-only`) and runs no scenario; that is
  a recorded PASS, not a skip.
- It is not a required check. Wiring it into `ci` or the rulesets is a separate owner decision. Do not
  change `ci.yml`, `REQUIRED_JOB_COUNT` or the rulesets as part of a lane fix.
- Do not weaken the network guard in `agent/tests/conftest.py`. The lane sits outside `tests/` on
  purpose.
- Never print, echo or commit an API key, secret or credentials file. Report a key problem by its
  check id only.
