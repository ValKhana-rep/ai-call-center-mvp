# 16 — Autonomous Voice Testing (revised 2026-12-08)

**Status:** Revised design, matched to `main` at `88a0d60`. Phase 0 (no spend, no live call) is done. Phase 1 call 1 is recorded as **BLOCKED, not PASS** (see §7). Calls 2–3 need an explicit owner go.

**Provenance.** The earlier "Autonomous Voice Testing Design" text was not present in this repository or in `E:\acc-work\acceptance\` when this revision was written. This revision is built from (a) the owner's approval of an autonomous voice-testing design on 2026-12-08, (b) the review of that design in `E:\acc-work\acceptance\REPORT-2026-12-08-SEEDSPLIT-AND-FABLE-REVIEW.md` (Part B1), and (c) the harness that is on `main`. Where the earlier text and the implementation disagree, the implementation wins. Synthetic data only.

**Precedence.** This document sits under `docs/14_ARCHITECTURE_CORRECTION_v1.3.md` (architecture) and `docs/12_IMPLEMENTATION_CONTRACT_DETAILS.md` (contracts). It does not change any acceptance row in `docs/05_TEST_STRATEGY.md`. Rows that require a live owner-attended call stay owner-attended.

---

## 1. Purpose and scope

The harness exercises the **real receptionist** through the **real caller page** (`agent/demo/caller.html`) and checks the **real staff page** (`agent/demo/staff.html`) and the server records. It removes the need for a person to speak the scripted caller lines. It does **not**:

- replace the owner as caller and attestor for the formal rows (C1–C4, OC-8 formal leg, E2E-39 live-attended tier);
- decide any verdict on its own: deterministic record checks decide integrity, isolation and permissions; the owner reviews the audio for spoken answers;
- run in CI. CI stays text-mode with no LiveKit, no Gemini and no paid inference (`docs/05_TEST_STRATEGY.md`).

## 2. What is on `main` (88a0d60)

| Piece | Location | State |
|---|---|---|
| Caller page | `agent/demo/caller.html`, `caller.js` | On main. Joins the room, publishes mic, shows `#agent-state` and `#audio-sink`, offers simulated code delivery and code entry over RPC. Token is pasted by hand. Transcript is off, text input is disabled. |
| Staff page | `agent/demo/staff.html`, `staff.js` | On main. Audio-join utility only. Takes LiveKit URL, grant token and ticket reference. Holds no Frappe credentials. |
| Handoff grant | `apps/ai_call_center/.../api/handoff.py` (`request_grant`, `list_pending`, `validate`) | On main. A staff user with their own Frappe session requests a single-use grant for a ticket. |
| Stop rule and Hub-only record snapshots | PR #24 (`88a0d60`) | On main. Calls 2–3 record checks run on the Hub. |
| Voice harness (Phase 1 prep) | `agent/tests/voice/harness/` (`run-call.mjs`, `lib/*.mjs`, `scenarios/`, `test/`) | On main. Prep only in its own right; the Phase 1 run is recorded in `E:\acc-work\acceptance\voice\phase1\`. |
| Record checks | `scripts/acceptance/acc_voice_records.py` (Hub) | On main. Fails closed when no snapshot exists. |

## 3. Architecture (as implemented)

```
OMEN (browser + harness)                         Worker (OMEN, pinned SHA)
  Chromium (Playwright)                            agent/ receptionist
    caller.html  <-- WAV via micShim --> LiveKit room --> Gemini Live session
    #audio-sink  --> MediaRecorder (remote track)
  run-call.mjs: turn-taking on #agent-state, deadline, ledger, leak guard
                                                   Hub (product + records)
                                                     Frappe ai_call_center, staff session
                                                     acc_voice_records.py (read-back)
```

Key decisions, each matching the implementation:

1. **No virtual audio devices.** Chromium fake-media flags supply the permission and device layer. `micShim` (Web Audio) feeds **one WAV per step**, because Chromium's `--use-file-for-fake-audio-capture` takes one file per launch and loops it. Phase 0 proved injection on the OMEN.
2. **Remote audio** is recorded from `#audio-sink` with one MediaRecorder per `<audio>` element, started on `playing`.
3. **Turn-taking** waits for `#agent-state` to show `(listening)` for 800 ms before the next utterance. The page's own code is not changed.
4. **Fixed WAV utterances** drive acceptance rows. Gemini-driven adaptive callers are not used for acceptance (see §6).
5. **Confirm and code entry** are page buttons. The harness may click them, because the page is ours (synthetic data).
6. **Controller owns privileged actions.** Tokens are minted locally from the LiveKit secret (`lk token create --token-only`), go straight into the page field, and are never printed or written.
7. **The worker records nothing by policy** (`session_policy.py`: audio, traces, logs and transcript off; redaction on). The harness therefore keeps its own transcript and event log. Those logs stay outside the product and follow the same redaction rules.

## 4. Scenario contract

Scenarios are version-controlled YAML under `agent/tests/voice/harness/scenarios/`. Each step names one WAV, the expected page state, and the record check it feeds. A scenario ends on a deterministic condition, never on a model's judgment.

**Handoff scenarios are rewritten to the real contract:**

| Earlier wording | Implemented contract (replace with) |
|---|---|
| "staff accept via UI" / "transfer accepted" | Staff has no accept or reject screen. The staff user requests a grant with `handoff.request_grant` under their own Frappe session, then enters the grant token in `staff.html` and joins. |
| "staff reject" (S08) | There is no reject. If nobody joins, the receptionist offers a callback (`agent/src/receptionist/handoff.py`). Scenario asserts the callback offer, labelled **unavailable**, not rejected. |
| "escalation during a second call" (S05) | The handoff endpoint serves **one call at a time** on a fixed port (`agent/README.md`). Scenario must run after the first call is closed; concurrent escalation is out of scope until the worker changes. |

**Deterministic checks replace model judgment** for these claims:

- "English only" becomes measured energy on the agent track.
- "No overlap after takeover" becomes: agent-track energy stops within a fixed window after the staff join event, and `#agent-state` leaves `speaking`.

## 5. Evidence bundle (per run)

Written to a run folder with its own ACL (current user only): `transcript.txt` (harness log of what was said and what was heard), `events.jsonl`, `verdict.json`, `audio/remote-track-N.webm`, masked `shots/*.png`, `wavs` hashes, `redaction.json`, `SHA256SUMS.txt`.

**Redaction rules:**

- Every text artifact is scanned for each secret value and token-shaped string before sealing. A leaking file is **deleted**; the run is replaced by a minimal `REFUSED_LEAK` verdict and exits 3.
- Grant tokens and LiveKit tokens never appear on screen or in files. Screenshots are masked where identity or token fields show.
- No customer data beyond synthetic fixtures.

**Verdict rule:** a run is `PASS` only when every step has evidence **and** the Hub record checks pass against the pre-run snapshot. Missing evidence is `BLOCKED`, not `FAIL` and not `PASS`.

## 6. Where an adaptive caller is allowed

Gemini-driven callers are **exploratory only**: scenarios S06 and S09 as named in the review. They are never used for acceptance rows. Reason: an adaptive caller can rephrase until the receptionist succeeds, and both sides share a model family, so their errors correlate. Findings from exploratory runs are not evidence for a row.

## 7. Phases, caps and current state

| Phase | Content | Spend | State |
|---|---|---|---|
| 0 | Injection and remote-capture proof on the OMEN; WAV generation with built-in speech; no-agent dry join | None | **Done.** Evidence in `E:\acc-work\acceptance\voice\phase0\`. |
| 1 | Call 1 (steps 1–2, E2E-01 path) | Free tier, capped | **Recorded BLOCKED.** Agent steps ran; record checks could not run (no snapshot program and no read-back identity on the OMEN). The worker log shows no 429, RESOURCE_EXHAUSTED or model-access error. |
| 1 | Calls 2–3 | Free tier, capped | **Not run.** Needs an owner-chosen weekday, WAV regeneration for step 9, a clean call 1, and an explicit owner go. |
| 2 | Scripted E2E-39 paths, E2E-22 voice leg, OC-13 | Capped | Not started. Runs on the frozen revision only. |
| 3 | R-1 rehearsal | Capped | Owner present as caller and attestor. |
| 4 | Formal C1–C4 | Owner calls | Owner-only. The harness may pre-check state and clean fixtures. |

**Call cap.** The ledger (`ACC_VOICE_CALL_COUNTER`) allows **three calls in total**, is never created by the harness, and refuses a fourth. Call 1 is recorded as spent. Each reservation takes a lock and is written before minting. A `FAILED-STOP` or an unwritable finalize leaves a halt marker that only the owner removes.

**Stop rule.** The worker's redacted record carries `stop_reason` (`quota`, `rate_limit`, `permission`, `model_access`, `auth_invalid`). That field is the primary signal. A quota or auth stop ends the campaign.

**Fixtures.** Calls change bookings, tickets and grants. Before formal acceptance, run-created mutable records are deleted by exact name after call 2, using a System Manager identity provided via `request_secret`, under the council ruling of 2026-12-08 (snapshot names and field values pre-run; stop if attribution is ambiguous; post-cleanup snapshot must match pre-run).

## 8. Owner-only items (not automated)

- The physical staff device (`docs/08_DEMO_RUNBOOK.md` step 15).
- Attestation of spoken answers and the formal C1–C4 calls.
- Every credential: LiveKit keys, `GOOGLE_API_KEY`, the read-back identity, staff credentials. Delivered only through `request_secret`, never chat.
- Any paid billing, credits or auto-recharge (none authorized).
- Consent for any recording or transcript kept outside the product (`docs/04_SECURITY_AND_PRIVACY.md`).

## 9. Pending (not on `main` at 88a0d60)

- Gate B prep branch (`feat/gate-b-technical-prep`): Desk "Join call" action, Nod launcher, scoped tokens in the worker, HTTPS through Tailscale Serve. Until HTTPS lands, the staff microphone works only on `127.0.0.1` or `localhost` (secure-context rule).
- Owner-briefed PR items not yet on main: PR #26 setup, upstream and upload guards; PR #28 X-10 ordering proof; PR #29 Agent read-only Appointment; X-11b guards. **Numbering caveat:** the owner brief numbers these as they are numbered in the private Hurbur repo. `docs/08` also cites private-repo numbers (#29 `reset_demo` repair `3f6276a`, #30, #32, #37) that are not on the public `main`, and public #29 is not the same change. Reconcile the numbers before any of these is cited as merged.
- Voice harness follow-ups: a rerun of the hermetic suite on current `main` (Phase 0 ran against an older commit).

## 10. Limits

- Nothing here is final acceptance. A live voice call is provisional evidence until the owner-attested formal rows pass on the frozen revision.
- Chromium fake-media behaviour is verified on the OMEN only.
- The Gemini 3.8 Live identifier is confirmed reachable by the Phase 1 call 1 session, not by a separate model-list check.
