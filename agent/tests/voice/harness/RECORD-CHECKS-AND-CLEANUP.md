# Phase 1: record checks and fixture cleanup (acc-demo)

Scope: what calls 1–3 can create on the demo site, the deterministic checks that decide record
outcomes, and the cleanup steps. Nothing here has been run. The checks run from the operator's
workstation with the read-back identity; cleanup runs on the Hub, by hand, after owner approval.

Synthetic data only. The demo site is `acc-demo` on the product host (ValKhana Hub).

Paths in this file are placeholders. Use the repository-relative script path and the run folders
you choose; no workstation path is built into any tool (see README, "Live inputs").

## Pre-call checklist (operator; read first)

1. **The worker log is APPEND-ONLY for the whole run:** never rewritten, rotated, truncated or replaced while a
   call runs; a new file for every run (README, "Pre-call checklist"). A same-file rewrite that keeps the
   bytes already read is a documented limit: this rule is the control, not the watcher alone.
2. The ledger is the one existing file; no `.lock` and no `.halt`.
3. The Hub pre-run snapshot is taken within 30 minutes of the call (section 2.2, step 1).
4. `ACC_SITE_CLOCK_URL` is set (ordering proof, section 2.3). The run refuses before any reservation without it.
5. For calls 2 and 3 the post-hangup file is the `timeline` (section 2.2, step 2), not `snapshot`.

## 1. What the calls can create

| Record | Created by | Call |
|---|---|---|
| `Appointment` + linked `Event` | `booking.book` after the page's Confirm (run sheet step 10) | 2 |
| `AI Confirmation` | proposal / confirmation (state may change at proposal, before the click) | 2 |
| `AI Verification Challenge` | verification (run sheet steps 6–7) | 2 |
| `HD Ticket` (complaint) | `ticket.create_ticket` (step 13) | 2 |
| `TP Call Log` (`AI-CALL-<session_id>`) | `calls.log_call` at worker shutdown, one per call | 1, 2, 3 |
| `AI Handoff Grant` | staff handoff only | none in Phase 1 |
| `AI Operation`, `AI Action Log` | audit rows written by the server | all (kept, see section 5) |

## 2. Deterministic record checks

Implemented in `scripts/acceptance/acc_voice_records.py` (read-only; read-back identity only).
Counts and record names come from `frappe.client.get_count` and `frappe.client.get_list` through
`AcceptanceClient`. Every record query is preceded by `frappe.auth.get_logged_user`: the read-back
key must authenticate as `ACC_READBACK_USER` (default `acc.readback@example.test`) and must not
authenticate as `ACC_RECEPTIONIST_USER` (required). Otherwise the tool exits 1 and writes no file.

Snapshots, in order: `pre-run` (before the call reserves a slot; **required** in live mode, and the
run aborts before reservation and token minting if it does not pass), the call's own labels
(`after-step2`, `after-step9-before-confirm`, `after-step13`, `after-step19`), and `post-hangup`
(after teardown, after a 5 s wait for the worker's shutdown write).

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
| all | contact-scoped appointment count ≤ total appointment count; every name list has the same length as its count |

### 2.1 Attribution: what a pass means

A positive rule (+1) only says that *one* row of that type appeared. The snapshots also hold the
record **names**, so the created name is known. Exit codes:

| Exit | Status | Meaning |
|---|---|---|
| 0 | `PASS` | every rule holds and every positive rule's created name matches the `--expect METRIC=NAME` given for it |
| 4 | `PASS-UNATTRIBUTED` | every rule holds, but a positive rule had no expected name, so the pass does not identify the record. Only `PASS` is an attributed pass. |
| 1 | `FAIL` | a rule failed, a snapshot is missing, names disagree with counts, or a created name differs from the expected one |
| 2 | usage | an unknown metric, or an `--expect` for a metric with no positive rule |

A zero-creation rule (delta 0) also compares the **name sets** of its two snapshots. A record that
is replaced by another one with the same count therefore fails. A snapshot without a complete name
list (or with a name list whose length differs from its count) fails with a fixed reason.

**Session lookup (read-only, `resolve-session`).** This is the source of every positive `--expect`
name and of the cleanup list. Starting point: the LiveKit room name, which the harness logs in
`events.jsonl` as the `token_claims` event (`room`).

1. `AI Session` with `external_session_ref` equal to the room name. The worker sets this (agent.py,
   `external_ref`; names up to 140 characters are used unchanged). Exactly one must match.
2. `AI Operation` rows with `session_id` equal to that session's name. Each row gives
   `target_doctype` and `target_name`: the record the operation wrote (for example the `Appointment`
   of the booking). The `Event` is the `calendar_event` of that Appointment, read in Desk.
3. `TP Call Log` is `AI-CALL-<session>`, using the session name from step 1.

```powershell
& $py $chk resolve-session --room "<room from events.jsonl>" --out "<run folder>\session-lookup.json" --env-file "<readback env file>"
```

A failed `resolve-session` lookup (no matching session, or an error) also means the call goes to owner review, not auto-pass. A fallback or substitute method does not lift this owner-review requirement.

**Read-back permission.** The read-back role is not verified for `AI Session` or `AI Operation` on
the live site. This change could not query the site. Code evidence: `acc_e2e15.py` already reads
`AI Session` with the read-back credential. If `resolve-session` fails with an error class of
`RuntimeError` or `ValueError` (for example a permission refusal from the site), no permission is
added. Use the existing in-process read-only admin count method instead, and record that choice in
the run folder.

The expected names must come from the **session lookup** in section 2.1, not from snapshot diffs.
Each `TP Call Log` is named `AI-CALL-<session_id>`, where `<session_id>` is the `AI Session` name, so
`--expect call_logs=AI-CALL-<session>` uses the session that the lookup returned. Positive
`--expect` names for call 2 (`appointments`, `events`, `call_logs`) come from that lookup too.

Pass means every rule holds and every snapshot exists. A missing snapshot is a FAIL. The check
writes `records-check.json` into the run folder.

Commands (run from the repository root; set the read-back env file and the snapshot program in the
shell, not in the repository):

```powershell
$py  = "<path to the worker venv python, stdlib only>"
$chk = ".\scripts\acceptance\acc_voice_records.py"
& $py $chk check --run-dir "<run folder>" --call call2 --expect "appointments=<APPT name>" --expect "events=<EV name>" --expect "call_logs=AI-CALL-<session>"
```

## 2.2 Hub run order (the read-back key never leaves the Hub)

The read-back identity and key exist only on the Hub (product host). Every record snapshot and record
check runs there. This machine receives the finished JSON files and nothing else. No record program is
run by the harness (ACC_RECORD_SNAPSHOT_PROGRAM is retired).

Single documented commands, run ON THE HUB from the repository root (`<hub env>` is the Hub-only
read-back env file; its values are never copied, printed or put in a chat):

```bash
# 1. Pre-run baseline, immediately before a call (the harness refuses it if older than 30 minutes).
python3 scripts/acceptance/acc_voice_records.py snapshot --label pre-run --out "$RUN/record-snapshots/pre-run.json" --env-file "<hub env>"

# 2. Post-hangup, after the harness run and its 5 s wait. Calls 2 and 3: use `timeline` (creation times for
#    the ordering proof, section 2.3; same counts and names). Call 1 keeps `snapshot`.
python3 scripts/acceptance/acc_voice_records.py timeline --label post-hangup --out "$RUN/record-snapshots/post-hangup.json" --env-file "<hub env>"

# 3. Record checks for the call (attributed names from resolve-session).
python3 scripts/acceptance/acc_voice_records.py check --run-dir "$RUN" --call call2 --expect "appointments=<APPT>" --expect "events=<EV>" --expect "call_logs=AI-CALL-<session>"
```

`$RUN` is the run folder copied to the Hub (its `record-snapshots/` holds `pre-run.json`).
Only `pre-run.json` travels back to the operator machine before the call, as the file that
`ACC_VOICE_PRERUN_SNAPSHOT` names. Its counts and names are not secret; the read-back key is.

The read-back env file keeps the names used by the check (`ACC_READBACK_USER`, `ACC_RECEPTIONIST_USER`) and
the key pair; neither is printed.

The `--env-file` must hold `ACC_BASE_URL`, `ACC_SITE`, `ACC_READBACK_KEY`, `ACC_READBACK_SECRET`,
plus `ACC_READBACK_USER` and `ACC_RECEPTIONIST_USER` (names of the two Frappe users; no secret
values). The read-back key stays on the Hub (orchestrator decision, 2026-12-08: it does not move to the operator
machine). Any Hub-side delivery follows owner decision O-3: never stored in the repository or the chat.

### 2a. Post-hoc check for call 1 (no pre-run snapshot)

Call 1 ran with `ACC_RECORD_SNAPSHOT_PROGRAM` unset, so it has no `pre-run` snapshot and the rules
above cannot run for it. Rather than repeat the call (cap of 3 calls, 1 used), ask the site what
was **created or edited inside the call window**. The mode is `postcheck` in the same script. It is
read-only and uses the read-back identity only.

| Rule | Expected |
|---|---|
| `creation` in window, for `Appointment`, `Event`, `AI Confirmation`, `AI Verification Challenge`, `HD Ticket`, `AI Handoff Grant` | 0 each |
| `creation` in window, `TP Call Log` | exactly 1, and its name equals `--expect-call-log` when given |
| `modified` in window but `creation` before it, for `Appointment`, `Event`, `HD Ticket`, `AI Handoff Grant` | 0 each (no edit to a pre-existing row) |

**Window.** Give the window in UTC, ISO-8601 with a `Z` suffix. The tool converts it to the site
clock (`America/Jamaica`, which Frappe uses for `creation` and `modified`) itself. Naive times, other
offsets and impossible dates are refused before any site call. Example from the call 1 reservation:
`2026-12-08T01:49:41Z` is `2026-12-07 20:49:41` on the site clock, so the window is a margin of about
10 minutes around that time. The run lasted about 37 s; use the reservation time in
`call-counter.json` (`reserved_at`, UTC) minus a margin as the start and the end of `events.jsonl` plus
a margin as the end. A wider window can only add rows, so a pass stays meaningful but less
attributable: pass the expected name whenever you have it.

```powershell
& $py $chk postcheck --run-dir "<run folder>" --call call1 --window-start 2026-12-08T01:44:00Z --window-end 2026-12-08T01:56:00Z --expect-call-log AI-CALL-<session> --env-file "<readback env file>"
```

It writes `records-postcheck.json` into the run folder (rule names, counts, the window in UTC and
site clock, the created `TP Call Log` name; no contact values) and exits 0 only on `PASS`. Without
`--expect-call-log` the status is `PASS-UNATTRIBUTED` and the exit code is 4. An unreachable site, an
identity mismatch or a malformed timestamp is a FAIL with the error class only. A pass does not
replace the owner's check of the spoken answers from the audio, or the G-2 gap for step 19. It shows
only that no booking, ticket, confirmation, challenge or handoff grant was created or edited in the
window, and that exactly one call log row exists.

## 2.3 Ordering proof for calls 2 and 3 (council X-10, option a)

The mid-call snapshots for calls 2 and 3 cannot run on the operator machine (the read-back key stays on the Hub).
They are replaced by a post-call ordering proof. Full rules and limits: harness README, "Ordering proof".

Run order for a call 2 or 3 run:

1. Before the call: pre-run snapshot on the Hub (step 1 above). Start the harness. It writes
   `ordering-capture.json` into the bundle (clock start and end samples; step timestamps).
2. After the harness: copy the bundle to the Hub. `timeline --label post-hangup` (step 2 above).
3. Run the proof, which needs no key, on any machine with the folder:
   `python scripts/acceptance/acc_voice_records.py ordering --run-dir "$RUN" --call call2`
   (or `call3`). It writes `records-ordering.json`. Only PASS counts.
4. Keep `records-ordering.json`, `ordering-capture.json`, both snapshots and `records-check.json` in the bundle.

Before any live call, the checker and the capture are dry-run without a site:
`python scripts/acceptance/acc_voice_records.py ordering-dry-run --out <folder>` (20 cases, each must match
its expected status) and `node ordering-dry-run.mjs scenarios\call2.yaml` (harness capture, no browser).

Consequences to keep in view: a PASS needs the server anchor (`AI Confirmation.confirmed_at`), because a
booking written inside the Confirm request is within the tolerance band of the click; without it the proof
is INCONCLUSIVE and counts as FAIL. Reading Deleted Document needs the read-back user's read permission on
that doctype (SEC-02d).

## 3. Expected checks the harness cannot make (listed so they are not assumed)

- **Step 19 "no unauthorized profile read":** the worker keeps no method trace, and the harness
  sees only the page. The only deterministic signal is the record deltas above plus the audio. Gap
  G-2 in the prep report.
- **Step 13 ticket priority:** judged from the `HD Ticket` fields against the deterministic rules;
  not part of `acc_voice_records.py`.
- **Spoken answers:** the audio, reviewed by the owner (owner-attested rows stay owner-attested).

## 4. Cleanup (after each call and before the next)

The repo has **no supported operation that deletes** the records in section 1. This runbook does
not use the seed reset: `ai_call_center.seeding.reset_demo` restores seed records and deletes
nothing, so it is not a cleanup of run-created bookings or tickets and is not part of this
procedure.

Steps, in order:

1. **Baseline (read-only, before call 1).** The `pre-run` snapshot must PASS the identity gate and
   match the baseline recorded for the run in the run manifest (Q14). The harness reads that baseline
   from `ACC_VOICE_BASELINE` (an absolute path to the Q14 snapshot JSON, `counts` and `names`) and
   refuses to reserve a call if any required count differs. If the snapshot does not match, stop and
   reconcile before any call.
2. **List candidates (read-only).** A record is a candidate only if **all** of these hold:
   - its exact name appears in the **snapshot diff** for this run (names in `post-hangup` or the last
     step snapshot that are not in `pre-run`), for `Appointment`, `Event`, `HD Ticket`,
     `AI Confirmation` and `AI Verification Challenge`;
   - the **session lookup** (section 2.1, `resolve-session`) ties it to this run: its `AI Operation`
     rows name it as `target_name` (with the matching `target_doctype`). The lookup starts from the
     room name in `events.jsonl`, not from any ID that the log holds. A booking's AI Operation targets
     the **Appointment**, not the Event, so an **Event** is attributed through its Appointment: it
     qualifies only when it is the `calendar_event` of an Appointment that is itself attributed (an
     `AI Operation` target of this session, reported as `calendar_event` by `resolve-session`). The
     Event must also appear in the snapshot diff, and sit inside the window below. If
     `resolve-session` cannot read the Appointment's `calendar_event`, that Event is not a candidate
     and the run is left for owner review (no guessing from timing);
   - its `creation` lies **inside the run window at both ends**: at or after the run start and before
     the run end, both in the site clock, as in section 2a. An open-ended lower bound is not enough.

   Write the names and counts to `<run folder>\cleanup-candidates.json`. Never record the contact's
   personal fields.
   **Correction:** `events.jsonl` does **not** hold AI Session or AI Operation IDs. Its only
   attribution key is the LiveKit room name (the `token_claims` event). The earlier wording that
   said the run's evidence named those IDs was wrong.
3. **TP Call Logs are not candidates.** `TP Call Log` rows (`AI-CALL-<session>`) are the call record
   and are explicitly **retained** (section 5). They never appear in the cleanup list.
4. **Remove the candidates.** **Not decided.** Options for owner decision O-5:
   - (a) owner deletes the listed records in Desk, from the candidates file, with a second person
     or the harness's record check confirming the result;
   - (b) a new, reviewed, synthetic-only cleanup command (a code change, through the normal PR
     gates). It would need its own principal with delete rights on the five doctypes, and it would
     refuse any record whose name is not in the candidates file for the run window.
   No deletion is part of this prep.
5. **Verify after cleanup (read-only).** Take `post-cleanup` with `snapshot`. Expect the names of
   appointments, events, ai_confirmations, hd_tickets and verification challenges to equal the
   `pre-run` names, and their counts to equal `pre-run` counts. `call_logs` stays at `pre-run` plus the
   calls' own rows.
6. **Record the result** in the run folder: `cleanup-result.json` (names and counts before and after,
   operator, time, method used). Attach the candidates file from step 2.

Commands for steps 1 and 5 (read-only):

```powershell
& $py $chk snapshot --label baseline-pre-call1 --out "<baseline folder>\pre-call1.json" --env-file "<readback env file>"
& $py $chk snapshot --label post-cleanup --out "<run folder>\record-snapshots\post-cleanup.json" --env-file "<readback env file>"
```

## 5. What is kept

- `AI Action Log`, `AI Operation` and `Version` rows are audit records. They are kept and are part
  of the evidence (`docs/08` requires correlation IDs). They are not cleaned up.
- **`TP Call Log` rows from the calls are kept**, always, as the call record (run sheet step 17
  counts them). Their creation is checked, not removed, and they are never deletion candidates.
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
| O-3 | Readback credentials for the record checks come from `request_secret` at run time (file delivery, removed after the run). Not stored on the workstation. |
| O-5 | Cleanup method: (a) owner Desk deletion from the candidates list, or (b) a new reviewed synthetic-only command. Until decided, no run creates records that cannot be removed. |
| O-7 | Video: omitted (no-video fallback above). Retention: no new period; existing evidence rules apply. |

## Known limit: record listing cap

The snapshot lists the names of every counted record type through `acc_client.list_names`, which refuses
when a type reaches 1000 rows. On a long-lived site, Event or TP Call Log will eventually pass that
size and every live call will then stop before a slot is reserved. This fails closed (no call is spent),
but it blocks testing: if it happens, narrow the snapshot to the run window instead of raising the cap
blindly, and record the change.
