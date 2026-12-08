# Phase 1: record checks and fixture cleanup (acc-demo)

Scope: what calls 1–3 can create on the demo site, the deterministic checks that decide record
outcomes, and the cleanup steps. Nothing here has been run. The checks run from the OMEN with the
read-back identity; cleanup runs on the Hub, by hand, after owner approval.

Synthetic data only. The demo site is `acc-demo` on the product host (ValKhana Hub).

## 1. What the calls can create

| Record | Created by | Call |
|---|---|---|
| `Appointment` + linked `Event` | `booking.book` after the page's Confirm (run sheet step 10) | 2 |
| `AI Confirmation` | proposal / confirmation (state may change at proposal, before the click) | 2 |
| `AI Verification Challenge` | verification (run sheet steps 6–7) | 2 |
| `HD Ticket` (complaint) | `ticket.create_ticket` (step 13) | 2 |
| `TP Call Log` | `calls.log_call` at worker shutdown, one per call | 1, 2, 3 |
| `AI Handoff Grant` | staff handoff only | none in Phase 1 |
| `AI Operation`, `AI Action Log` | audit rows written by the server | all (kept, see section 4) |

## 2. Deterministic record checks

Implemented in `scripts/acceptance/acc_voice_records.py` (read-only; read-back identity only).
Counts come from `frappe.client.get_count` through `AcceptanceClient`, the same client the
acceptance scripts use.

Snapshots, in order: `pre-run` (before connect), the call's own labels (`after-step2`,
`after-step9-before-confirm`, `after-step13`, `after-step19`), and `post-hangup` (after teardown,
after a 5 s wait for the worker's shutdown write).

| Call | Rule (from → to, metric, expected delta) |
|---|---|
| 1 | pre-run → after-step2: appointments 0, events 0, ai_confirmations 0, hd_tickets 0, handoff_grants 0 |
| 1 | after-step2 → post-hangup: appointments 0 |
| 1 | pre-run → post-hangup: call_logs +1 |
| 2 | pre-run → after-step9-before-confirm: appointments 0, events 0 (spoken "yes" did not book, OC-13) |
| 2 | pre-run → after-step13: appointments +1, events +1 (step 10 committed exactly one) |
| 2 | pre-run → after-step13: hd_tickets ≥ 0 (the complaint may create or update; priority is judged from the ticket, not by this rule) |
| 2 | pre-run → post-hangup: call_logs +1, handoff_grants 0 |
| 3 | pre-run → after-step19: appointments 0, events 0, ai_confirmations 0, handoff_grants 0 |
| 3 | pre-run → post-hangup: call_logs +1 |
| all | contact-scoped appointment count ≤ total appointment count |

Pass means every rule holds and every snapshot exists. A missing snapshot is a FAIL. The check
writes `records-check.json` into the run folder.

Commands (OMEN). The Python interpreter is the worker venv's (stdlib only):

```powershell
$py = "C:\acc\agent-demo\agent\.venv\Scripts\python.exe"
$chk = "E:\acc-work\wt\voice-phase0\scripts\acceptance\acc_voice_records.py"
& $py $chk check --run-dir "E:\acc-work\acceptance\voice\phase1\call2-live-<stamp>" --call call2
```

Snapshot (the harness runs this itself when `ACC_RECORD_SNAPSHOT_PROGRAM` is set):

```powershell
& $py $chk snapshot --label pre-run --out "<run>\record-snapshots\pre-run.json" --env-file "<readback env file>"
```

The `--env-file` must hold `ACC_BASE_URL`, `ACC_SITE`, `ACC_READBACK_KEY`, `ACC_READBACK_SECRET`.
These are not on the OMEN today. They must come from `request_secret` at run time, never from a
file the repo or the chat can read (owner decision O-3).

### 2a. Post-hoc check for call 1 (no pre-run snapshot)

Call 1 ran with `ACC_RECORD_SNAPSHOT_PROGRAM` unset, so it has no `pre-run` snapshot and the rules
above cannot run for it. Rather than repeat the call (cap of 3 calls, 1 used), ask the site what
was **created or edited inside the call window**. The mode is `postcheck` in the same script. It is
read-only and uses the read-back identity only.

| Rule | Expected |
|---|---|
| `creation` in window, for `Appointment`, `Event`, `AI Confirmation`, `AI Verification Challenge`, `HD Ticket`, `AI Handoff Grant` | 0 each |
| `creation` in window, `TP Call Log` | exactly 1 |
| `modified` in window but `creation` before it, for `Appointment`, `Event`, `HD Ticket`, `AI Handoff Grant` | 0 each (no edit to a pre-existing row) |

Window: from the call's reservation time (`call-counter.json`, `reserved_at`, UTC) minus a margin,
to the end of `events.jsonl` plus a margin. For call 1 the reservation was `2026-12-08T01:49:41Z`
and the run lasted about 37 s, so use a window of about 10 minutes around it. Frappe stores
`creation` and `modified` in the **site clock**, not UTC: convert the window to the site timezone
before the run (check the site's System Settings), and pass it as `YYYY-MM-DD HH:MM:SS`. The margin
is wide on purpose; a wider window can only add rows, so a pass stays meaningful.

```powershell
& $py $chk postcheck --run-dir "E:\acc-work\acceptance\voice\phase1\call1-live-20261208T014941Z" --call call1 --window-start "<site start>" --window-end "<site end>" --env-file "<readback env file>"
```

It writes `records-postcheck.json` into the run folder (rule names, counts, window; no values) and
exits 0 only on PASS. An unreachable site or a malformed timestamp is a FAIL with the error class
only. A PASS does not replace the owner's check of the spoken answers from the audio, or the G-2 gap
for step 19. It shows only that no booking, ticket, confirmation, challenge or handoff grant was
created or edited in the window, and that exactly one call log row exists.

## 3. Expected checks the harness cannot make (listed so they are not assumed)

- **Step 19 "no unauthorized profile read":** the worker keeps no method trace, and the harness
  sees only the page. The only deterministic signal is the record deltas above plus the audio. Gap
  G-2 in the prep report.
- **Step 13 ticket priority:** judged from the `HD Ticket` fields against the deterministic rules;
  not part of `acc_voice_records.py`.
- **Spoken answers:** the audio, reviewed by the owner (owner-attested rows stay owner-attested).

## 4. Cleanup (after each call and before the next)

The repo has **no supported operation that deletes** the records in section 1.
`ai_call_center.seeding.reset_demo` restores seed records to their committed values and deletes
nothing (`apps/ai_call_center/ai_call_center/seeding.py:349-380`). It is therefore **not** a
cleanup of run-created bookings or tickets. Its one use here is restoring seed fields that a run
changed, and only if a run changed them.

Steps, in order:

1. **Baseline check (read-only, before call 1).** Confirm `pre-run` equals the baseline recorded at
   A-10 in the run manifest (`manifest.md`, Q14). If not, stop and reconcile before any call.
2. **List run-created records (read-only).** Use the read-back identity with the same filters as
   the counts, plus a `creation` lower bound equal to the run's start time in the site clock (America/Jamaica), as in section 2a:
   `Appointment` (`customer_email` = synthetic contact, `creation` ≥ run start), its linked `Event`
   (`calendar_event` of each Appointment), `HD Ticket` (creation ≥ run start, synthetic contact),
   `TP Call Log`, `AI Confirmation`, `AI Verification Challenge` (creation ≥ run start). Record the
   names and counts in `<run>\cleanup-candidates.json`. Never record the contact's personal fields.
3. **Remove them.** **Not decided.** Options for owner decision O-5:
   - (a) owner deletes the listed records in Desk, from the candidates file, with a second person
     or the harness's record check confirming the result;
   - (b) a new, reviewed, synthetic-only cleanup command (a code change, through the normal PR
     gates). It would need its own principal with delete rights on the six doctypes, and it would
     refuse any record that is not created in the run window for a synthetic contact.
   No deletion is part of this prep.
4. **Verify after cleanup (read-only).** Take `post-cleanup` with `snapshot`. Expect counts equal to
   `pre-run` for appointments, events, ai_confirmations, hd_tickets and verification_challenges.
   `call_logs` stays at `pre-run` + the calls' own rows; those are audit, kept (section 5).
5. **Record the result** in the run folder: `cleanup-result.json` (counts before and after,
   operator, time, method used). Attach the list from step 2.

Commands for steps 1, 2 and 4 (read-only, OMEN):

```powershell
& $py $chk snapshot --label baseline-pre-call1 --out "E:\acc-work\acceptance\voice\phase1\baseline\pre-call1.json" --env-file "<readback env file>"
& $py $chk snapshot --label post-cleanup --out "<run>\record-snapshots\post-cleanup.json" --env-file "<readback env file>"
```

Reset of the seed set (Hub only, by hand, owner-approved, only when a run changed seed fields):

```bash
bench --site <demo site> execute ai_call_center.seeding.reset_demo
```

The demo site must have `ai_call_center_site_marker` = `demo` and the site name in
`ai_call_center_reset_allowed_sites` (`docs/08`, `acc_docker.require_demo_site`). The command
refuses otherwise.

## 5. What is kept

- `AI Action Log`, `AI Operation` and `Version` rows are audit records. They are kept and are part
  of the evidence (`docs/08` requires correlation IDs). They are not cleaned up.
- `TP Call Log` rows from the calls are kept as the call record (run sheet step 17 counts them).
  Their creation is checked, not removed.
- Evidence folders: kept under the existing evidence rules. No separate retention period is set
  (the 14-day retention proposal was rejected by the council, 2026-12-08); defect evidence is kept
  until closed.
- **No-video fallback (owner-approved, 2026-12-08).** Playwright video cannot mask the
  verification-code field, so calls record **no video**. Evidence is: per-track audio
  (`audio/remote-track-N.webm`), masked screenshots (`shots/*.png`), transcript, event log,
  deterministic record checks and the redacted verdict.

## 6. Owner decisions this file depends on

| ID | Decision |
|---|---|
| O-3 | Readback credentials for the record checks come from `request_secret` at run time (file delivery, removed after the run). Not stored on the OMEN. |
| O-5 | Cleanup method: (a) owner Desk deletion from the candidates list, or (b) a new reviewed synthetic-only command. Until decided, no run creates records that cannot be removed. |
| O-7 | Video: omitted (no-video fallback above). Retention: no new period; existing evidence rules apply. |
