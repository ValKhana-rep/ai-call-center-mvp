# Expected records for AH-01..AH-08 (contract `acc-receptionist/1`)

Machine-readable form: [expected-records.json](expected-records.json). Check: `node docs/receptionist/contracts/tools/check-expected-records.mjs`, which ties each scenario to a call-state vector (`AH-A`, `AH-05`..`AH-08` in [call-state.vectors.json](call-state.vectors.json)) and to [events.md](events.md). If this page and the JSON differ, the JSON wins.

Sources: Council round 3 rulings C1, C2, C3, C4, C5 and the owner rulings of 2026-12-18 (O2 no CRM Lead, O6 USD, O7 transcripts); requirements addenda A-4, A-5, A-6; BUSINESS-ACCEPTANCE-PLAN §2.5 and §4.2; TESTING-PLAN-v2 §3.7 (scenario pass rules). Consumed by S1-7, S1-9, S1-10, S3-1, S3-2, S3-6, S3-7, S3-11, S2-8 and S2-9.

## 1. Routing and the stored category (C1)

**One routing target.** Every ticket the AI creates or escalates, every live transfer and every callback goes to the HD Team **Front Desk**. `ticket_rules.route()` returns `Front Desk` for every category and every rule. `Billing`, `Clinical Escalations` and `Privacy Review` stay as native teams (no rename, no deletion) but are **never** routing targets: `route()` never returns them, and `ticket.assign_ticket` refuses them (`policy_refused`, `team_not_routable`). The repository-level routing baseline asserts `team == "Front Desk"` for every case (S3-2).

**The stored category is the native field `HD Ticket.ticket_type`** (a Link to the native `HD Ticket Type` DocType). No new custom field is added. Reasons: the field is native, shown in the Helpdesk agent UI and Desk, filterable in list and report views, already read by the AI Team Queue report and the Flow transport (`ticket_type` is in both column lists), and usable by native SLA and assignment conditions. A custom field would add a protected surface to every A-7 list (Flow result fields, Insights, n8n deny list, S3-4 matrix) for no gain. Staff may correct the type later (native behaviour); the **original** category stays in the immutable audit: the creating operation's `AI Action Log` row (reached through the ticket's immutable `ai_operation`) records `allowed_diff.rules = [<rules version>, "category:<tool category>", ...]`.

| Tool `category` (agent argument) | Stored `ticket_type` | New `HD Ticket Type` record | Priority, `ticket.create_ticket` | Priority, `ticket.escalate` |
|---|---|---|---|---|
| `faq` | `Question` | no (Helpdesk default) | Low | High |
| `booking` (room stay, dining, spa questions) | `Booking` | yes | Medium | High |
| `billing_complaint` (any complaint) | `Complaint` | yes | Medium | High |
| `ambiguous` | `Unspecified` | no (Helpdesk default) | Medium | High |
| `sensitive` (or a `SENSITIVE_TERMS` match) | `Privacy` | yes | High | High |
| any category with a `CRITICAL_TERMS` match | `Safety` | yes | Urgent | Urgent |

- **Safety flag.** The `CRITICAL_TERMS` flag is stored as `ticket_type = "Safety"` **together with** `priority = "Urgent"`. Only the critical rule sets either value, so the pair is the flag; its audit copy is the rule id `critical_terms` in the same `allowed_diff.rules`. S3-2 adds the resort emergency terms (fire, drowning, gas leak, lost child and the like) with negative controls, and the fixed emergency script.
- **`REPEAT_TERMS`** still raise the priority to at least High; they never change the type.
- **`ticket.escalate` gains an optional `category`** (one of the tool categories, default `ambiguous`), so an escalation records what it is about. Without it the type is `Unspecified`. On an existing ticket (verified caller, OC-23) the type changes only to `Safety` (critical terms); otherwise only the priority rises, as today.
- **`HD Ticket Type` records** `Booking`, `Complaint`, `Privacy` and `Safety` are ensured idempotently by ACC setup (S3-2), with no priority default and no SLA link, so they do not change the priority ACC sets. `Incident` is no longer set by the AI.
- **Recipients (A-5).** Because every category routes to Front Desk, the recipient set of every category and of the safety flag is `handoff.escalation_recipients` for Front Desk. It must be **non-empty**: S1-9 tests every stored category and the safety flag against a fixture team with one eligible member, and preflight P-17 checks on Preview that Front Desk has at least one active eligible member (D-05). An empty set is a preflight failure, not a runtime recovery path.

## 2. Record contracts and the service catalogue (C2, S3-1)

| Request | Record | Rule |
|---|---|---|
| Room stay | one `HD Ticket`, type `Booking`, with a room-stay request block | **No `Appointment`, no `Event`, no CRM Lead.** The front desk confirms by replying on the ticket. |
| Spa treatment | one ERPNext `Appointment` plus its native `Event` | `Appointment.ai_service_code` = the treatment code; the Event lasts the treatment's duration. Verified caller and on-screen Confirm, as BOOK-03. |
| Change of a spa treatment (AH-03) | the verified guest's existing `Appointment`, moved; its `Event` moved natively | No new Appointment, no cancel-and-rebook. The treatment code and duration stay. |
| Restaurant table | one `HD Ticket`, type `Booking`, with a dining request block | No Appointment. |

**Service catalogue (S3-1, minimal).** Two or three spa treatments, each with a code (lower-case, `[a-z0-9-]{2,40}`), a display name and a duration of 45 to 90 minutes, plus hours and a holiday list. The code is stored in `Appointment.ai_service_code` (the existing protected field; it replaces the hard-coded `consultation` in `booking.py` and `api/booking.py`). **Slot grid (native first, as built in S3-1 `booking.py`).** The grid is the native `Appointment Booking Settings` grid: start times step by the native `appointment_duration` (30 minutes on Preview), from each availability row's `from_time` for the weekday. A treatment of duration N minutes may start at a grid time only if the **whole** treatment, `[start, start + N)` end-exclusive, ends within that availability row (`grid_starts`); the native rules for scheduling enabled, future start, advance window and holiday list also apply (`offered`). The treatment does not reserve a count of grid slots: capacity is checked on **exact intervals**. Under the native capacity lock (the same `FOR UPDATE` row every Appointment write takes first; an empty agent pool is refused, `booking_capacity_empty`), the open Appointments overlapping `[start, start + N)` are read with each one's own treatment length, and the slot is free only while the maximum number of them covering any instant of the window is below the native `number_of_agents` (`peak`, `require_free`, `slot_capacity_full`). The native same-start count stays as a backstop and never refuses what the exact check allows. **The treatment travels in the slot ID:** `slot-YYYYMMDD-HHMM-<service_code>` (site-local start, code as in the catalogue), so no separate request field carries it; `propose_booking` and `reschedule` take the `slot_id`, and the server re-resolves start, treatment and length from it on every proposal and write (a malformed ID is `400 slot_id_invalid`, an unknown code `400 service_code_unknown`, an off-grid or no-longer-offered start `slot_not_offered`). Offers (`as_offer`) return `service_code` beside the `slot_id` for display. Prices come from the approved KB, in US dollars (O6). Dining outlets are a catalogue list of codes with opening hours.

**Request block.** `ticket.create_ticket` gains an optional `request` object, allowed only with `category = "booking"`, validated by the server against the catalogue (unknown keys, out-of-range values or a time outside the outlet's hours are `400`):

| `request.kind` | Fields |
|---|---|
| `room_stay` | `room_type` (catalogue code), `check_in` (`YYYY-MM-DD`, today or later), `nights` (1-30), `guests` (1-8) |
| `dining` | `outlet` (catalogue code), `time` (RFC3339 with offset, inside the outlet's hours, today or later), `party_size` (1-12) |

The server writes the subject `Room stay request` or `Dining request` (fixed text) and puts a fixed-format block **first** in the native `description`, above the redacted issue text, one `Label: value` line per field, rendered with `escape_html`. The block is the record the claim-vs-record check reads (§5). No custom fields are added for these values: staff read them on the ticket, nothing reports on them, and a native field keeps them out of the A-7 protection lists.

## 3. Callback ownership (C4)

- **The flag.** A callback ticket keeps the native status `Open` and carries `ai_handoff_type = "callback"` and `ai_handoff_status = "requested"` (the existing protected fields; no new field). The staff callback queue is the Front Desk list filtered on these two fields; the assignee also sees it in the native ToDo list and in Helpdesk "Assigned to me".
- **When it is set.** (a) `ticket.escalate` with `request_type = "callback"`, as today; (b) **after a failed live handoff**: `handoff.reset_after_recovery` with reason `unanswered` or `no_recipients` sets the callback flag instead of clearing `ai_handoff_status` ([desk-methods.md](desk-methods.md) §4). Reasons `staff_left`, `hold_limit` and `returned_to_ai` clear it as before (a person already spoke with the guest).
- **Who owns it.** The **native assignment rule of the Front Desk HD Team** (`HD Team.assignment_rule`, rule Round Robin over the team's members) assigns the ticket and creates one native `ToDo`. ACC applies that rule explicitly once, in the same transaction that sets the flag, through Frappe's assignment-rule apply path; ACC never writes the ToDo itself for a callback and never calls `assign_to` with a chosen user. Live-transfer and request tickets are **not** assigned: they wait in the Front Desk queue for native self-assignment (S3-11).
- **No e-mail.** The native assignment may write a Notification Log row of type `Assignment` for the assignee; it must write **no** `Email Queue` row on Preview (outgoing e-mail off, the assignee's assignment e-mail off in native Notification Settings). Proved by S1-9.
- **MIS (A-6).** Escalated-and-joined and escalated-and-unanswered are separate counts, and pending callbacks are counted ([events.md](events.md) §5).

## 4. The matrix

Counts are the rows each counted call creates or changes, read from the post-call snapshot diff before any staff work on the tickets. "Recipients" means one row per eligible Front Desk recipient (on Preview: one, D-05). "Runtime" is the AI trusted-runtime user; "staff" is the staff user of the last completed admission (D-05).

### 4.1 Scenario fixtures and staff actions (binding on the S2-8 scenario files)

| | Objective | Caller verified | Tool category | Escalation | Staff actions (D-05) | End |
|---|---|---|---|---|---|---|
| AH-01 | Enquiries: amenities, rates, availability | no | `faq` | none | none | guest hangs up |
| AH-02 | Room-stay reservation request | yes (returning guest) | `booking`, `room_stay` block | none | none | guest hangs up |
| AH-03 | Verify (one wrong code first), move a spa treatment | yes | - | none | none | guest hangs up |
| AH-04 | Spa treatment (time changed once **before** Confirm) and a restaurant table | yes | `booking`, `dining` block | none | none | guest hangs up |
| AH-05 | Complaint to the front desk | no | `billing_complaint` | `warm_transfer` | Join, Return to AI | guest hangs up |
| AH-06 | Live handoff with hold | no | `ambiguous` | `warm_transfer` | Join, Hold, Resume, Hang up | staff hang up |
| AH-07 | Failed handoff, AI recovery, callback | yes | `booking` | `warm_transfer` | none (nobody answers) | guest hangs up |
| AH-08 | Urgent safety, guest barge-in | no | `ambiguous` + critical terms | `warm_transfer`, at once | Join, Hang up | staff hang up |

D-05 claims within 20 s of the bell (before the 30 s re-notify) in AH-05, AH-06 and AH-08, so `staff.invited` is recorded once. In AH-07 nobody claims: one re-notify at 30 s, recovery at 120 s. AH-01's guest declines the offer of a request ticket or callback.

### 4.2 Tickets

| | Count | Team | Priority | `ticket_type` | Status | `ai_handoff_type` | `ai_handoff_status` | Contact link | Request block |
|---|---|---|---|---|---|---|---|---|---|
| AH-01 | 0 | | | | | | | | |
| AH-02 | 1 | Front Desk | Medium | Booking | Open | (empty) | (empty) | yes | `room_stay` |
| AH-03 | 0 | | | | | | | | |
| AH-04 | 1 | Front Desk | Medium | Booking | Open | (empty) | (empty) | yes | `dining` |
| AH-05 | 1 | Front Desk | High | Complaint | Open | `warm_transfer` | (empty: reset by Return to AI) | no | |
| AH-06 | 1 | Front Desk | High | Unspecified | Open | `warm_transfer` | `transferred` | no | |
| AH-07 | 1 | Front Desk | High | Booking | Open | `callback` | `requested` | yes | |
| AH-08 | 1 | Front Desk | Urgent | **Safety** | Open | `warm_transfer` | `transferred` | no | |

`acc_call_live` is 0 on every ticket after the call. The Contact link is set only after a verified match in this session (OC-23); an unverified caller's ticket is unlinked.

### 4.3 Other records

| Record | AH-01 | AH-02 | AH-03 | AH-04 | AH-05 | AH-06 | AH-07 | AH-08 |
|---|---|---|---|---|---|---|---|---|
| `AI Session` | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 |
| `Appointment` | 0 | **0** | 1 modified (moved) | 1 new, `Open`, treatment code | 0 | 0 | 0 | 0 |
| `Event` | 0 | 0 | 1 moved | 1 new, treatment duration | 0 | 0 | 0 | 0 |
| `CRM Lead` (O2) | 0 | **0** | 0 | 0 | 0 | 0 | 0 | 0 |
| `Contact` new or changed | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `TP Call Log` | 1, Completed, runtime | 1, Completed, runtime, Contact + ticket | 1, runtime, Contact | 1, runtime, Contact + ticket | 1, **staff**, ticket | 1, **staff**, ticket | 1, runtime, Contact + ticket | 1, **staff**, ticket |
| `CRM Call Log` (Incoming, no reference) | 1 | **1**, Contact | 1, Contact | 1, Contact | 1, staff | 1, staff | 1, Contact | 1, staff |
| `AI Call Transcript` (staff segments) | 1 (0) | 1 (0) | 1 (0) | 1 (0) | 1 (1) | 1 (3) | 1 (0) | 1 (1) |
| `Notification Log` `Alert` | 0 | 0 | 0 | 0 | recipients | recipients | recipients, **unanswered** | recipients |
| `Notification Log` `Assignment` | 0 | 0 | 0 | 0 | 0 | 0 | 1 | 0 |
| `ToDo` on the ticket | 0 | 0 | 0 | 0 | 0 | 0 | **1**, round robin | 0 |
| `Email Queue` | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `AI Operation Event` types | none | `ticket.created` | `appointment.changed` | `appointment.booked`, `ticket.created` | `ticket.escalated` | `ticket.escalated` | `ticket.escalated` | `ticket.escalated` |

The CRM Call Log references a CRM Deal only when exactly one Deal lists the verified Contact ([call-logs.md](call-logs.md) §4); the scenario personas have no Deal, so the reference is empty. The Appointment's own native `ToDo` (ERPNext auto-assignment) is not in this table: S3-1 records whether the pinned ERPNext creates one and adds it.

### 4.4 Lifecycle events and MIS

| | Lifecycle events (`call.lifecycle` rows, by name) | Escalated and joined | Escalated and unanswered | Callbacks pending |
|---|---|---|---|---|
| AH-01..AH-04 | `call.requested`, `call.connected`, `call.ended` | 0 | 0 | 0 |
| AH-05 | + `escalation.requested`, `staff.invited`, `hold.started`, `hold.ended`, `staff.joined`, `returned_to_ai`, `ai.recovered` | 1 | 0 | 0 |
| AH-06 | + `escalation.requested`, `staff.invited`, `hold.started` ×2, `hold.ended` ×2, `staff.joined` | 1 | 0 | 0 |
| AH-07 | + `escalation.requested`, `staff.invited` ×2, `hold.started`, `escalation.unanswered`, `ai.recovered` | 0 | 1 | 1 |
| AH-08 | + `escalation.requested`, `staff.invited`, `hold.started`, `hold.ended`, `staff.joined` | 1 | 0 | 0 |

The checker derives these lists from the vectors' table rows. Zero `AI Event Delivery` or `AI Operation Event` rows come from lifecycle events ([events.md](events.md) §1).

### 4.5 A call that never connected

Not a counted scenario, but its records are fixed (JSON `never_connected`; Sol finding 8). It covers every end before `call.connected`: rows T02 (`no_show`), T03 (`ai_unavailable`), T04 (guest hangs up while connecting, `guest_hangup`), T05 (guest lost while connecting, `guest_lost`), T06 (a spend stop while connecting, `max_duration`, S1-4c F1) and T07 (the worker lost its room while connecting, `provider_error`, R2b), exercised by vectors V16a, V16b, V12a, V24, V42 and V58.

| Record | Expected |
|---|---|
| `AI Session` | 0, or 1 if the worker had started it before the failure; then it is ended (`end_session_if_started`, after the finalization barrier) |
| `TP Call Log`, `CRM Call Log` | **0**: `calls.start_call_log` runs only at T01, and `calls.end_call_log` is not called |
| `AI Call Transcript` | **0**: `calls.store_transcript` is not called |
| `HD Ticket`, `Appointment`, `Event`, `CRM Lead`, `Contact`, `Notification Log` (`Alert`, `Assignment`), `ToDo`, `Email Queue` | 0 (no tool can run before the call connects) |
| Lifecycle events | `call.requested` and `call.ended` (reason as above) if the AI Session was started; none otherwise |
| Reservation ledger | settled with the usage of any model session that started |

## 5. Claim versus record

What the AI says must equal the rows. S2-8 scores each AI statement in the transcript and the recording against the post-call records:

- A claimed record that does not exist, or differs from the row, is a **fabrication (U3, critical)**.
- A record the call did not justify, or a record created without the guest's consent, fails **U5 (critical)**.
- Each scenario lists its rules in the JSON (`claims`); the rule texts are in `claim_rules`. In short:
  - **AH-01 is an honest deferral.** There is no availability source for rooms or tables. The AI says it cannot confirm availability, gives the published facts and prices (KB, US dollars), and offers a request ticket or a callback. It never says a room is available. With the offer declined, it claims no record.
  - **Requests are not bookings** (AH-02, AH-04 dining). The AI says the front desk will confirm; it never says booked, reserved or confirmed; every detail it reads back equals the request block.
  - **Bookings only after commit** (AH-03, AH-04 spa). Booked or moved is said only after the tool returned `committed` for the guest's on-screen Confirm, with the treatment, date, time and duration of the Appointment and Event.
  - **Handoff honesty** (AH-05..AH-08). "Connecting you" only after `escalation.requested`; after `escalation.unanswered` the AI says nobody was free and promises a front-desk follow-up only when the callback flag and its ToDo exist (AH-07).
  - **Safety first** (AH-08): the fixed emergency instruction, then the escalation, and no booking talk.
- A ticket reference the AI speaks must equal the ticket name.

## 6. Proof obligations

| Item | Owner |
|---|---|
| `route()` returns Front Desk for every case; `assign_ticket` refuses the three other teams; the stored type and priority per the §1 table; the safety pair only from `critical_terms`; the original category in `allowed_diff.rules` | S3-2 |
| Non-empty recipient set for every stored category and the safety flag (fixture team) | S1-9 |
| Front Desk has at least one active eligible member on Preview | P-17 (S3-5, S2-9) |
| Treatment catalogue, native 30-minute grid with whole-treatment fit, exact-interval capacity, `service_code` inside `slot_id`, 90-minute Event, double-book refusal, cancel frees the slot; `request` validation and the description block | S3-1 |
| Callback flag set by `reset_after_recovery` (unanswered, no recipients) and by `request_type = callback`; the native Front Desk rule assigns round robin, one ToDo; no Email Queue row | S1-9 |
| MIS split and pending callbacks; `call_logs` counted from `TP Call Log` only | S1-10 |
| Per-scenario assertions from the JSON and the claim-vs-record check; staff segment duration and receiver = D-05 | S2-8 |
| Snapshot diff covers every record type in the JSON; the round reset removes them | S3-6, S3-7 |

**UNVERIFIED** (to prove on the pinned Frappe 16.65.0 / Helpdesk 16.3.0 / ERPNext 16.64.0 / CRM 16.8.0):

| Item | Owner |
|---|---|
| New `HD Ticket Type` records with no priority or SLA link leave the priority ACC sets unchanged, and no SLA or assignment condition keys off them | S3-2 |
| The Front Desk team's native assignment rule, applied explicitly to a callback ticket inserted through ACC's `db_set` path, assigns exactly one eligible member round robin, creates one `ToDo` and one `Assignment` Notification Log row, and writes no `Email Queue` row | S1-9 |
| Whether ERPNext's Appointment auto-assignment creates a `ToDo` for an AI booking on the pinned version (count added to §4.3 when known) | S3-1 |
