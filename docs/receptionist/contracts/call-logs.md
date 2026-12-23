# Call logs: TP Call Log and CRM Call Log (contract `acc-receptionist/1`)

Sources: SYNTHESIS §5 "Twilio-pattern call logs" (W9b), SEAT-OPUS §4 items 1-2, R2-SYNTHESIS §1 item 11, RESEARCH-native-reuse S1-7 (D-08, D-09), docs/12 §2.3 (CALL-01). Owner approvals: CRM Call Log per AI call (2026-12-18); transcripts with content-free pointers, nothing on the Contact (O-3, 2026-12-18).

## 1. What changes from CALL-01

| CALL-01 today (`calls.log_call`) | This contract |
|---|---|
| One `TP Call Log` written once, at handover or close, status `Completed` | `TP Call Log` **created at connect** (`In Progress`) and **updated at the true end** by the supervisor |
| Duration ends at the handover | full duration, connect to end, staff segment and holds included |
| `receiver` = the trusted runtime user | `receiver` = the staff user who joined (the last completed admission), else the runtime user |
| `CRM Call Log` not used | one `CRM Call Log` per AI call, same lifecycle |
| No transcript | the transcript is stored in `AI Call Transcript` ([transcripts.md](transcripts.md)); both logs carry a content-free pointer |

`calls.log_call` stays and keeps its rules; once `calls.start_call_log` created a session's row, `log_call` for that session is refused (`call_already_logged`), so the receptionist uses only the new pair.

## 2. One logical call

- **Call key** = the room name `acc-call-<ulid>` = the `AI Session.external_session_ref` of the call.
- **One AI Session per logical call.** Under B′ the AI Session stays open across `transferred` and recovery (S1-5 keeps it touched while no model session runs). Under the Option B fallback the worker's long-lived process keeps the original session and makes the end calls; no second AI Session is started for the same call.
- Row names: `TP Call Log` `AI-CALL-<session_id>` (unchanged form; autoname `field:id`); `CRM Call Log` `AI-CRM-CALL-<session_id>` (autoname `field:id`). Recovery sessions add no row (assert "recovery adds no second TP row", S2-8).

## 3. At connect: `calls.start_call_log`

Called on `call.connected` (T01). Keyed, key `start-<call_key>`. Request: `direction` (`inbound`), `started_at` (RFC3339 with offset).

| Field | `TP Call Log` | `CRM Call Log` |
|---|---|---|
| `id` | `AI-CALL-<session_id>` | `AI-CRM-CALL-<session_id>` |
| `telephony_medium` | `Manual` | `Manual` |
| `type` | `Incoming` | `Incoming` (never `Outgoing`: `Outgoing` + `Completed` credits a human reply in CRM, `crm_call_log.py:57-71`) |
| `status` | `In Progress` | `In Progress` |
| `from` / `to` | `Caller` / `AI Receptionist` (fixed labels, as CALL-01) | `0` / `0`: both fields are `Phone`-validated (Frappe `PHONE_NUMBER_PATTERN`), a label fails, and a web call has no number. Placeholders, never a real number. |
| `receiver` / `caller` | trusted runtime user / empty | same |
| `medium` | `AI Receptionist` | `AI Receptionist` |
| `start_time` | connect time, site-local naive (as CALL-01) | same |
| `end_time`, `duration` | empty | empty |
| `recording_url` | empty **by design**: recording is local test capture only, never product data | same |
| `note` | - | empty (CRM notes are never used for call content) |
| `reference_doctype` / `reference_docname` | - | empty at connect |
| `links` | the session's verified Contact if already known | same |

Both rows are inserted in one transaction inside `trusted_write()` and committed before the method returns (Twilio pattern: commit at connect, before any later callback). A replay with the same key returns the stored result; a second start under another key is `policy_refused` (`call_already_logged`).

## 4. At the true end: `calls.end_call_log`

Called once in the `ended` entry order ([call-state.md](call-state.md) §4), after every segment and **before `end_session`** (the finalization barrier keeps the AI Session open until this write is confirmed or has exhausted its retries). Called only for a call that reached `call.connected`. Keyed, key `end-<call_key>`. Request: `started_at` (RFC3339 with offset, **required**: the `call.connected` time, used to repair a lost start), `ended_at`, `status` (`Completed` \| `Failed`), `outcome` (existing `sessions.OUTCOMES`), `summary` (the CALL-01 fixed structured text, 1-2000 characters), `ticket_id` (optional), `staff_user` (optional).

| Field | Rule (both rows unless stated) |
|---|---|
| `status` | `Completed` for end reasons `guest_hangup`, `staff_hangup`, `max_duration`; `Failed` for `guest_lost`, `recovery_failed`, `floor_unverifiable`, `provider_error` (S1-4c F1: a voice provider error with an open AI session). A call that never reached `call.connected` (rows T02-T05: `no_show`, `ai_unavailable`, or `guest_hangup` / `guest_lost` before connect) has no row and no end update ([call-state.md](call-state.md) §4 "Never connected"). |
| `end_time`, `duration` | end time; `duration` = end - connect in whole seconds, staff segment and holds included |
| `receiver` | `staff_user` if given: it must be the `staff_user` of a grant this session consumed (`handoff.complete`), else 403 `policy_refused` (`receiver_not_admitted`); else unchanged |
| `links` | add the session's verified Contact (if it exists now) and every HD Ticket of this session that `ticket_id` names under the CALL-01 ticket-scope rule (`_ticket_in_session`) |
| `CRM Call Log.reference_doctype` / `reference_docname` | `CRM Deal` and its name **only** when exactly one CRM Deal lists the verified Contact in its `contacts` table (`CRM Contacts`); otherwise empty. Never a CRM Lead, and never a match by phone or e-mail. |
| `recording_url` | stays empty |

**Outcome `abandoned`** and "Ended by: caller disconnect" in the summary come from the call's end reason `guest_hangup` or `guest_lost` (not from the AI session's close reason); any other end, and a shutdown without an end, do not count as the caller leaving. `abandoned`: the caller left before anything was finished, also after a plain question; a resolved or escalated outcome still wins. `status` tells a hang-up (`Completed`) from a lost connection (`Failed`).

**Monotonic.** Status moves `In Progress` → `Completed` \| `Failed` once. A second end under another key is `policy_refused` (`call_already_ended`); a replay returns the stored result. A lost start is repaired: if the rows do not exist, the end method creates them with the connect time from the request's `started_at` and the final values, so there is still exactly one row per call. Concurrent writers: retry once on `TimestampMismatchError`, else `db_set` the final fields.

**Comments.**
- The CALL-01 summary `Info` comment (fixed structured text, redacted and escaped) is written once at the end, on the `TP Call Log`, the linked HD Ticket and the linked Contact, as today (docs/12 §2.3).
- **Transcript pointer:** one content-free `Info` comment on the `TP Call Log` and one on the `CRM Call Log`: `Call transcript stored with restricted access: AI Call Transcript <name>.` Nothing on the Contact.
- **Ticket timeline pointer (R2 item 11):** the `TP Call Log` row itself, shown on the ticket through its `Dynamic Link` (Helpdesk SPA Activity: `hd_ticket/api.py:200-230`, `TicketTimeline.vue`). No transcript comment on the ticket. If S1-7 cannot prove the row is visible and content-free in **both** Desk and the SPA, the fallback is one content-free `Info` comment on the ticket with the same pointer text.

## 5. Protections

- `TP Call Log`: the existing `call_guard` (writes by AI principals refused outside `trusted_write()`, docs/12 §2.3).
- `CRM Call Log`: a new guard of the same shape (S1-7): `before_validate`, `on_trash`, `before_rename` refuse `AI Receptionist` and `AI Trusted Runtime` writes outside `trusted_write()`, audited as `ai_crm_call_log_insert|update|delete|rename`.
- The `upstream_guard` identity filters on CRM call-log formatting (`crm_call_log.get_call_log`, docs/12:226) must hold for these rows; with placeholder numbers CRM's exact-match contact lookup must resolve no Contact (test, S1-7).
- Neither row carries chat, transcript, code, phone number or e-mail content.
- **No CRM Lead** (owner ruling O2, 2026-12-18): no call and no web path creates a `CRM Lead` or `CRM Deal`. The CRM side of a call is exactly one `CRM Call Log`, linked to a Contact only after a verified match in the session ([expected-records.md](expected-records.md) §4).

## 6. Retention (decided)

Neither DocType has a native log cleaner (`telephony/hooks.py:241-244`). Both rows are **kept** with the ticket history; they hold no conversation content. The transcript they point to is deleted after 30 days ([transcripts.md](transcripts.md) §6); the pointer comment then names a deleted record, which is acceptable and documented.

## 7. Snapshot, reset and acceptance

Both DocTypes are added to the harness `hub-snapshot` diff, the synthetic-data reset and `acc_voice_records.py` assertions (S2-8): exactly one TP and one CRM row per counted call, status and duration as above, receiver = the D-05 staff user when staff joined, no `recording_url`; the per-scenario links and receivers are in [expected-records.md](expected-records.md) §4.3. MIS counts calls from `TP Call Log` only ([events.md](events.md) §5).

## 8. Proof obligations

| Item | Owner |
|---|---|
| Start at connect commits before any other write; end is monotonic and idempotent; lost-start repair from the request's `started_at`; a request without `started_at` is 400 | S1-7 |
| A transient failure of `end_call_log` during the `ended` finalization is retried with the same key and `end_session` runs only afterwards; a never-connected call writes no row | S1-4 with S1-7 |
| CRM `Phone` placeholders pass validation; no Contact resolved from them; `Incoming` gives no CRM reply credit | S1-7 (UNVERIFIED until run on the pinned CRM) |
| CRM Deal reference only from the verified Contact | S1-7 |
| New CRM Call Log guard and `upstream_guard` coverage | S1-7 |
| TP row visible and content-free on the ticket in Desk and the SPA | S1-7 (Playwright), else the fallback comment |
| One row per logical call through recovery | S1-7, S2-8 |
