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
6. `ACC_VOICE_RUN_ID` is set to one name for the run (1-140 characters: letters, digits, dot, underscore, hyphen). The
   harness refuses before any reservation without it. The same value is the Hub `--run-id` for the pre-run snapshot,
   the timeline and `check-call`; a snapshot or capture bound to another run fails.
7. Calls 2 and 3 use **no mid-call snapshot**. Their record and ordering checks run after hangup from the pre-run
   snapshot and the post-hangup timeline only (section 2.3).
8. **Site gate: the ingress serves the demo site (round 5; operator, before the first live call).** Every record check
   compares site **labels** (`ACC_SITE`, written into each snapshot). A matching label does not prove that
   `ACC_BASE_URL` reaches that site: the ingress-to-site mapping is operator-trusted (`scripts/acceptance/README.md`,
   "Endpoint trust"). Before the call, on the Hub, run the two reads below and record both values and the date in the run
   folder. Stop if they differ, or if the value also exists on another site behind the same host.
   - (a) Bench side: `bench --site <site> mariadb` with `SELECT name FROM tabCompany WHERE name = '<demo company>';`
     (one non-secret, site-unique name chosen for the demo site; it is not a credential).
   - (b) Ingress side: the read-back key, through `ACC_BASE_URL` only (no other host), reads the same Company name with
     `frappe.client.get_list` on `Company`, `fields=["name"]`, `filters` on that name.
   No script runs this gate and no Hub call is added for it. A pass here is a label-and-endpoint proof only as far as
   the operator's ingress is what it is documented to be.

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

Snapshots: `pre-run` (before the call reserves a slot; **required** in live mode, and the run aborts before
reservation and token minting if it does not pass) and `post-hangup` (after teardown, after a 5 s wait for the
worker's shutdown write). Call 1 keeps its own labels (`after-step2`). **Calls 2 and 3 take no mid-call
snapshot**: their rules read only `pre-run` and `post-hangup` (the timeline, with creation times).

| Call | Rule (from → to, metric, expected delta) |
|---|---|
| 1 | pre-run → after-step2: appointments 0, events 0, ai_confirmations 0, hd_tickets 0, handoff_grants 0 |
| 1 | after-step2 → post-hangup: appointments 0 |
| 1 | pre-run → post-hangup: call_logs +1 |
| 2 | pre-run → post-hangup: appointments +1, events +1 (step 10 committed exactly one; the Event is its calendar_event) |
| 2 | pre-run → post-hangup: hd_tickets ≥ 0 (the complaint may create or update; priority is judged from the ticket, not by this rule) |
| 2 | pre-run → post-hangup: call_logs +1, handoff_grants 0 |
| 2 | ordering proof (section 2.3): server anchor, consumed by the booking, no creation before the confirmation |
| 3 | pre-run → post-hangup: appointments 0, events 0, ai_confirmations 0, handoff_grants 0 (nothing created in the window, so nothing before step 19) |
| 3 | pre-run → post-hangup: call_logs +1 |
| 3 | ordering proof (section 2.3): markers in order, clock, run binding |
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

Pass means every rule holds and every snapshot exists. A missing snapshot is a FAIL. Calls 2 and 3 are checked
with `check-call` (section 2.3), which applies the count and attribution rules above to the pre-run snapshot and
the post-hangup timeline and runs the ordering proof in the same call. `check` covers call 1 only. It writes
`records-check.json` into the run folder.

Commands (run from the repository root; set the read-back env file and the snapshot program in the
shell, not in the repository):

```powershell
$py  = "<path to the worker venv python, stdlib only>"
$chk = ".\scripts\acceptance\acc_voice_records.py"
& $py $chk check --run-dir "<run folder>" --call call1 --expect "call_logs=AI-CALL-<session>"
& $py $chk check-call --run-dir "<run folder>" --call call2 --run-id "<ACC_VOICE_RUN_ID>" --expect "appointments=<APPT name>" --expect "events=<EV name>" --expect "call_logs=AI-CALL-<session>"
```

## 2.2 Hub run order (the read-back key never leaves the Hub)

The read-back identity and key exist only on the Hub (product host). Every record snapshot and record
check runs there. This machine receives the finished JSON files and nothing else. No record program is
run by the harness (ACC_RECORD_SNAPSHOT_PROGRAM is retired).

Single documented commands, run ON THE HUB from the repository root (`<hub env>` is the Hub-only
read-back env file; its values are never copied, printed or put in a chat):

```bash
# 1. Pre-run baseline, immediately before a call (the harness refuses it if older than 30 minutes). Bound to the run.
python3 scripts/acceptance/acc_voice_records.py snapshot --label pre-run --run-id "$RUN_ID" --out "$RUN/record-snapshots/pre-run.json" --env-file "<hub env>"

# 2. Post-hangup, after the harness run and its 5 s wait. Calls 2 and 3: `timeline` (creation times and links for the
#    ordering proof). Call 1 may use `snapshot` with its own label.
python3 scripts/acceptance/acc_voice_records.py timeline --label post-hangup --run-id "$RUN_ID" --out "$RUN/record-snapshots/post-hangup.json" --env-file "<hub env>"

# 3. Record checks and ordering proof for calls 2 and 3 (one command; no key needed for this step).
python3 scripts/acceptance/acc_voice_records.py check-call --run-dir "$RUN" --call call2 --run-id "$RUN_ID" --expect "appointments=<APPT>" --expect "events=<EV>" --expect "call_logs=AI-CALL-<session>"
```

`$RUN_ID` is the `ACC_VOICE_RUN_ID` the harness was started with. Call 1 uses `check --call call1` (section 2).
Calls 2 and 3 also need the two `series-snapshot` files (section 2.4): run each one right after its record snapshot.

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

The mid-call snapshots for calls 2 and 3 cannot run on the operator machine (the read-back key stays on the Hub)
and are not used. They are replaced by one post-call Hub check, `check-call`, which combines the ordering proof with
the record count and attribution rules of section 2. Full rules and limits: harness README, "Ordering proof".

Run order for a call 2 or 3 run (`$RUN_ID` = `ACC_VOICE_RUN_ID`):

1. Before the call: `snapshot --label pre-run --run-id $RUN_ID` on the Hub (step 1 above), then `series-snapshot --label pre-run` (section 2.4). Start the harness with
   `ACC_VOICE_RUN_ID` set. It writes `ordering-capture.json` into the bundle: the two raw clock samples (send and
   receive times and the Date header), and the step markers (run start, yes, Confirm click, step 13 or 19, hangup,
   run end).
2. After the harness: copy the bundle to the Hub. `timeline --label post-hangup --run-id $RUN_ID` (step 2 above), then `series-snapshot --label post-hangup` (section 2.4).
3. On the Hub: `check-call --run-dir "$RUN" --call call2|call3 --run-id $RUN_ID --expect ...`. It writes
   `records-ordering.json` and `records-check-call.json`. Only status PASS counts (exit 0; exit 4 means PASS without an
   attributed name and does not count).
4. Keep both JSON reports, `ordering-capture.json` and both snapshots in the bundle.

What the ordering proof checks (`acc_voice_records.py`, `evaluate_ordering`):

- The capture is live (not a dry run), its scenario is the call being checked, and the capture, the pre-run snapshot and
  the post-hangup timeline all carry `$RUN_ID`.
- Markers occur in order (strictly increasing): run start, yes, Confirm click, step 13 (call 2); run start, step 19,
  hangup, run end (call 3).
- The site clock offset is recomputed from the raw Date headers, not from the harness's own numbers. A missing or
  unparseable Date header fails; a round trip above 1 s fails; a start-to-end drift above 3 s fails. The comparison band
  is max(3 s, worst uncertainty + drift), and no sample is averaged to narrow it. A harness-against-server comparison
  inside the band is INCONCLUSIVE, and that counts as FAIL.
- Call 2: exactly one AI Confirmation confirmed or consumed in the window, with `confirmed_at` set, is the server anchor.
  There is **no harness-clock fallback** (round 4): no anchor, or an unstamped confirmed or consumed row in the window,
  FAILS the call. The anchor is consumed by an AI Operation of the same session that targets this Appointment. The
  yes-to-click gap is at least 9 s. The anchor is more than the band after the spoken yes, and not before the Confirm
  click beyond the band. consumed_at is not after the Appointment creation. Exactly one Appointment, one Event (linked)
  and one TP Call Log are created in the window.
- Call 3: nothing in Appointment, Event, AI Confirmation or AI Handoff Grant is created in the window; exactly one TP
  Call Log is created.
- Call 2, unstamped rows (round 5): an AI Confirmation with no `confirmed_at` that is confirmed or consumed (or has a
  `consumed_at`) and whose creation, `consumed_at` or modification falls in the window FAILS the call, even beside a valid
  anchor. An older row consumed inside the window is therefore named, not ignored.
- The rows new since the pre-run snapshot are exactly the rows created in the window (names compared, not only counts).
  No Deleted Document for a counted doctype is in the window. Malformed creation or confirmation times fail.
- The pre-run snapshot is not after the run started, and the post-hangup timeline is not before the hangup (beyond the
  band). The ordering window runs from the run start less the band to the end of the timeline. The series counter
  queries are checked against that window in milliseconds (section 2.4). All four snapshots carry one site **label**
  (a label match, not an endpoint check: pre-call gate 8).

Before any live call, the checker and the capture are dry-run without a site:
`python scripts/acceptance/acc_voice_records.py ordering-dry-run --out <folder>` (63 cases: 40 for call 2 and 23 for call 3; each case runs the real
`check-call` command and must match its expected status and exit code) and
`node ordering-dry-run.mjs scenarios\call2.yaml` (harness capture, no browser).

Still required before a live call 2 or 3 (not solved by the checker; listed so they are not assumed):

- **L4, Hub clock.** The Hub must verify that `ACC_SITE_CLOCK_URL`'s Date header reflects the Hub clock, not an edge
  proxy's, before the live calls.
- **Permanent delete without a tombstone (X-10 item 6). Partly closed, NOT closed.** The counter check in section 2.4
  catches an Appointment delete, a non-last `delete_doc` delete of an HD Ticket or Event, and a raw-SQL delete.
  **Residual, not closed:** (i) a `delete_doc` permanent delete of the NEWEST HD Ticket or Event during the window rewinds
  its counter (Frappe reverts it), writes no Deleted Document row and so PASSES the counter check (section 2.4, residual;
  pinned by a test). The mitigation is that AI principals hold no delete permission (a claim to verify; a human delete in
  the window is not covered). **Accepting this residual is an explicit OWNER decision.** Before it is accepted, two things
  must be done: (1) verify at runtime, on the Hub, the effective delete permissions of every AI principal (the source
  reading is not enough), and (2) account for any human delete in the window of the run. (ii) Hash, field and autoincrement doctypes (AI Confirmation, AI Handoff Grant, AI
  Verification Challenge, TP Call Log) have no counter; a permanent delete of one is caught only by a Deleted Document row.
- **Deleted Document read permission.** Reading Deleted Document needs the read-back user's read permission on that
  doctype (SEC-02d). Without it the check fails closed.

## 2.4 Series-backed counters (X-10 item 6): permanent deletes leave a gap

A record named from a series gets its number from a counter row in `tabSeries`. The counter moves when a number is
taken, not when a row exists. So a record created in the call window and then deleted permanently (no Deleted Document
row) still moves its counter. The check compares the counter movement with the names that survive in the window.

**Source (pinned Frappe 16.56.0, `frappe/__init__.py`).** `frappe/model/naming.py`: `parse_naming_series` (lines
326-407) takes the text before a `#` part as the counter key, and `getseries` (408-423) reads and increments
`tabSeries`. `_format_autoname` (588-600) parses each `{...}` on its own. `NamingSeries.generate_next_name` (80-84)
parses a dotted series in one pass.

| Doctype (counted) | Autoname (source file) | Counter key (`tabSeries.name`) | Series-backed | Permanent delete detected by |
|---|---|---|---|---|
| Appointment | `format:APMT-{customer_name}-{####}` (erpnext `crm/doctype/appointment/appointment.json`) | `""` (the `{####}` part is parsed alone) | yes | series check |
| HD Ticket | `.####` (helpdesk `hd_ticket.json`) | `""`, **shared** with Appointment | yes | series check, except the newest one deleted by `delete_doc` (residual) |
| Event | `EV.#####` (frappe `desk/doctype/event/event.json`) | `"EV"` | yes | series check, except the newest one deleted by `delete_doc` (residual) |
| TP Call Log | `field:id` (telephony `tp_call_log.json`); name `AI-CALL-<session>` | none | no | Deleted Document only (residual) |
| AI Confirmation, AI Handoff Grant, AI Verification Challenge | `hash` (`apps/ai_call_center/.../doctype/*.json`) | none | no | Deleted Document only (residual) |

**Discrepancy to confirm on the Hub.** The comment in `apps/ai_call_center/ai_call_center/tests/test_book03_capacity.py`
(line 580) names the Appointment counters `APMT-BOOK03 ...` rows. The pinned source says the key is `""`. The check
does not depend on either reading being right: it fails closed (see "What fails"). The first Hub `series-snapshot`
shows which rows exist. If a created Appointment does not match its `""` row, stop and report; do not run a live call.

### What the check does

`series-snapshot` (Hub, read-only) runs the fixed statement
`SELECT name, current FROM tabSeries WHERE name IN ('', 'EV');` through `bench --site <site> mariadb --batch
--skip-column-names` on stdin. There is no user SQL, no write, and no read-back key: the bench site's own database login
is used. Output is never printed; a failure prints the error class only and writes no file. The file carries
`label`, `run_id` (`ACC_VOICE_RUN_ID`), `site`, `keys`, `series` (key to current value), and `query_started_at` and
`query_finished_at` (UTC, **milliseconds**): the start and finish of the counter query itself (round 5). The window
check uses these two times, not a whole-second stamp.

`check-call` (calls 2 and 3) now REQUIRES `record-snapshots/series-pre-run.json` and
`record-snapshots/series-post-hangup.json`. For each key, `post current - pre current` must equal the number of names
the key numbers that are new between the pre-run snapshot and the post-hangup timeline. Missing, unreadable, unbound
or malformed files FAIL. A created name that does not match its doctype's series pattern FAILS.

| Rule (in `records-check-call.json`, key `series`) | Fails when |
|---|---|
| series pre-run and post-hangup: present, bound to `ACC_VOICE_RUN_ID`, well formed | a file is missing (`file missing or unreadable`), its run id differs, or its counters are malformed |
| series snapshots within 300 s of the pre-run snapshot and the timeline; pre-run query finishes before post-hangup query starts | a file was taken earlier or later than its pair allows |
| series window (milliseconds, round 5): the pre-run counter query **finishes** at or before the window start (run start less the band); the post-hangup counter query **starts** at or after the window end (the timeline's `taken_at`) | a counter read 2 s after the window start, or 2 s before the window end, or after the hangup but before the timeline end. This is what the 300 s rule cannot see. No tolerance is added beyond the band already in the window start. |
| site label match (round 5; a label check, not an endpoint check): both counter files, and both record snapshots, carry the same site label (`ACC_SITE`) | the labels differ, or a record snapshot has no site label (retake snapshots made before this change). It does not prove that `ACC_BASE_URL` serves the site: pre-call gate 8. |
| created names follow the series pattern (Appointment `APMT-<name>-####`, HD Ticket digits, Event `EV#####`) | a name the counter could not have produced |
| `counter ''` (Appointment, HD Ticket): delta equals the names it numbers | any gap (a number taken and not kept) or an unexplained number |
| `counter 'EV'` (Event): delta equals the names it numbers | any gap |

A gap in the window therefore FAILS the call with the counter rule, and nothing else is needed to see it. The record
snapshots (`pre-run.json`, `post-hangup.json`) now carry `site` (`ACC_SITE`). A snapshot taken before this change has no
site and the check fails closed: retake the pre-run snapshot and the timeline. `--site` in `series-snapshot` must equal
`ACC_SITE` in the read-back env file, or the check FAILS.

### Hub commands (read-only; run ON THE HUB from the repository root)

`$RUN_ID` is `ACC_VOICE_RUN_ID`, `$RUN` the run folder on the Hub, `<site>` the bench site (`acc-demo`), and
`<bench dir>` the bench folder. Run each series snapshot right after its record snapshot in section 2.2:

```bash
# A. Pre-run, immediately before the call (after `snapshot --label pre-run`, within 30 minutes of the call).
python3 scripts/acceptance/acc_voice_records.py series-snapshot --label pre-run --run-id "$RUN_ID" --site <site> --bench-dir "<bench dir>" --out "$RUN/record-snapshots/series-pre-run.json"

# B. Post-hangup, right after `timeline --label post-hangup` (after the harness run and its 5 s wait).
python3 scripts/acceptance/acc_voice_records.py series-snapshot --label post-hangup --run-id "$RUN_ID" --site <site> --bench-dir "<bench dir>" --out "$RUN/record-snapshots/series-post-hangup.json"

# C. Unchanged: the call 2 or 3 check now also reads both series files.
python3 scripts/acceptance/acc_voice_records.py check-call --run-dir "$RUN" --call call2 --run-id "$RUN_ID" --expect "appointments=<APPT>" --expect "events=<EV>" --expect "call_logs=AI-CALL-<session>"
```

`--expect` names may now carry the customer name with a space (`APMT-Alex Rivera-0001`). Before this change the
name pattern refused such names (exit 2), so a live call 2 with that persona could not be checked.

Keep both series files in the bundle beside `records-check-call.json`. Only `check-call` status PASS (exit 0) counts.

### Dry run (no site, no network)

`python scripts/acceptance/acc_voice_records.py ordering-dry-run --out <folder>` runs 56 synthetic cases through
`check-call --dry-run`: 40 for call 2 and 23 for call 3. The pass case of each call must PASS; every other case must
FAIL with exit 1. Ten series cases run for each call: `series-gap` adds one to the `''` counter (a number taken, no
row) and FAILS on that counter rule alone; `series-missing` removes both series files and FAILS on `file missing or
unreadable`; `series-stale` moves the post-hangup file 600 s away from the timeline; `series-run-id-mismatch` binds the
files to another run; `series-pre-late` finishes the pre-run counter query one second before the hangup (passes the 300 s
pairing, FAILS the window rule); `series-post-early` starts the post-hangup counter query 20 s before the hangup (FAILS
the window rule); `series-other-site` names another site in the post-hangup file (FAILS the site label match);
`series-pre-plus-2s` finishes the pre-run counter query 2 s AFTER the window start (FAILS, the unsafe direction);
`series-post-minus-2s` starts the post-hangup counter query 2 s BEFORE the window end (FAILS);
`series-post-between` starts it after the hangup but before the timeline end (FAILS). Call 2 cases pin the anchor:
`anchor-missing` (no AI Confirmation) and `anchor-unstamped` (consumed, no `confirmed_at`) both FAIL, with no click
fallback; `anchor-older-unstamped-consumed` adds an older row, consumed inside the window with no `confirmed_at`, beside a
valid anchor, and FAILS (round 5).

Tests: `tests/test_acceptance_voice_ordering.py` (run it with the repository's `uv run pytest`, or with the venv
`python -m pytest tests/test_acceptance_voice_ordering.py`) covers the same fixtures, a created name outside its series
pattern, the strict parser for `tabSeries` rows, the read-only SQL, a fail-closed `series-snapshot` with no file, the
window rules to the millisecond, the site label match, the fail-closed window parser, and the residual below (a PASS,
pinned on purpose).

### Residual, stated

- Hash, field and autoincrement doctypes (AI Confirmation, AI Handoff Grant, AI Verification Challenge, TP Call Log)
  have no counter. A permanent delete of one of them is caught only by a Deleted Document row. Their creation is still
  checked, and a missing Deleted Document read permission still fails closed (below).
- A counter shared across doctypes (`''`: Appointment and HD Ticket) is checked as one sum. A gap in one of them
  is visible; which of the two left it is not, and the name lists identify it.
- If the Hub shows a different key than the source reading, the sums disagree and the check FAILS. That is the
  intended failure mode. Fixing the key is a code change through review, not a runbook edit.
- **Newest HD Ticket or Event, permanent `delete_doc` (round 4, KNOWN RESIDUAL, NOT CLOSED).** Frappe's `delete_doc`
  calls `update_naming_series` -> `revert_series_if_last` even when `delete_permanently` is set
  (`frappe/model/delete_doc.py:195`, `:250-256`; `frappe/model/naming.py:426-478`). When the deleted name is the last
  one issued for its key, the counter goes back. The window then shows no movement and no Deleted Document row is
  written, so the check PASSES although a record was created and deleted in the window. It is pinned by
  `test_residual_newest_hd_ticket_deleted_by_delete_doc_passes_series`: a PASS, not a guarantee. The check still catches
  a non-last `delete_doc` delete (the counter stays moved), a raw-SQL delete (no `update_naming_series`), and an
  Appointment delete (its `format:` autoname is never reverted). **Mitigation (a claim to verify):** AI principals hold
  no delete right: `docs/12_IMPLEMENTATION_CONTRACT_DETAILS.md` section 2 (the `has_permission` hook denies AI principals
  every permission type), `scripts/acceptance/README.md` ("Records these scripts leave behind"), and
  `scripts/acceptance/acc_outage.py` (AI principals cannot delete tickets). **Not covered:** a staff or Administrator
  permanent delete of the newest HD Ticket or Event during a call window. Whether to close that case is not decided here.
- **Other doctypes that number from `""`.** A failure on the `''` counter can come from another doctype that numbers from
  `""` by the same parsing rule as Appointment, for example Auto Repeat (`format:AUT-AR-{#####}`) or Automation Flow
  (`format:AUTO-{#####}`). The check fails closed. Before diagnosing an Appointment or HD Ticket gap, check the `tabSeries`
  rows and the creations of those doctypes in the window.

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
