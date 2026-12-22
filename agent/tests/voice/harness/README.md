# Autonomous voice harness (Phase 1 prep)

**S2-10: the legacy caller page is retired.** `agent/demo/caller.html` no longer exists, and the harness
refuses every run that is not `ui: wren` (offline included, with the retired-page message; live runs keep the
call-token message). Only the `ui: wren` calls started from the call chip run. The legacy `call1`-`call8`
scenarios and the WAV set remain in the repository until the S2-10b cleanup; `--check-only` still works for them.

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
6. `npm test` and `node ordering-dry-run.mjs scenarios\call2.yaml` pass on the pinned harness commit.

## What it does (and what it does not)

| Piece | Where | Notes |
|---|---|---|
| Static server | `lib/server.mjs` | `agent/demo` on `127.0.0.1:5173` only. WAVs under `/__wavs/`. |
| Microphone | `lib/inject.mjs` (`micShim`) | One WAV per step. Chromium's `--use-file-for-fake-audio-capture` takes one file per launch and loops it, so a per-step WAV needs this Web Audio shim. Fake-media flags still supply the permission and device layer. |
| Remote audio | `lib/inject.mjs` (`remoteRecorder`) | One MediaRecorder per `<audio>` in `#audio-sink`, started on `playing` (Phase 0 found capture before playback returns no tracks). |
| Turn-taking | `run-call.mjs` | Before each utterance, waits until `#agent-state` shows `(listening)` for 800 ms. Parses `lk.agent.state` from the page text; the page's own code is not changed. |
| Baseline | `run-call.mjs` + `lib/gate.mjs` + `lib/baseline.mjs` | Live mode resolves `ACC_VOICE_BASELINE` (the Q14 baseline snapshot) before anything else, then reads the pre-run record snapshot that the Hub wrote (`ACC_VOICE_PRERUN_SNAPSHOT`; the harness runs no snapshot program). The snapshot is accepted only if the file is complete and fresh (`taken_at` strictly less than 30 minutes old; a stamp up to 60 s ahead of this clock is allowed for skew, more is refused): every required count is a non-negative integer, each name list has exactly `count` entries, and the counts equal the baseline. Anything else aborts before any reservation or token. |
| Call cap | `lib/counter.mjs` | **One ledger**: `ACC_VOICE_CALL_COUNTER`, an absolute path to an **existing** file. Default cap is **8** (`DEFAULT_CALL_CAP = 8`). The harness never creates it, never derives it from a run folder, and refuses a missing file, a malformed one, or one where `calls` differs from `history.length`. **Campaign binding:** call 1 is already spent, so the first `history` entry must be the recorded `call1` reservation (a zeroed ledger, or one without it, is refused). A `campaign` field is optional on the existing file; when present it must be `acc-voice-phase1`, and any other value is refused. A `.lock` file (created exclusively, removed in `finally`) serialises each reservation; an existing lock is refused. The reservation is written after the baseline and immediately before minting, with a unique `reservation_id` and status `IN_PROGRESS`. An `IN_PROGRESS` entry blocks every other reservation (a second runner included) until `finalizeReservation` names that id and sets `DONE` or `FAILED-STOP`. A finalize that cannot be written leaves the entry `IN_PROGRESS` and writes a halt marker beside the ledger (`<ledger>.halt`); reservation refuses while that marker exists, and only the owner removes it. An existing cap-3 ledger must be explicitly upgraded once with `node upgrade-cap.mjs` (or `upgradeCap(path, 8)`) before calls 2–8 can be reserved; `upgradeCap` only raises the cap, never lowers it or resets `calls`/`history`, and records the upgrade in `cap_history`. The evidence records only `counter_ledger_used: true|false`; the ledger path itself is never written into the bundle (`verdict.json`, `events.jsonl`, `transcript.txt`, `ordering-capture.json`), and every path the harness knows about is hidden there by value. A ninth call is refused. |
| Token | `lib/mint.mjs` | `lk token create --join --room --identity --valid-for 15m --agent ai-receptionist --token-only`. Local JWT signing. The token goes straight into the page field and is never printed or written. |
| Deadline | `run-call.mjs` | Hard limit per call, never above 180 s; the browser is closed 10 s after the limit. |
| Network | `run-call.mjs` | Only `127.0.0.1:5173`, the pinned SDK URL (`livekit-client@2.24.1`, SRI in the legacy `caller.html`, retired in S2-10), and the LiveKit host in live mode. Everything else is aborted and counted by host. |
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
- **No LiveKit or Gemini call in prep.** `--offline` never mints, connects or reserves a call.

## Scenarios (owner plan)

| File | Calls | Steps | Notes |
|---|---|---|---|
| `scenarios/call1.yaml` | 1 | run sheet 1, 2 (E2E-01) | greeting, two utterances, hang up |
| `scenarios/call2.yaml` | 2 | run sheet 3, 5, 9, 10, 13 | adds the step 6 identity line and the page's own code entry, because 9, 10 and 13 need a verified caller. Step 9: spoken yes, no click; then the page's Confirm (step 10). |
| `scenarios/call3.yaml` | 3 | run sheet 19 | new room, new dispatch |
| `scenarios/call4.yaml` … `call8.yaml` | 4–8 (authorized up to 8 total calls; upgrade cap-3 ledger via `upgrade-cap.mjs`) | none (owner extension) | five extra scenarios: KB gaps and ticket consent; verified reschedule; complaint; warm-transfer request (handoff disabled); confused caller. See `SCENARIOS-4-8.md` for the plan, expected records, check rules, and prerequisites. |

Each `speak` step is gated on the agent state and its WAV hash. Live runs refuse a placeholder WAV
(`placeholder: true` in `wavs/manifest.json`) and any WAV whose hash differs from the manifest.
`step09_booking_request.wav` is regenerated for call 2 (Wednesday 9 December 2026, from
`wavs/run-params-call2.json`). Its phase 0 placeholder is in git history only.

## Live inputs (all required; none has a default)

| Input | Form | Meaning |
|---|---|---|
| `ACC_VOICE_CALL_COUNTER` | environment variable | Absolute path to the **existing** campaign ledger (the one that already records call 1). The only ledger. |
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
2. `step09_booking_request.wav` regenerated from the call 2 run params and bound to them (`run_params_sha256` in the manifest). **Not done:** the committed WAV is a placeholder, so the live gate refuses it until it is regenerated (see the next section).
3. The worker running from the same `agent` SHA as the rest of the run.
4. Free-tier availability and billing settings confirmed (owner).
5. Read-back credentials available to the snapshot program through `request_secret` (not in a file
   kept in the repository), and `ACC_RECEPTIONIST_USER` set to the receptionist's Frappe user.
6. **The campaign ledger is carried forward, not recreated.** Call 1 has already run and is recorded in
   the single campaign ledger (`history[0]` is the `call1` reservation). Use that file as
   `ACC_VOICE_CALL_COUNTER`; do not create a zeroed ledger. A second workstation must point at the
   same file, never at a copy: two copies can each reserve call 2, and the cap would stop meaning
   anything. The owner may add `"campaign": "acc-voice-phase1"` to the file; the harness accepts its
   absence while `history[0]` is `call1`, and refuses any other campaign value.
7. `ACC_VOICE_BASELINE` names the Q14 baseline snapshot for this run, and the pre-run snapshot matches it.

## Regenerate the step 9 WAV (from run params)

**Regenerate at run time, for the actual call date (no fixed date is set; calls 2 and 3 run back to back when everything is ready).** The single offline command is step 2 below; it reads `wavs/run-params-call2.json` and needs no network or paid service:

1. Set `"weekday_date"` in `agent/tests/voice/wavs/run-params-call2.json` to the actual call date (Mon-Fri, within 14 days ahead of today).
2. Regenerate step 9 and update its manifest entry (single command). `-UpdateManifest` records `run_params_sha256` (the hash of the run-params file) and clears the placeholder; the live gate refuses the WAV if that file changes afterwards.
3. Check: `npm test` (the step 9 test reads the date from the run params).

**TODO (Hub setup):** step 2 is still the Windows-only PowerShell command below (`gen_wavs.ps1` uses the Windows SAPI voice). No Linux equivalent is set up on the Hub yet. Keep this reference until the Hub has one:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File agent\tests\voice\wavs\gen_wavs.ps1 -RunParams agent\tests\voice\wavs\run-params-call2.json -Names step09_booking_request.wav -UpdateManifest
```


The weekday is chosen on the session day (runbook Q14) and recorded in the run manifest. Write a
run-params file from it, then regenerate, from the repository root:

```text
run-params.json: {"weekday_date": "YYYY-MM-DD"}   (Mon-Fri, within 14 days ahead)
```

The same TODO applies to this regeneration command: until the Hub has a Linux form, run the Windows-only `gen_wavs.ps1` from the reference above with `-RunParams <path to run-params.json>`.

Without `-RunParams` the script refuses to regenerate step 9 (exit 2). The `-UpdateManifest` switch
clears the placeholder flag and records the date source.

PowerShell 5.1 writes the manifest with a UTF-8 BOM and reorders keys, so the call 2 manifest was
edited in place (step 9 entry only). Check `git diff` after any regeneration and keep the diff to
the regenerated entry.

## Worker start (Phase 1, not started in prep)

The worker's log file for `ACC_WORKER_LOG` (fresh for each run, on the Hub) is set up as in "Worker log on the Hub" below.


From the `agent` folder on the Hub (worker host), with the repository venv:

```bash
uv sync --locked
export PYTHONPATH=src
uv run python -m receptionist.agent dev      # registers as agent name ai-receptionist
```

- The worker is dispatched explicitly: every room needs the `--agent ai-receptionist` token
  (the harness mints it that way).
- The worker reads `agent/.env.local`. Names needed are in `agent/.env.example`.
- **Fixed handoff port:** `HANDOFF_ENDPOINT_PORT` in `agent/.env.local` (name present; value not
  recorded here). Calls 1–3 do not use the staff handoff, so the endpoint is not needed for Phase 1.
  `HANDOFF_STAFF_ORIGIN` is checked by `check-origin.mjs` (MATCH against `http://127.0.0.1:5173`).

## Commands

Run from `agent/tests/voice/harness` (repository-relative; substitute your absolute paths):

```bash
npm ci                                                     # pinned playwright-core and yaml only
npm test                                                   # 288 hermetic tests
node ordering-dry-run.mjs scenarios/call2.yaml            # synthetic capture, no browser, no network (X-10)
node check-origin.mjs <absolute path to env file>          # MATCH / MISMATCH only
node gemini-model-check.mjs <absolute path to env file>    # read-only model list; no generate call
node mint-token.mjs --dry-run --keys-file <absolute path>  # claims only; token discarded
node run-call.mjs --check-only --scenario scenarios/call1.yaml
node run-call.mjs --offline --scenario scenarios/call1.yaml   # S2-10: refused (legacy page retired); only ui: wren runs offline
# LIVE: one call. Every value is an absolute path; none has a default. The Hub writes the pre-run
# snapshot just before the call; ACC_WORKER_LOG is the worker log the stop rule watches.
export ACC_VOICE_CALL_COUNTER="<abs path to the existing campaign ledger>"
export ACC_VOICE_BASELINE="<abs path to the Q14 baseline snapshot>"
export ACC_VOICE_PRERUN_SNAPSHOT="<abs path to the pre-run snapshot written on the Hub>"
export ACC_WORKER_LOG="<abs path to the worker log>"
node run-call.mjs --scenario scenarios/call1.yaml --keys-file <abs> --run-root <abs>
```

## Worker log on the Hub (a fresh file per run)

The worker runs on the Hub (Linux, user `t3code`). The stop rule reads the worker's
log file, so the worker's output must go to a file that is new for each run. Start the worker in its own
terminal session, before the harness (TODO: Hub setup decides the session tool, for example `tmux`):

```bash
export PYTHONUTF8=1                                       # the log is UTF-8, which the harness decodes
LOG="<abs path to the Hub log folder>/worker-call2-20261209-090000.log"   # a new name for every run; never reuse one
mkdir -p "$(dirname "$LOG")"
touch "$LOG"                                              # the file must exist before the harness starts
cd "<abs path to the agent folder on the Hub>"
export PYTHONPATH=src
uv run python -m receptionist.agent dev >> "$LOG" 2>&1    # keep this session open for the run
```

In the harness shell set `export ACC_WORKER_LOG="$LOG"` (the same file). The harness tails the file from its
current end, so lines written before the run never count. Do not reuse a log from an earlier run.

**Stopping the worker:** the worker writes the TP Call Log (`calls.log_call`) at job shutdown (~20 s after
the caller disconnects). After hangup, the harness tails `ACC_WORKER_LOG` for up to 90 s waiting for that
committed write and prints `"call log written; safe to stop the worker"` (or `"call log NOT seen; do not
stop the worker yet"`). **Stop the worker only after `"call log written; safe to stop the worker"` is
printed.**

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

`npm test` runs `node --test test/unit.test.mjs test/campaign.test.mjs test/portable.test.mjs test/gen-wavs.test.mjs test/suite-list.test.mjs`
(288 tests: 155 unit, 85 campaign, 23 portable, 21 WAV generation, 4 suite-list). `test/suite-list.test.mjs` fails when a `test/*.test.mjs` file is not in that list. Add every new test file (for example the S2-8 offline AH run) to the script. The unit file covers the ordering-proof tests and the calls 4-8 check: env parsing, redaction and the leak check, leak
purge and the minimal refusal report, the agent-state and RPC parsers, the call ledger (missing,
alternate path, inconsistent, lock held, cap, zeroed, no call1, another campaign, the existing
format), the snapshot validation (null, empty, array, missing or short name lists, baseline mismatch),
the baseline file, the baseline gate order, the DEBUG and NODE_DEBUG refusals at each entry point,
the live-mode refusals, token claim decoding, scenario validation, the call plan, the WAV reader, the
placeholder flag and the run_params binding of the regenerated step 9 WAV, the stop rules (realistic SDK lines,
the worker `stop_reason` field, provider fixtures, local-line exclusions, benign negatives, case, the full-text
scan), the one rule registry (every rule persists FAILED-STOP, refuses the next reservation and exits 2), the
in-progress reservation and finalize-by-id, the halt marker, the settle rule (DONE only with log coverage), the
operator exit codes (the ledger failure takes precedence over the leak refusal), the worker log tail (history
ignored, a late 429 caught by the drain, multi-byte split reads, an unreadable path refused, a file replaced by a
larger one or removed), the provider scoping of HTTP status lines, the rejected-handshake records, the reason-only
report, the booking window of the step 9 WAV (1 to 14 days ahead, in the harness zone), and the strict pre-run
freshness. The campaign and portable files cover the acc-ah-protocol ledger, the dispatch gates and the docker log
reader's record model (one record per line per stream, stream tails as final records, no merging across streams or
polls, commit evidence only from a poll that exits 0). No network, browser or site is used.

## Ordering proof (council X-10)

The mid-call record snapshots for calls 2 and 3 cannot run from the harness (records are read only on the
Hub, by `hub-snapshot`). Council decision X-10 (option a) replaces them with a post-call proof on the Hub. The
harness adds the evidence; the Hub checks it.

**Harness (this folder, `lib/timing.mjs`):**

- Every event carries `epoch_ms` (harness UTC) and `step_id` (the scenario step that wrote it).
- Two clock samples: `start` (before the reservation) and `end` (after hangup). Each is one HEAD request to
  `ACC_SITE_CLOCK_URL`. The `Date` header is whole seconds, so the server time is taken as the centre of
  that second; the sample records the raw header, the round trip (RTT) and the offset.
- **Tolerance T = 3 s** (inside the register's 2–5 s band). It sets the largest allowed start-to-end drift,
  the largest allowed RTT, and the margin inside which a harness-against-server ordering is
  INCONCLUSIVE.
- **The spoken "yes" to confirm click gap is at least 3 × T = 9 s.** The call-2 scenario sets
  `min_gap_from: step9_spoken_yes_no_click` on the click, and the click waits until 9 s have passed.
  The checker re-checks the gap from the event log.
- `ordering-capture.json` is written into the sealed bundle: the schema, T, the gap, the clock verdict
  (`OK`, `MISSING`, `UNRELIABLE` or `DRIFT`), and the markers: `run_start`, `step9_prompt`, `yes_end`,
  `confirm_click`, `after_step13`, `after_step19`, `hangup`, `run_end`. A live run whose clock is not `OK`
  fails its own verdict.
- `ordering-dry-run.mjs` writes a capture from a synthetic timeline with no browser, no network, no
  token and no ledger. It imports no Playwright and never calls `fetch`.

**Hub (`scripts/acceptance/acc_voice_records.py`, read-only; it writes only its own JSON files):**

0. The run id is `ACC_VOICE_RUN_ID` (required in live mode, checked before any reservation). Both snapshots and
   `check-call` take the same `--run-id`. A capture or snapshot bound to another run fails.
1. `hub-snapshot --label pre-run --run-id <id> --site <site> --container <backend> --out
   <run>/record-snapshots/pre-run.json` before the call (section 2.2 of RECORD-CHECKS-AND-CLEANUP.md). The harness
   refuses it unless it is fresh, matches the baseline and is bound to this run.
2. `hub-snapshot --label post-hangup ... --out <run>/record-snapshots/post-hangup.json` after hangup, once the worker
   process has exited and the site is quiet: the timeline. Each
   snapshot is one consistent, read-only database read of the records (names, times, links), the Deleted Document
   tombstones (never their `data`) and the series counters, stamped with the database clock. No record is read over
   HTTP and no read-back key is used.
3. `check-call --run-dir <run> --call call2|call3|call4|call5|call6|call7|call7b|call8 --run-id <id> --expect ...`. The one entry point for calls 2–8:
   the ordering proof, the record count/modification and attribution rules and the counter check, from those two files only.
   It writes `records-ordering.json` and `records-check-call.json`. It exits 0 only for PASS; exit 4 is PASS without an
   attributed name and does not count.
4. `ordering --run-dir <run> --call call2|call3|call4|call5|call6|call7|call7b|call8 --run-id <id>` runs the proof alone (pure: no site, no key).
5. `ordering-dry-run --out <folder>` runs synthetic cases for calls 2–8 through `check-call --dry-run` (pass
   and every fail mode). Each must give its expected status and exit code.

**Clock (recomputed by the checker).** The checker rebuilds each sample's offset, round trip and uncertainty from the raw
evidence: `t_send_ms`, `t_recv_ms` and `date_header`. It never reads the harness's own `offset_ms`. A Date header that is
missing or unparseable fails. A round trip above 1 s fails (the harness refuses such a start sample before the
reservation). The drift between the two samples must be at most T. For each comparison the band is
`max(T, worst uncertainty + drift)`, with the worst sample's uncertainty (500 ms Date granularity plus RTT/2), never an
average. A harness-against-server ordering inside the band is INCONCLUSIVE, which fails.

**Rules.** The **server anchor** is the one `AI Confirmation` row in the window with status `confirmed` or `consumed`
and `confirmed_at` set. It must be `consumed` by an `AI Operation` of the same session that targets the Appointment in
the window. Server times are compared exactly with each other (same clock; a same-second tie is allowed). Harness times
are offset-corrected and must clear the band to count.

- Capture and snapshots: live capture (a dry run only with `--dry-run`); scenario equals the call; markers exist and
  strictly increase (call 2: run start, yes, Confirm click, step 13, hangup, run end; call 3: run start, step 19,
  hangup, run end); the capture, pre-run and post-hangup all carry the run id; the pre-run `taken_at` is at or before
  the window start (run start less the band), and the post-hangup `started_at` (read before the transaction) is at or after the hangup plus the band.
- Call 2: the gap is at least 9 s; exactly one anchor, with no harness-clock fallback (no anchor, or an unstamped
  confirmed or consumed row placed in the window by its creation, `consumed_at` or modification, FAILS, even beside a
  valid anchor); the anchor is consumed, has a consumed time and is consumed by an
  operation of the same non-empty session that targets this Appointment; the anchor is after the spoken yes by more than the
  band; the anchor is not before the Confirm click beyond the band; step 13 is after the anchor; exactly one
  Appointment, one Event (linked by `calendar_event`) and one TP Call Log are created in the window; none is created
  before the anchor; `confirmed_at` ≤ `consumed_at` ≤ the Appointment creation, and `consumed_at` is not before the window.
- Call 3: no Appointment, Event, AI Confirmation, AI Handoff Grant, HD Ticket or AI Verification Challenge is created in
  the window (so none before step 19);
  exactly one TP Call Log in the window.
- Both: no AI Confirmation other than the anchor is consumed in the window (call 3 has no anchor; a row marked
  `consumed` with no `consumed_at` and modified in the window counts); every pre-run row of a counted doctype is still
  present; no Deleted Document for a counted doctype is new since the pre-run snapshot; the rows new since the pre-run snapshot are exactly the
  rows created in the window, HD Ticket included; malformed creation, `confirmed_at` or `consumed_at` times fail (the report is still
  written).

**FAIL, not INCONCLUSIVE:** a harness-against-server result inside the band is INCONCLUSIVE and counts as FAIL.

**Limits (stated, not hidden):**

- There is no harness-only path for call 2 (round 4). A booking written in the Confirm request lands within a second of
  the click, so it cannot prove the order; without the `AI Confirmation.confirmed_at` server anchor the call FAILS, even
  when the booking lands more than T after the click.
- The proof shows the order of server-side writes. It does not show what the agent said or that the on-screen
  Confirm was pressed; the audio and screenshots keep those (E2E-15, R-1 review).
- A permanent delete without a Deleted Document row is detected for series-backed doctypes (Appointment, HD Ticket,
  Event) by the `tabSeries` counter check (RECORD-CHECKS-AND-CLEANUP.md, section 2.4), with counters read in the same
  `hub-snapshot` transaction as the records. **Known residual (round 4, not closed):** a permanent `delete_doc`, of a row created after the pre-run read, of the NEWEST HD Ticket or Event
  rewinds the counter (Frappe reverts it) and passes the check; the mitigation (AI principals hold no delete right) is a
  claim to verify, and a human delete in the window is not covered. The check is NOT applied to hash, field and
  autoincrement doctypes (AI Confirmation, AI Handoff Grant, AI Verification Challenge, TP Call Log): those rely on the
  Deleted Document row alone (residual).
- L4: the Hub must confirm that `ACC_SITE_CLOCK_URL`'s Date header reflects the Hub clock, not an edge proxy, before
  any live call.
- Clock samples use the site's `Date` header (whole seconds). Their uncertainty (up to about half a second
  plus RTT/2) is recorded in each sample and is inside T.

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
2. Every reservation counts toward the cap of 8 (upgraded from 3 via `upgrade-cap.mjs`), whatever its outcome. The cap is never reset or lowered.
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
  - **Enforced twice.** The worker meters each usage event and ends a call at its ceiling, a context breach, the turn or time limit, or a missing usage event (worker `spend.py`, `CALL_*` settings; the Hub needs the redeploy and `CALL_MODEL_CONTEXT_TOKENS`). The harness meters the room-bound `call usage turn` lines, ends the call on the same rules (`endCallSpend`), deletes the room, and requires a matching `call budget` line within 20 s.
  - **Room binding.** Usage, budget, spend-stop and call-log records count only for the dispatched room; other records are dropped and counted (`foreign_usage_records`).
  - **Settlement.** One locked write charges `max(measured call usage, minutes x US$0.023)` plus the shared reserve, and records the halt and an evidence summary. Missing evidence charges `R`. A measured cost above C halts as `ceiling-breach`.
  - **Canary gate.** Until round-1 `AH-01` passes, only that call (or its authorised infra/harness re-run) reserves. A failed canary with work started halts as `canary-failed`; `--accept-canary "<note>"` is the owner action after Council review.
  - **Halt marker.** A provider stop writes `<ledger>.halt` before any other side effect; reservation re-checks it inside the lock. `--resolve-halt-marker "<note>"` moves it into the ledger. A marker that cannot be written exits 4.
  - **Shared costs.** `--reserve-shared-cost <kind> <maxUsd> [<maxTokens> <ratePerMillionUsd>]` and `--settle-shared-cost <id> <measuredUsd>` (kinds `tts-lines`, `wren-extra`). A reservation needs an enforceable upper bound: `tts-lines` needs an explicit `maxUsd` (the free TTS model costs 0 but is still bounded). For `wren-extra` the bound is `maxTokens x ratePerMillionUsd / 1e6`, the work's real worst case; it is never clamped, and a `maxUsd` below it **refuses** the reservation. The rate is one number for every token, so pass the HIGHER of the model's input and output rates (an output-heavy job priced at the input rate would be under-bounded), and make the work enforce `maxTokens` as input plus output tokens together. (If you need separate input and output limits, add them to the command; today there is one `maxTokens`.) The command prints the bound, and the shared work must be limited to it. **Settling needs a measured value**: `--settle-shared-cost` without `<measuredUsd>` is refused and the reservation stays open; the reserve is never charged in its place. Settling above the reserved bound is a breach: the measured amount is charged, a fresh `shared-overrun` halt is persisted and the halt marker is written. A settlement or finalize that reaches US$6.50 or exceeds US$7.50 always persists a fresh halt (replacing any older, even resolved, halt and deleting its owner resolution), and an excess over US$7.50 also writes the marker.
  - **Halt and resolution binding.** Each halt carries an `id`; `--clear-campaign-halt` binds the owner resolution to that id (`owner_resolution_for`), so an older resolution is never current for a newer halt. `--resolve-halt-marker` does NOT assume the marker is newer than the ledger's halt: an UNRESOLVED current halt stays primary and the marker's halt is queued in `pending_halts` (skipped when the same kind and rule is already current or pending); a resolved or absent halt is replaced by the marker's halt (the prior resolution is deleted). Nothing unresolved is ever dropped.
  - **One clear per halt (`pending_halts`).** `--clear-campaign-halt` resolves the current halt and promotes the next queued one, KEEPING its original `id`; the campaign is released only when the current halt is resolved and nothing is pending. `--accept-canary` promotes the next queued halt the same way.
  - **`--halt-id`.** Pass `--clear-campaign-halt "<note>" --halt-id <id>` to clear only the halt you reviewed; if the current halt has another id the clear is refused. `--show-halts` prints the current halt and every pending halt with id, kind and rule (read-only); `--resolve-halt-marker`, `--clear-campaign-halt` and a provider stop also print the ids they touch, and the ledger summary carries `campaign_halt_brief` and `pending_halt_list`.
  - **Sidecar markers.** A second stop that finds `<ledger>.halt` already present writes `<ledger>.halt.extra-<uuid>` instead of being dropped. A sidecar is a halt gate on its own: with or without the main marker, every reservation, shared-cost reservation, clear, accept-canary and post-reservation gate (`durableHaltReason`) refuses while any exists. `--resolve-halt-marker` folds the marker and every sidecar into the ledger (re-scanning for sidecars written during the run), renames them to `<ledger>.halt.resolved-<stamp>[-extraN]` and runs even when only a sidecar remains. An empty or unparseable marker or sidecar does not block resolution: it becomes a halt of kind `unreadable marker`, its raw bytes kept in `halt_marker_history[].raw`. To clear by hand (README step 4 above), remove the main marker AND every `.halt.extra-*` file.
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
- **Live guards.** A live Wren run needs an https Wren origin listed in `ACC_ALLOWED_ORIGINS`, `ACC_AH_RUN` matching the run id, `ACC_AH_ROUND` equal to the round digit, an absolute `ACC_ADMISSION_KEY_FILE`, and `ACC_AH_WREN_CHAT=allow` (owner confirmation Q-E). Staff steps also need the Desk origin in `ACC_DESK_URL` and the staff login in the named environment variables. Values are never printed. The S1-3 token guard (`liveTokenRefusal`) lets a live run through only on this path, where the site asks the worker call-token endpoint and the harness mints no LiveKit token; every other live path is still refused.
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
