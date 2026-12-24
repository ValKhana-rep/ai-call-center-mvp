# Autonomous voice harness (Phase 1 prep)

**S2-10 / S2-10b: the legacy caller page and its scenarios are retired.** `agent/demo/caller.html` no longer exists.
The harness accepts only `ui: wren` scenarios (AH-01..AH-08). The SAPI WAV set, `wavs/gen_wavs.ps1`,
`wavs/run-params-call2.json`, `SCENARIOS-4-8.md` and `scenarios/call1.yaml`-`call8.yaml` (including `call7b`) are
deleted. `../wavs/gen_wavs.mjs` stays: it renders the AH clips into an evidence folder outside the repository.

The description below is the legacy page's, kept for history. It used to drive the page in Chromium with fixed WAV utterances, so the real
receptionist can be exercised without a person speaking. Synthetic data only. Prep only in this
change: no live call has been made with it.

No workstation path is built into any script. Every live input is explicit (flag or environment
variable), and offline output goes to `out-offline/` inside this folder (git-ignored).

**Where a live call runs.** The worker host is the Hub (Linux, user `t3code`). The Python voice worker,
the `lk` CLI and `run-call.mjs` all run there. Laptop: browser participant only (joins the call in a browser);
it runs no worker, tests or builds.

## Pre-call checklist (read first; operator)

1. **The worker log is APPEND-ONLY for the whole run.** Never rewrite, rotate, truncate or replace it
   while a call is running, and use a new file for every run. The stop watcher proves coverage only
   while the log stays the same file it started tailing (see "Worker log coverage" below). A rewrite
   that reproduces bytes already read cannot be told apart from an append, so this rule is the control.
   The same rule applies to any file the operator writes during a run.
2. `ACC_VOICE_CALL_COUNTER` points at the one existing ledger. No `.lock`, no `.halt` marker.
3. `ACC_VOICE_PRERUN_SNAPSHOT` is the Hub's pre-run `hub-snapshot`, taken within 30 minutes of the call.
4. `ACC_SITE_CLOCK_URL` is the site (for the clock offset). The run refuses without it, before any call is reserved.
5. `ACC_WORKER_LOG` is a new, empty, readable file, created before the harness starts.
6. `npm test` and `node ordering-dry-run.mjs test\fixtures\ah-quiet.yaml` pass on the pinned harness commit.

## What it does (and what it does not)

| Piece | Where | Notes |
|---|---|---|
| Pages | `run-call.mjs`, `lib/ah-steps.mjs` | The Wren page (and the Desk page for staff steps) only. No static server: the legacy caller page and `lib/server.mjs` were removed in S2-10b. |
| Microphone | `lib/inject.mjs` (`micShim`) | One WAV per step. Chromium's `--use-file-for-fake-audio-capture` takes one file per launch and loops it, so a per-step WAV needs this Web Audio shim. Fake-media flags still supply the permission and device layer. |
| Remote audio | `lib/inject.mjs` (`remoteRecorder`) | One MediaRecorder per `<audio>` in `#audio-sink`, started on `playing` (Phase 0 found capture before playback returns no tracks). |
| Turn-taking | `lib/ah-steps.mjs`, `lib/panels.mjs` | Before each utterance, waits until the agent state reads `listening` for 800 ms (`agentStateOf`, read through the panel monitor). The page's own code is not changed. |
| Baseline | `run-call.mjs` + `lib/gate.mjs` + `lib/baseline.mjs` | Live mode resolves `ACC_VOICE_BASELINE` (the Q14 baseline snapshot) before anything else, then reads the pre-run record snapshot that the Hub wrote (`ACC_VOICE_PRERUN_SNAPSHOT`; the harness runs no snapshot program). The snapshot is accepted only if the file is complete and fresh (`taken_at` strictly less than 30 minutes old; a stamp up to 60 s ahead of this clock is allowed for skew, more is refused): every required count is a non-negative integer, each name list has exactly `count` entries, and the counts equal the baseline. Anything else aborts before any reservation or token. |
| Call cap | `lib/campaigns.mjs` (`AH_CAMPAIGN`, `AH_SPEND`) + `lib/counter.mjs` (`reserveAhCall`, `finalizeAhReservation`, `settleAhRun`) | **One ledger** for the acc-ah-protocol campaign: `ACC_VOICE_CALL_COUNTER`, an absolute path to an **existing** JSON file with `campaign: "acc-ah-protocol"` and `cap: 34`. The harness reads it and never creates it. A missing file, another campaign, another cap, or a `calls` count that differs from `history.length` is refused. Budget: 32 protocol calls (AH-01 canary included) plus 2 re-runs, 34 dispatches in total with failed stops counted; rounds 1 to 4 take at most 8 calls each. A reservation is written under the ledger lock (`.lock`, removed in `finally`) with a unique `reservation_id` and status `IN_PROGRESS`, before any token is minted, and is costed at its worst case (see "acc-ah-protocol ledger" below). An `IN_PROGRESS` entry blocks every other reservation until `finalizeAhReservation` or `settleAhRun` names that id and sets its status. A finalize that cannot be written leaves the entry `IN_PROGRESS` and writes `<ledger>.halt`, which refuses reservations until the owner removes it. A reservation beyond the budget is refused. The evidence records only `counter_ledger_used: true|false`; the ledger path is never written into the bundle. The legacy `reserveCall` (campaign `acc-voice-phase1`, cap 8, call 1 recorded first) serves the archived ledger only; no AH run uses it. |
| Token | `lib/mint.mjs`, `lib/call-token-route.mjs` | `lib/mint.mjs` holds the `lk token create --join --room --identity --valid-for 15m --token-only` helper. For `ui: wren` the browser POST to the site call-token route is intercepted and the harness adds its admission. The token is never printed or written. |
| Network | `run-call.mjs` | Only the Wren and Desk origins, the LiveKit host in live mode, and `ACC_ALLOWED_ORIGINS`. Everything else is aborted and counted by host. |
| Deadline | `run-call.mjs` | Hard limit per call: the scenario's `max_seconds` (360, 480 or 540 s for AH scenarios); the close starts at the limit (graceful close up to 10 s, then a forced termination). |
| Evidence | `run-call.mjs` | `transcript.txt`, `events.jsonl`, `verdict.json`, `audio/remote-track-N.webm`, masked `shots/*.png`, `wavs` hashes, `redaction.json`, `SHA256SUMS.txt`. The folder ACL is set to the current user. |
| Leak guard | `run-call.mjs` + `lib/leaks.mjs` | Every text artifact is scanned for each secret value and token-shaped string before sealing. A leaking file is **deleted**. On a refusal the verdict is replaced by a fresh minimal report (`status: REFUSED_LEAK`, scenario, mode, and each file name with its rule); that report is scanned too, and the in-memory verdict is never written on this path. The run exits 3. |
| Record snapshots (HUB) | `scripts/acceptance/acc_voice_records.py` on the Hub | Taken ON THE HUB by `hub-snapshot`, a read-only database read; the harness holds no record credential and runs no record program. The harness only checks the finished pre-run file named by `ACC_VOICE_PRERUN_SNAPSHOT` (complete, matches baseline, `taken_at` within 30 min). Post-hangup snapshot and record checks are Hub steps (RECORD-CHECKS-AND-CLEANUP.md). |
| Stop rule | `lib/stoprules.mjs` + `lib/counter.mjs` | One rule registry (`STOP_RULE_NAMES`); the ledger's markable set is derived from it, so a rule the matcher can emit is always markable. The worker's redacted record carries `stop_reason=quota`, `rate_limit`, `permission`, `model_access` or `auth_invalid`, and that field is the primary signal. Text patterns cover the harness's own errors and SDK wordings only; local lines (`Errno`, a local model, the VAD, `process exited with code`) and benign ` - INFO receptionist.usage - call usage:` telemetry (`errors=none`, or `key=unavailable` fields in `model_access`) never match them (if `receptionist.usage` reports non-`none` `errors=`, worker `classify_error` labels `rate_limit`, `auth`, and `model_rejected`—with or without `(fatal)`—map to `rate_limit`, `auth_invalid`, and `model_access`, while `timeout`, `connection`, and `other` do not stop; text patterns also check non-excluded lines). A WebSocket 1008, `API key not valid` or `reported as leaked` is `auth_invalid`. When a stop rule fires (during the call or during the post-hangup call-log wait), `run-call.mjs` persists recorded remote audio (`audio/remote-track-N.webm`, with an 8 s collect timeout) before closing the browser. The worker log is tailed from its END when the harness starts, so earlier lines never count. The tail tracks the file's identity (device, inode, birth time): a replaced file is read again from its first byte, a truncated one likewise, and the log is drained to EOF after browser teardown. If the log cannot be read to its end (for example it was removed), log coverage is not established: the reservation is held `IN_PROGRESS` behind a halt marker and is never finalized as `DONE`. The HTTP status patterns (`http_403`, `http_429`) apply only to a line that names a Google / Gemini host or names no host; a backend (ACC/Frappe) 403 or 429 line is never a provider stop. A worker record for a rejected WebSocket handshake carries its HTTP status (403 permission, 404 model access, 429 rate limit). A stop rule marks the reservation `FAILED-STOP` by its reservation id; the call stays counted and the ledger refuses further reservations. Only the rule id is written to the transcript, events and verdict. The process exits `2` on `FAILED-STOP`, `4` when the ledger could not be finalized (the console prints `LEDGER NOT FINALIZED – operator action required`; this takes precedence over the leak refusal, which is still reported), `3` for the leak refusal alone, and `1` for `FAIL`. |
| Session lookup | `scripts/acceptance/acc_voice_records.py resolve-session` | Reads the post-hangup `hub-snapshot` file. Maps the room name in `events.jsonl` (`token_claims.room`) to its `AI Session` (`external_session_ref`) and that session's `AI Operation` rows (`session_id`, with target doctype and name). Exactly one session must match. Not run by the harness; see the runbook, section 2.1. |

Not done, on purpose:

- **No video recording.** Playwright video cannot mask the verification-code field, and the
  design requires masked recordings. Screenshots are masked instead (owner-approved no-video
  fallback, 2026-12-08).
- **No agent transcript.** The worker keeps none (`record` policy in `agent/README.md`). The
  harness records what it played and the agent's state. Speech content is judged from the audio.
- **No LiveKit or Gemini call from the offline run.** `--offline` never mints, connects or reserves a call.

## Scenarios and WAV folder (AH protocol contract)

The only scenarios are `scenarios/ah01.yaml` … `ah08.yaml` (`ui: wren`, campaign `acc-ah-protocol`). Every `speak`
and `speak_over` clip must be listed in the `manifest.json` of the WAV folder in use and be present in that folder.
The committed `../wavs/manifest.json` has no entries and the repository ships no WAV. The AH clips are rendered by
`../wavs/gen_wavs.mjs --render --out-dir <absolute evidence folder>`, which writes its own `manifest.json` there.

- **Offline checks** name that folder explicitly: `node run-call.mjs --check-only --scenario scenarios/ah01.yaml --wav-dir <abs folder>`
  and `node run-call.mjs --fake-room --scenario scenarios/ah01.yaml --wav-dir <abs folder> --run-root <abs>`.
- **Without `--wav-dir`** the committed folder `agent/tests/voice/wavs` is used.
- **Live runs** read clips from that committed folder only: `modeRefusal` (`lib/ah-guards.mjs`) refuses `--wav-dir`
  outside `--fake-room` and `--check-only`. The AH clips and their manifest entries are never committed, so they must
  be present in that folder of the run checkout; otherwise the run is refused before any reservation.
- Live clips are checked against the manifest sha256 (`assertLiveWavs`).

## Live inputs (all required; none has a default)

| Input | Form | Meaning |
|---|---|---|
| `ACC_VOICE_CALL_COUNTER` | environment variable | Absolute path to the **existing** acc-ah-protocol ledger (`campaign: "acc-ah-protocol"`, `cap: 34`). The only ledger an AH run reads or writes. |
| `ACC_VOICE_BASELINE` | environment variable | Absolute path to the Q14 baseline: a snapshot JSON (`counts` and `names`, as `acc_voice_records.py hub-snapshot` writes) recorded for this run. The pre-run counts must equal its counts. |
| `--run-root` or `ACC_VOICE_RUN_ROOT` | flag or variable | Absolute folder for evidence bundles. |
| `--keys-file` or `ACC_VOICE_ENV_FILE` | flag or variable | Absolute path to the agent env file holding the LiveKit names. |
| `ACC_VOICE_PRERUN_SNAPSHOT` | environment variable | Absolute path to the pre-run record snapshot JSON written ON THE HUB just before the call (read by the harness on the Hub; it holds counts and names, no key). Must match the baseline and carry `taken_at` within 30 minutes. |
| `ACC_WORKER_LOG` | environment variable | Absolute path to the worker log the stop rule watches. It must be an existing, readable regular file; the harness refuses otherwise before the keys load and before any reservation. Use a fresh file for each run (see Worker log on the Hub). |
| `ACC_VOICE_RUN_ID` | environment variable | One run name (1-140 characters: letters, digits, dot, underscore, hyphen), required in live mode. Both Hub snapshots take the same value as `--run-id`; a snapshot or capture bound to another run is refused. |
| `ACC_SITE_CLOCK_URL` | environment variable | Absolute http or https URL of the site, used only for the clock offset: one HEAD request before the reservation (start sample) and one after hangup (end sample). Only the `Date` header is read. Missing or unreachable: the run refuses before any reservation (start) or is marked FAIL (end). The URL is never printed. |
| `ACC_CHROME_PATH` | variable | Optional Chromium path (defaults to the Playwright Chromium build for the Hub user; TODO: confirm the default path on the Hub during Hub setup). |

`--keys-file` is used instead of `--env-file` because Node 24 consumes `--env-file` itself and would
load that file into `process.env`, where the browser would inherit it.

## Preconditions for a live call (none met in prep)

1. Owner confirmations listed in `Phase 1 prep report`, section "Owner confirmations".
2. The AH clip folder (see "Scenarios and WAV folder") is generated and its manifest pinned; the live gate refuses a clip whose hash differs from the manifest.
3. The worker running from the same `agent` SHA as the rest of the run.
4. Free-tier availability and billing settings confirmed (owner).
5. Read-back credentials available to the snapshot program through `request_secret` (not in a file
   kept in the repository), and `ACC_RECEPTIONIST_USER` set to the receptionist's Frappe user.
6. **The acc-ah-protocol ledger exists and is the one in use.** `ACC_VOICE_CALL_COUNTER` names that file (campaign `acc-ah-protocol`, cap 34, no `.halt` marker, no `IN_PROGRESS` entry). A second workstation must point at the same file, never at a copy: two copies can each reserve the same protocol call, and the budget would stop meaning anything. The archived `acc-voice-phase1` ledger is not used by AH runs.
7. `ACC_VOICE_BASELINE` names the Q14 baseline snapshot for this run, and the pre-run snapshot matches it.

## Render the AH clips (evidence folder)

`../wavs/gen_wavs.mjs --render --out-dir <absolute folder outside the repository>` renders the AH anchor clips and
writes their `manifest.json` there. The retired SAPI step-9 regeneration (`gen_wavs.ps1`, `run-params-call2.json`)
is removed; nothing in this folder is regenerated by hand.

## Worker start (Phase 1, not started in prep)

The worker's log file for `ACC_WORKER_LOG` (fresh for each run, on the Hub) is set up as in "Worker log on the Hub" below.


Start the worker on the Hub from the `agent` folder as described in `agent/README.md`. The harness does not start it.

- The worker is dispatched explicitly by name (`ai-receptionist`). The worker's call-token endpoint mints
  the guest token with that dispatch; the harness mints no token (`mint-token.mjs --dry-run` only checks the claims).
- The worker reads `agent/.env.local`. Names needed are in `agent/.env.example`.
- **Fixed handoff port:** `HANDOFF_ENDPOINT_PORT` in `agent/.env.local` (name present; value not
  recorded here).
  `HANDOFF_STAFF_ORIGIN` is checked by `check-origin.mjs` (MATCH against `http://127.0.0.1:5173`).

## Commands

Run from `agent/tests/voice/harness` (repository-relative; substitute your absolute paths):

```bash
npm ci                                                     # pinned playwright-core and yaml only
npm test                                                   # hermetic suite: no browser, network or key
node ordering-dry-run.mjs test/fixtures/ah-quiet.yaml     # synthetic capture, no browser, no network (X-10); the scenario argument is required
node check-origin.mjs <absolute path to env file>          # MATCH / MISMATCH only
node gemini-model-check.mjs <absolute path to env file>    # read-only model list; no generate call
node mint-token.mjs --dry-run --keys-file <absolute path>  # claims only; token discarded
node run-call.mjs --check-only --scenario scenarios/ah01.yaml --wav-dir <abs AH clip folder>
node run-call.mjs --fake-room --scenario scenarios/ah01.yaml --wav-dir <abs AH clip folder> --run-root <abs>   # offline fake room
# LIVE: one call. Every value is an absolute path; none has a default. The Hub writes the pre-run
# snapshot just before the call; ACC_WORKER_LOG is the worker log the stop rule watches.
export ACC_VOICE_CALL_COUNTER="<abs path to the existing campaign ledger>"
export ACC_VOICE_BASELINE="<abs path to the Q14 baseline snapshot>"
export ACC_VOICE_PRERUN_SNAPSHOT="<abs path to the pre-run snapshot written on the Hub>"
export ACC_WORKER_LOG="<abs path to the worker log>"
node run-call.mjs --scenario scenarios/ah01.yaml --keys-file <abs> --run-root <abs>   # live: needs the AH guard environment (see AH protocol); not run in prep
```

## Worker log on the Hub (a fresh file per run)

The worker runs on the Hub (Linux, user `t3code`). The stop rule reads the worker's
log file, so the worker's output must go to a file that is new for each run. Start the worker in its own
terminal session, before the harness (TODO: Hub setup decides the session tool, for example `tmux`):

```bash
export PYTHONUTF8=1                                       # the log is UTF-8, which the harness decodes
LOG="<abs path to the Hub log folder>/worker-acc-ah-protocol-r1-20261222-090000.log"   # a new name for every run; never reuse one
mkdir -p "$(dirname "$LOG")"
touch "$LOG"                                              # the file must exist before the harness starts
cd "<abs path to the agent folder on the Hub>"
export PYTHONPATH=src
uv run python -m receptionist.agent dev >> "$LOG" 2>&1    # keep this session open for the run
```

In the harness shell set `export ACC_WORKER_LOG="$LOG"` (the same file). The harness tails the file from its
current end, so lines written before the run never count. Do not reuse a log from an earlier run.

**Stopping the worker:** the worker starts the TP Call Log (`calls.start_call_log`) at connect and ends it (`calls.end_call_log`, `status: "committed"`) at the true end of the call, before `end_session`. The harness waits for both records of the room: that committed end and the session end (`session.end_session`, `status: "ok"`, unkeyed); a refused or failed session end does not count. After hangup, the harness tails `ACC_WORKER_LOG` for up to 90 s (`CALL_LOG_WAIT_MS`), bounded by the call deadline, waiting for that
committed write and prints `"call log written; safe to stop the worker"`. If the wait times out without both records,
it prints `"call log NOT seen; do not stop the worker yet"` and names the record still missing in brackets
(`missing: calls.end_call_log committed`, `missing: calls.end_call_log committed and session.end_session ok`).
When only the session end is missing, it prints `"session end NOT seen; do not stop the worker yet"` (the call log
end was seen). A wait ended by a stop rule or a log failure names no record. **Stop the worker only after
`"call log written; safe to stop the worker"` is printed.**

## Environment and secrets

- Keys are read from the keys file by name, into a process-local object. They are not placed in
  `process.env`, so Chromium does not inherit them. The LiveKit pair goes only to the `lk` child
  process.
- Leave `DEBUG` and `NODE_DEBUG` unset. The runners refuse to start if either is set: `DEBUG` can
  echo Playwright traffic, and `NODE_DEBUG` is refused for any value (http, net, tls and
  child_process logging can echo credentials or the lk argument list). The mint function refuses
  too, so `run-call.mjs` and `mint-token.mjs` both stop before any token is minted.
- Never add a key to an argument list, a file or a chat message.

## Tests

`npm test` runs every file listed in the `test` script of `package.json`. The list is explicit (no glob).
`test/suite-list.test.mjs` fails when a `test/*.test.mjs` file is missing from the list, so a new test file must be added to the script.

| File | Covers |
|---|---|
| `test/unit.test.mjs` | Harness logic: dotenv and redaction, the legacy call counter (cap 8 and upgrade), snapshot and baseline gates, token claims, stop rules and the stop watcher, the X-10 clock and marker helpers, the booking window (`assertBookingWindow`), and the `run-call.mjs` wiring checks. The live WAV gate is tested in `test/ah.test.mjs` |
| `test/ah.test.mjs` | The `ui: wren` scenario format (AH-01..AH-08, `validateWrenScenario`), the clip table and composed clips, the round manifest, admission and call-token minting, the panel helpers, and the live WAV gate (`assertLiveWavs` in `lib/scenario.mjs`: placeholder, pinned sha256 and manifest refusals) |
| `test/campaign.test.mjs` | The acc-ah-protocol ledger (34 dispatches, US$6.50 / US$7.50, 300 minutes), dispatch gates, the spend reserve and settlement, the archived acc-voice-phase1 ledger, the shutdown and log monitors, redaction, and the usage line |
| `test/portable.test.mjs` | Hub portability: `ACC_CHROME_PATH`, POSIX permission step, `ACC_ALLOWED_ORIGINS`, the file walker, and the container log reader (`docker logs`, read in memory, no file written) |
| `test/gen-wavs.test.mjs` | The AH clip renderer in `../wavs/gen_wavs.mjs` (mocked fetch): the TTS and STT allow-lists, the zero-cost check, the pcm and wav formats, the throttle and bounded retries, and the render-once evidence manifest |
| `test/fake-room.test.mjs` | The offline fake-room run against the fake site |
| `test/journeys.test.mjs` | The web-journey suite (S3-8), with fakes only |
| `test/guest-live-refusal.test.mjs` | The live token guard (`liveTokenRefusal` in `lib/guard.mjs`): refused unless the wren flag is exactly `true`, because the site's call-token endpoint mints the token; the legacy caller page is gone |
| `test/context.test.mjs` | The recovery context check (`lib/context.mjs`) |
| `test/preflight.test.mjs` | The preflight kit: media probe and control, evidence rows, model allow-list |
| `test/suite-list.test.mjs` | The guard that every `test/*.test.mjs` file is listed in the `test` script |

## Ordering proof (council X-10): what exists now

The ordering proof was built for the retired call 2 to 8 scenarios. The AH scenarios (AH-01 to AH-08) use none of
its step ids or gap rule, so the proof is not exercised end to end for AH runs at present; see backlog.

**Harness capture (`lib/timing.mjs`, written by `run-call.mjs` as `ordering-capture.json` in the run folder):**

- Every event carries `epoch_ms` (harness UTC) and `step_id` (the scenario step that wrote it).
- Two clock samples: `start` (before the reservation) and `end` (after hangup). Each is one HEAD request to
  `ACC_SITE_CLOCK_URL`; only the `Date` header is read. The header is whole seconds, so the server time is taken as the
  centre of that second. The sample records the raw header, the round trip (RTT) and the offset. A start sample with no
  Date header, or with an RTT over 1 s, is refused before the reservation.
- **Tolerance T = 3 s** (`TOLERANCE_S`, inside the register's 2–5 s band). It sets the largest allowed start-to-end drift
  and RTT, and the margin inside which a harness-against-server ordering is INCONCLUSIVE.
- `MIN_GAP_MS` is 3 × T = 9 s, the gap between the spoken yes and the confirm click. **It is not enforced by the
  current harness:** `min_gap_from` is read only by `ordering-dry-run.mjs`, and no AH scenario sets it, so
  `run-call.mjs` does not hold a click for the gap in a live run. The dry run does not exercise the 9 s gap at present;
  see backlog.
- The markers are found by step id and event kind: `run_start`, `step9_prompt`, `yes_end`, `confirm_click`,
  `after_step13`, `after_step19`, `after_call4`, `after_call5`, `after_call6`, `after_call7`, `after_call7b`,
  `after_call8`, `hangup`, `run_end`. The yes, step 13, step 19 and `after_call*` markers are keyed to step ids and
  snapshot labels of the retired scenarios (AH snapshots are labelled `after-verify` and `staff-joined`), so they stay
  null for AH runs.
- The clock verdict is `OK`, `MISSING`, `UNRELIABLE` or `DRIFT`. A live run whose clock is not `OK` fails its own verdict.

**Dry run (`ordering-dry-run.mjs <scenario.yaml>`).** Walks the scenario with made-up durations and a made-up site clock
1.2 s ahead, and writes `out-offline/ordering-dry-run/<id>/ordering-capture.json`. It uses no browser, network, token,
ledger or key. It checks the capture shape and the clock verdict only, not the 9 s gap (see above).

**Hub side (`scripts/acceptance/acc_voice_records.py`, read-only).** `check-call` and `ordering` accept `--call` from
call2 to call8 only, so they apply to the retired legacy scenarios and cannot check an AH call. Their rules are in
RECORD-CHECKS-AND-CLEANUP.md section 2.3. The AH protocol's Hub checks are `ah-snapshot` (pre-run before the call,
post-hangup after the finalize window) and `ah-check` (one call against its two snapshots), section 2.5 of the same file.
A live run's `ACC_VOICE_RUN_ID` is checked before any reservation.

**Clock (recomputed by the legacy Hub checker).** It rebuilds each sample's offset and uncertainty from `t_send_ms`,
`t_recv_ms` and `date_header`, and never reads the harness's `offset_ms`. The band for each comparison is
`max(T, worst uncertainty + drift)`, where the uncertainty is 500 ms of Date granularity plus RTT/2. A comparison inside
the band is INCONCLUSIVE, which fails.

**Limits (stated, not hidden):**

- The proof shows the order of server-side writes. It does not show what the agent said or that a button was pressed;
  the audio and screenshots keep those.
- L4: the Hub must confirm that `ACC_SITE_CLOCK_URL`'s Date header reflects the Hub clock, not an edge proxy, before any
  live run.
- Each clock sample carries about half a second of Date uncertainty plus RTT/2, recorded in the sample and inside T.
- The residual for permanent deletes is in RECORD-CHECKS-AND-CLEANUP.md section 2.4.


## Known limits (Phase 1 gaps)

See `Phase 1 prep report`. In short: step 19 has no tool-level trace (the worker keeps none), the
call log is written at worker shutdown (timing depends on the LiveKit room departure timeout), and
egress is limited by Playwright for HTTP and WebSocket only. WebRTC UDP is not covered by the
harness and needs an OS firewall rule on the worker host. A lock left by a crashed run blocks
further calls until the operator confirms the ledger and removes the `.lock` file by hand.

Worker log coverage has its own limits. The stop watcher proves coverage only while the worker log is the same
file it started tailing: the same device, inode and birth time, no truncation, and the bytes it already read (from
4 KiB before the run's start onward) still match. The worker log must not be rotated during a call, and it must not be
truncated during one either. A rotation or truncation cannot be read to its end, so coverage is not established:
the reservation stays IN_PROGRESS behind a halt marker (never DONE). Any rotation holds the campaign. A rewrite that reproduces the already-read bytes exactly cannot be told apart from an append, so the
no-rotation rule is the control for that case. A browser that does not close within 10 seconds also holds the
reservation, because the worker log is drained only after the browser has closed.

## Clearing a halted or stuck campaign (operator)

A crashed run can leave its reservation `IN_PROGRESS`, and a failed finalize writes `<ledger>.halt`; either one refuses every further reservation. Nothing clears them automatically.

1. Do not start another call. Collect the run directory (`verdict.json`, `events.jsonl`) and note the reservation id from the ledger entry.
2. Every reservation counts toward the 34-dispatch cap (`AH_CAMPAIGN.hardCalls`), whatever its outcome. The cap is never reset or lowered.
3. Edit the ledger by hand. Set that entry's `status` to one of the two statuses the harness writes:
   - `FAILED-STOP`, with `stop_rule` set to the rule the run reported, when a stop rule fired (or when the worker log shows a stop line, if the run could not read the log to its end);
   - `DONE`, when no stop rule fired and the call otherwise ran to its end. Any `FAIL` verdict stays in the run folder's `verdict.json`.
   Keep the entry in the history, and record the reason and your name in its `note`.
4. Delete `<ledger>.halt` only after step 3, and only if the ledger now shows no `IN_PROGRESS` entry.
5. Record the action in the run's evidence folder.

## acc-ah-protocol ledger: stop-and-report and owner resolution (2026-12-18)

- **Stop lines persist.** A reservation whose projected spend reaches US$6.50 (or passes US$7.50), or whose projected Gemini minutes pass 300, is refused, and the ledger gets a `campaign_halt` object (`kind: stop-and-report`, `reason`, `call`, `at`) under the ledger lock. Every later reservation is refused while `campaign_halt` is present.
- **Overruns and unproven shutdowns persist too.** A call whose real elapsed time passes its reservation is recorded `HALTED` with its real minutes charged. A call whose shutdown or log coverage cannot be proven charges the worst case, stays `IN_PROGRESS`, and gets `campaign_halt` (`kind: HALTED`). A pre-work failure without positive log coverage is recorded `FAILED-STOP` with `held_for_review: true` and can never be re-run.
- **Owner resolution.** To resume after a reviewed halt, run `node run-call.mjs --clear-campaign-halt "<note>"` (needs `ACC_VOICE_CALL_COUNTER`; it runs nothing else, charges no call, and refuses while the `<ledger>.halt` marker exists or a reservation is `IN_PROGRESS`). It sets `owner_resolution` to the note (at least 8 characters, for example `"owner reviewed the stop report 2026-12-19; proceed"`). The owner may instead edit the file and set `owner_resolution` by hand. The `campaign_halt` record stays in the file as history. A new halt clears `owner_resolution`, so each halt needs its own resolution.
- **Provider stop before any reservation persists.** A stop observed before the reservation (quota, rate limit, permission, model access, auth) is written as `campaign_halt` (`kind: provider-stop`, `rule`) with no call slot charged. Every later invocation refuses at reservation until the owner clears it with `--clear-campaign-halt`.
- **Spend cap (S2-7 Sol r12).** Every acc-ah-protocol reservation is `R = C + shared` = US$1.56 (`C` = US$1.54 per-call Gemini ceiling; `shared` = the Wren reserve US$0.02 plus TTS US$0). Admission needs `est + R < 6.50` (stop-and-report, persisted as `campaign_halt`) and `est + R + A <= 7.50` (hard cap), where `A` is two worst-case turns at the model's full input window: US$0.835584 at 131,072 tokens. `AH_SPEND.modelContextTokens` is **131072**, cited from the AI Studio gemini-3.8-live page ("Input token limit", read 2026-12-18; re-check the live page before any live call). A null value refuses every reservation. The campaign stops and reports once settled spend reaches about US$4.94.
  - **Enforced twice.** The worker meters each usage event and ends a call at its ceiling, a context breach, the turn or time limit, or a missing usage event (worker `spend.py`, `CALL_*` settings; the Hub needs the redeploy and `CALL_MODEL_CONTEXT_TOKENS`). The harness meters the room-bound `call usage turn` lines, ends the call on the same rules (`endCallSpend`), and requires the worker's matching `call budget` line (`lib/usage.mjs`).
  - **Room binding.** Usage, budget, spend-stop and call-log records count only for the dispatched room; other records are dropped and counted (`foreign_usage_records`).
  - **Settlement.** One locked write charges `max(measured call usage, minutes x US$0.023)` plus the shared reserve, and records the halt and an evidence summary. Missing evidence charges `R`. A measured cost above C halts as `ceiling-breach`.
  - **Canary gate.** Until round-1 `AH-01` passes, only that call (or its authorised infra/harness re-run) reserves. A failed canary with work started halts as `canary-failed`; `--accept-canary "<note>"` is the owner action after Council review.
  - **Halt marker.** A provider stop writes `<ledger>.halt` before any other side effect; reservation re-checks it inside the lock. `--resolve-halt-marker "<note>"` moves it into the ledger. A marker that cannot be written exits 4.
  - **Shared costs.** `--reserve-shared-cost <kind> <maxUsd> [<maxTokens> <ratePerMillionUsd>]` and `--settle-shared-cost <id> <measuredUsd>` (kinds `tts-lines`, `wren-extra`). A reservation needs an enforceable upper bound: `tts-lines` needs an explicit `maxUsd` (the free TTS model costs 0 but is still bounded). For `wren-extra` the bound is `maxTokens x ratePerMillionUsd / 1e6`, the work's real worst case; it is never clamped, and a `maxUsd` below it **refuses** the reservation. The rate is one number for every token, so pass the HIGHER of the model's input and output rates (an output-heavy job priced at the input rate would be under-bounded), and make the work enforce `maxTokens` as input plus output tokens together. (If you need separate input and output limits, add them to the command; today there is one `maxTokens`.) The command prints the bound, and the shared work must be limited to it. **Settling needs a measured value**: `--settle-shared-cost` without `<measuredUsd>` is refused and the reservation stays open; the reserve is never charged in its place. Settling above the reserved bound is a breach: the measured amount is charged, a fresh `shared-overrun` halt is persisted and the halt marker is written. A settlement or finalize that reaches US$6.50 or exceeds US$7.50 always persists a fresh halt (replacing any older, even resolved, halt and deleting its owner resolution), and an excess over US$7.50 also writes the marker.
  - **Halt and resolution binding.** Each halt carries an `id`; `--clear-campaign-halt` binds the owner resolution to that id (`owner_resolution_for`), so an older resolution is never current for a newer halt. `--resolve-halt-marker` does NOT assume the marker is newer than the ledger's halt: an UNRESOLVED current halt stays primary and the marker's halt is queued in `pending_halts` (skipped when the same kind and rule is already current or pending); a resolved or absent halt is replaced by the marker's halt (the prior resolution is deleted). Nothing unresolved is ever dropped.
  - **One clear per halt (`pending_halts`).** `--clear-campaign-halt` resolves the current halt and promotes the next queued one, KEEPING its original `id`; the campaign is released only when the current halt is resolved and nothing is pending. `--accept-canary` promotes the next queued halt the same way.
  - **`--halt-id`.** Pass `--clear-campaign-halt "<note>" --halt-id <id>` to clear only the halt you reviewed; if the current halt has another id the clear is refused. `--show-halts` prints the current halt and every pending halt with id, kind and rule (read-only); `--resolve-halt-marker`, `--clear-campaign-halt` and a provider stop also print the ids they touch, and the ledger summary carries `campaign_halt_brief` and `pending_halt_list`.
  - **Sidecar markers.** A second stop that finds `<ledger>.halt` already present writes `<ledger>.halt.extra-<uuid>` instead of being dropped. A sidecar is a halt gate on its own: with or without the main marker, every reservation, shared-cost reservation, clear, accept-canary and post-reservation gate (`durableHaltReason`) refuses while any exists. `--resolve-halt-marker` folds the marker and every sidecar into the ledger (re-scanning for sidecars written during the run), renames them to `<ledger>.halt.resolved-<stamp>[-extraN]` and runs even when only a sidecar remains. An empty or unparseable marker or sidecar does not block resolution: it becomes a halt of kind `unreadable marker`, its raw bytes kept in `halt_marker_history[].raw`. To clear by hand (README step 4 above), remove the main marker AND every `.halt.extra-*` file.
  - **Unavailable line.** The worker writes `call usage: room=<room> unavailable=1 missing_sessions=<n> model_sessions=<k>` (no measured fields) when a session's usage was missing at settlement. The room field makes it this room's record; `parseCallUsageLine` and `measuredCallUsd` read it as having no measured final, so the settlement charges the reserve, which is the fail-closed result. The parser was run on this line with the room (own record, no measured cost) and without it (counted as foreign).
  - **Unmetered generations.** The worker's final `call usage:` line must carry numeric `unmetered_generations` and `unarmed_usage`. A line without them (a worker image older than the close() accounting) is missing evidence: no measured usage, the call is charged `max(R, partial evidence)` and halts `usage-missing`, so the canary cannot pass. A numeric `unmetered_generations` above 0 halts `usage-missing` too (the worker already charged the full window for those turns) and also fails the canary. A coverage-unproven settlement (`logComplete` false) records the same extra causes as a normal finalize: `ceiling-breach` when the partial evidence is above C, and the 6.50 or 7.50 crossing, listed in the halt's `also`.
  - **Canary evidence.** AH-01 round 1 passes only with positive usage evidence: at least one Gemini generation and one turn event, a measured usage above zero, and the room's budget line, with the measured cost at or below the per-call ceiling C. An all-zero final, zero turn events or a breach never passes (and is not re-runnable); the owner accepts it with `--accept-canary` after review. A ceiling breach writes the halt marker even when another halt is the primary one.
  - **Post-reservation halt check.** Every dispatch gate after the reservation (before the token mint, after it, before the token fill and before Connect) also checks the durable halt state: the `<ledger>.halt` marker file and an unresolved `campaign_halt` in the ledger (`durableHaltReason`). A halt another runner persists after this runner reserved aborts the call before dispatch, and the reservation is finalized as a pre-work failure (no scenario work). Remaining boundary: a stop persisted in the instant between the last gate check and the Connect call cannot be seen; that window is a few milliseconds and the call is then bounded by the worker guard and the reserved ceiling, not by this check.
  - **Premises (owner must know).** P1 Gemini bills what `usageMetadata` reports at the published rates. P2 Gemini enforces the context window and `max_output_tokens` (thinking included). P3 one call at a time. P4 the Wren chat cap holds. If billing differs from the reports, no local code can see it.
  - **Pre-work usage-missing deviation (accepted).** The orchestrator accepted that a pre-work failure with no usage evidence still charges `R` (the reserved worst case) and may be re-run once under the authorised re-run allowance. The entry records `usage_missing: true`.
  - **Wren reserve.** US$0.02 is a default, not a bound, unless the Wren sidecar has a per-request token cap (limitation, POLISH-BACKLOG).
- **Unreconciled entries refuse everything (crash safety).** Every finalize writes `usage_reconciled: false` in the same ledger write that finalizes the entry, and keeps the call's measured usage as `usage_evidence_usd` when the run had it. Reconciliation (or a usage-missing halt) flips the marker. While ANY finalized AH entry is unreconciled, reservation and `--clear-campaign-halt` refuse and name the entry. Legacy entries with no marker count as unreconciled. A crash between settle and reconcile therefore cannot leave the total under-counted.
- **Operator recovery: `node run-call.mjs --reconcile <reservation_id>`.** Runs alone and charges no call. With the saved usage evidence, the entry reconciles exactly as the run would have (the total becomes the larger of its charge and the measured cost). Without evidence, the CONSERVATIVE choice applies: the entry is charged at its reserved worst case, marked `usage_missing`, and the campaign is halted until an owner clear. A reconciled entry is left unchanged (idempotent).
- **Halt marker.** `<ledger>.halt` still refuses reservations until the owner removes it (see above). Owner resolution does not remove it.

## AH protocol (S2-8)

The AH protocol runs AH-01 to AH-08 through the Wren guest page and the Front Desk staff page on the Hub. It is driven by `run-call.mjs` with `ui: wren` scenarios.

- **Offline rehearsal (no site, no network, no paid API).** `node run-call.mjs --fake-room --scenario ah01` (repeat for ah02..ah08) runs against the fake site with Edge (`ACC_CHROME_PATH` set to the local Chromium-based browser). Add `--fake-never-connect` for the never-connect path. Each run must end `FAKE_ROOM_PASS` (or `FAKE_ROOM_NEVER_CONNECTED` with exit 1 for the never-connect path).
- **Live guards.** A live Wren run needs an https Wren origin listed in `ACC_ALLOWED_ORIGINS`, `ACC_AH_RUN` matching the run id, `ACC_AH_ROUND` equal to the round digit, an absolute `ACC_ADMISSION_KEY_FILE`, and `ACC_AH_WREN_CHAT=allow` (owner confirmation Q-E). Staff steps also need the Desk origin in `ACC_DESK_URL` and the staff login in the named environment variables. Values are never printed. A `verify_code` step also needs `ACC_DESK_URL` (missing, not https or not listed in `ACC_ALLOWED_ORIGINS` is refused before the env file is read) and `ACC_TEST_INBOX_USER` / `ACC_TEST_INBOX_PASSWORD` (a dedicated person account with only the `AI Test Inbox` role) in the env file: the harness reads the code from the simulated inbox, never from the caller's page. The harness reads the newest inbox code without checking it belongs to its own call, so only one call may run at a time against a site. The S1-3 token guard (`liveTokenRefusal`) lets a live run through only on this path, where the site asks the worker call-token endpoint and the harness mints no LiveKit token; every other live path is still refused.
- **Round manifest.** `node round-manifest.mjs` writes the eight real call keys of a round into the shared run root.
- **Record checks.** See [RECORD-CHECKS-AND-CLEANUP.md](RECORD-CHECKS-AND-CLEANUP.md) section 2.5 for `acc_voice_records.py ah-snapshot` (before the call and after the finalize window) and `ah-check` (per call). Exit 5 means the session expired before finalization (INCOMPLETE); exit 6 means the call never connected.
- **Tests.** `npm test` runs the unit, portable, AH and fake-room suites. T-A12 needs S2-2 merged.

## Preflight report (S2-9a, S2-9b)

`node preflight-report.mjs --evidence-dir <absolute folder> [--budget <absolute file>]` (or `npm run preflight -- --evidence-dir <folder>`) writes `preflight-report.json` with the rows P-01..P-16, L-27, L-28, B-01..B-06 and the warning W-01, offline, with no network, browser or key value. **Dispatch is allowed only when every blocking row passes** (`dispatch_allowed: true`). Exit 0 means allowed, 1 means the report blocks, and 2 means bad input.

- The ledger is `ACC_VOICE_CALL_COUNTER`, read only. B-06 and P-11 read it and never write it. P-11 refuses a lock file, a halt marker or sidecar, an unresolved `campaign_halt`, an unreconciled entry, any `IN_PROGRESS` entry and any unresolved `FAILED-STOP` entry. A new ledger (calls 0) and a healthy non-new ledger both pass. Its mock reserve and finalize runs on a temporary copy.
- B-06 reads `--budget` (default `<folder>/budget.json`): `{ "models": [ID], "calls": [{ "callId", "round", "worst_case_seconds" }] }`. It blocks unless the next admission is `admit` on the #120 caps (`admitAhProjection` over the ledger's `est_cost_usd` plus open shared costs), the planned minutes are at most 300, the calls number 1 to 32 and every model is on the allow-list. The plan estimate (seconds / 60 x US$0.023 + US$0.02 per call) is reported and never blocks; a note says when it is above the US$6.50 stop line.
- B-05 checks names only: the ui: wren names (`ACC_VOICE_ENV_FILE`, `ACC_OPENROUTER_KEY_FILE`, `ACC_ADMISSION_KEY_FILE`, `ACC_VOICE_CALL_COUNTER`, `ACC_WREN_URL`, `ACC_DESK_URL`, `ACC_SITE_CLOCK_URL`, `ACC_VOICE_RUN_ROOT`, `ACC_VOICE_RUN_ID`, `ACC_AH_RUN`, `ACC_AH_ROUND`, `ACC_VOICE_BASELINE`), exactly one of `ACC_WORKER_LOG` or `ACC_WORKER_CONTAINER`, and `LIVEKIT_URL`, `ACC_D05_USER` and `ACC_D05_PASSWORD` in the env file, read through `loadNamedKeys`. The harness does not require the Google or LiveKit key values.
- L-27 (blocking): the entry holds a saved capture of the live model page (`evidence`), `input_token_limit` and `CALL_MODEL_CONTEXT_TOKENS` (the worker value). Both must be integers equal to `AH_SPEND.modelContextTokens`. A mismatch or a missing value fails.
- L-28 (blocking): the Hub evidence entry holds `refusal_code: "admission_required"` and `GUEST_CAMPAIGN: "acc-ah-protocol"`. Names only.
- W-01 (warning): `stt_provider_live: true` must be recorded for the caller STT model. Otherwise the row WARNs and does not block.

- Live rows read `<folder>/preflight-evidence.json` (or `--evidence <file>`): `{ "P-xx": { "pass": true, "evidence": "<path relative to the folder>" } }`. The file must exist. P-13 also needs `"open_blockers": 0`.
- P-10 writes a beep WAV and a silent control under `<folder>/p10/`, reads both back, and needs reviewer `scores` (`media` and `control` as `{ "correct": n, "total": 5 }`; media 4 or more, control below 2) plus `evidence`. The live recorder check still runs on the Hub.

## Web journeys (S3-8)

The web-journey and staff-day suite (WJ-01..WJ-06) lives in `journeys/`. It drives the Helpdesk portal, the staff Desk and two guest browser contexts on Preview, with native REST only and no paid call. Its default run is an offline plan (`npm run journeys:plan`), which launches no browser. See `journeys/README.md` for the journeys, the environment key names, the guards and the exit codes.
