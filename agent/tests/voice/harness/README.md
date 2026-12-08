# Autonomous voice harness (Phase 1 prep)

Drives the existing `agent/demo/caller.html` in Chromium with fixed WAV utterances, so the real
receptionist can be exercised without a person speaking. Synthetic data only. Prep only in this
change: no live call has been made with it.

Design: `E:\acc-work\design\ACC_Autonomous_Voice_Testing_Design_Rev2.md` (section 06, Phase 1).
Phase 0 evidence: `E:\acc-work\acceptance\voice\phase0\REPORT-OMEN.md`.
Phase 1 prep report: `E:\acc-work\acceptance\voice\phase1-prep\REPORT.md`.

## What it does (and what it does not)

| Piece | Where | Notes |
|---|---|---|
| Static server | `lib/server.mjs` | `agent/demo` on `127.0.0.1:5173` only. WAVs under `/__wavs/`. |
| Microphone | `lib/inject.mjs` (`micShim`) | One WAV per step. Chromium's `--use-file-for-fake-audio-capture` takes one file per launch and loops it, so a per-step WAV needs this Web Audio shim. Fake-media flags still supply the permission and device layer. |
| Remote audio | `lib/inject.mjs` (`remoteRecorder`) | One MediaRecorder per `<audio>` in `#audio-sink`, started on `playing` (Phase 0 found capture before playback returns no tracks). |
| Turn-taking | `run-call.mjs` | Before each utterance, waits until `#agent-state` shows `(listening)` for 800 ms. Parses `lk.agent.state` from the page text; the page's own code is not changed. |
| Token | `lib/mint.mjs` | `lk token create --join --room --identity --valid-for 15m --agent ai-receptionist --token-only`. Local JWT signing. The token goes straight into the page field and is never printed or written. |
| Call cap | `lib/counter.mjs` | Global counter file, written before any token is minted. Refuses a fourth call. |
| Deadline | `run-call.mjs` | Hard limit per call, never above 180 s; the browser is closed 10 s after the limit. |
| Network | `run-call.mjs` | Only `127.0.0.1:5173`, the pinned SDK URL (`livekit-client@2.24.1`, SRI in `caller.html`), and the LiveKit host in live mode. Everything else is aborted and counted by host. |
| Evidence | `run-call.mjs` | `transcript.txt`, `events.jsonl`, `verdict.json`, `audio/remote-track-N.webm`, masked `shots/*.png`, `wavs` hashes, `redaction.json`, `SHA256SUMS.txt`. The folder ACL is set to the current user. |
| Leak guard | `run-call.mjs` | Every text artifact is scanned for each secret value and token-shaped string before sealing. A hit refuses the bundle (exit 3). |
| Record snapshots | `run-call.mjs` + `scripts/acceptance/acc_voice_records.py` | Read-only counts at `pre-run`, each `snapshot` step, and `post-hangup`. Runs only through `ACC_RECORD_SNAPSHOT_PROGRAM`. |

Not done, on purpose:

- **No video recording.** Playwright video cannot mask the verification-code field, and the
  design requires masked recordings. Screenshots are masked instead. The owner must accept this
  or request a masking method.
- **No agent transcript.** The worker keeps none (`record` policy in `agent/README.md`). The
  harness records what it played and the agent's state. Speech content is judged from the audio.
- **No LiveKit or Gemini call in prep.** `--offline` never mints, connects or reserves a call.

## Scenarios (owner plan)

| File | Calls | Steps | Notes |
|---|---|---|---|
| `scenarios/call1.yaml` | 1 | run sheet 1, 2 (E2E-01) | greeting, two utterances, hang up |
| `scenarios/call2.yaml` | 2 | run sheet 3, 5, 9, 10, 13 | adds the step 6 identity line and the page's own code entry, because 9, 10 and 13 need a verified caller. Step 9: spoken yes, no click; then the page's Confirm (step 10). |
| `scenarios/call3.yaml` | 3 | run sheet 19 | new room, new dispatch |

Each `speak` step is gated on the agent state and its WAV hash. Live runs refuse a placeholder WAV
(`placeholder: true` in `wavs/manifest.json`) and any WAV whose hash differs from the manifest.
`step09_booking_request.wav` is now regenerated for call 2 (Wednesday 9 December 2026, from
`wavs/run-params-call2.json`). Its phase 0 placeholder is in git history only.

## Preconditions for a live call (none met in prep)

1. Owner confirmations listed in `Phase 1 prep report`, section "Owner confirmations".
2. `step09_booking_request.wav` regenerated from the call 2 run params (done; hash in the manifest).
3. The worker running on the OMEN from the same `agent` SHA as the rest of the run.
4. Free-tier availability and billing settings confirmed (owner).
5. Readback credentials available to the snapshot program through `request_secret` (not in a file).

## Regenerate the step 9 WAV (from run params)

The weekday is chosen on the session day (runbook Q14, `ACCEPTANCE-RUNBOOK-FINAL.md`) and recorded
in the run manifest. Write a run-params file from it, then regenerate:

```powershell
# run-params.json: {"weekday_date": "YYYY-MM-DD"}   (Mon-Fri, within 14 days ahead)
powershell -NoProfile -ExecutionPolicy Bypass -File agent\tests\voice\wavs\gen_wavs.ps1 `
  -RunParams <path to run-params.json> -Names step09_booking_request.wav -UpdateManifest
```

Without `-RunParams` the script refuses to regenerate step 9 (exit 2). The `-UpdateManifest` switch
clears the placeholder flag and records the date source.

PowerShell 5.1 writes the manifest with a UTF-8 BOM and reorders keys, so the call 2 manifest was
edited in place (step 9 entry only). Check `git diff` after any regeneration and keep the diff to
the regenerated entry.

## Worker start (Phase 1, from `agent/` on the OMEN, not started in prep)

From `agent/README.md`, "Live demo runbook" (R6), with the repository venv:

```powershell
cd C:\acc\agent-demo\agent
uv sync --locked
$env:PYTHONPATH = "src"
uv run python -m receptionist.agent dev      # registers as agent name ai-receptionist
```

- The worker is dispatched explicitly: every room needs the `--agent ai-receptionist` token
  (the harness mints it that way).
- The worker reads `agent/.env.local`. Names needed are in `agent/.env.example`.
- **Fixed handoff port:** `HANDOFF_ENDPOINT_PORT` in `agent/.env.local` (name present; value not
  recorded here). `docs/08` uses `8787` as its example. Calls 1–3 do not use the staff handoff, so
  the endpoint is not needed for Phase 1. `HANDOFF_STAFF_ORIGIN` is checked by `check-origin.mjs`
  (MATCH against `http://127.0.0.1:5173`).

## Commands

```powershell
cd E:\acc-work\wt\voice-phase0\agent\tests\voice\harness
npm ci                                                     # pinned playwright-core and yaml only
npm test                                                   # 13 hermetic unit tests
node check-origin.mjs                                      # MATCH / MISMATCH only
node gemini-model-check.mjs                                # read-only model list; no generate call
node mint-token.mjs --dry-run                              # claims only; token discarded
node run-call.mjs --check-only --scenario scenarios\call1.yaml
node run-call.mjs --offline --scenario scenarios\call1.yaml   # no connect, no counter
node run-call.mjs --scenario scenarios\call1.yaml          # LIVE: one call from the counter
```

Live mode needs `ACC_RECORD_SNAPSHOT_PROGRAM` (and optionally `ACC_RECORD_SNAPSHOT_ARGS` as a JSON
array, `ACC_RECORD_ENV_FILE`). Without them the record snapshots are recorded as failed checks, so
the call cannot be reported as complete.

## Environment and secrets

- Keys are read from `C:\acc\agent-demo\agent\.env.local` by name, into a process-local object.
  They are not placed in `process.env`, so Chromium does not inherit them. The LiveKit pair goes
  only to the `lk` child process.
- Set `DEBUG` to nothing. The runner refuses to start if `DEBUG` is set (Playwright debug logs can
  echo values).
- Never add a key to an argument list, a file or a chat message.

## Tests

`npm test` runs `test/unit.test.mjs`: env parsing, redaction and the leak check, the agent-state
and RPC parsers, the call cap, token claim decoding, scenario validation, the call plan, the WAV
reader and the placeholder flag. No network or browser is used.

## Known limits (Phase 1 gaps)

See `Phase 1 prep report`. In short: step 19 has no tool-level trace (the worker keeps none), the
call log is written at worker shutdown (timing depends on the LiveKit room departure timeout), and
egress is limited by Playwright for HTTP and WebSocket only. WebRTC UDP is not covered by the
harness and needs an OS firewall rule on the OMEN.
