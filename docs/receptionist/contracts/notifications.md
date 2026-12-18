# Escalation notifications and the "on the line" indicator (contract `acc-receptionist/1`)

Sources: SYNTHESIS §2 D-02 and §5 Q11, owner rulings O-5 (2026-12-18), R2-SYNTHESIS §1 item 9, W0-SPIKE §6 as corrected in the PR #85 review, RESEARCH-native-reuse S1-9 and S2-3.

## 1. Recipients

`handoff.escalation_recipients(ticket)` (`handoff.py:383-397`): members of the ticket's `agent_group` team who pass the `request_grant` gates (staff role, active HD Agent, native ticket write, no AI role, not `Administrator`). Every AI-created ticket, escalation, transfer and callback is in the one team "Front Desk" (Q11, Council C1), whatever its stored category ([expected-records.md](expected-records.md) §1); `Billing`, `Clinical Escalations` and `Privacy Review` are never routing targets. The team is set by ACC's direct `db_set` path, so Helpdesk's round-robin assignment rule does not fire when the ticket is created (RESEARCH-native-reuse S1-9); ACC applies that native rule explicitly only to a callback ticket (Council C4, [expected-records.md](expected-records.md) §3).

**Never empty (A-5).** For every stored category and the safety flag the recipient set must hold at least one eligible member. S1-9 tests it on a fixture team; preflight P-17 checks Front Desk on Preview. A live escalation that finds no recipient still recovers at once (row T11), but on Preview that is a preflight failure, not an expected path.

**Staff with notifications disabled are not eligible.** A user whose Notification Settings have `enabled = 0` (`is_notifications_enabled`) is removed from the recipient list, so `live_recipients` counts only people who will actually be told, and "no recipients" recovers at once honestly (R2 item 9). No availability (Away/Unavailable) filter is applied (R2 item 7).

## 2. The Notification Log row (one per call and recipient)

Inserted synchronously, in the escalation's transaction (so a rolled-back escalation notifies nobody), with `frappe.get_doc({...}).insert(ignore_permissions=True)` from ACC code, never `enqueue_create_notification` (which defers to a job and silently skips disabled users).

| Field | Value |
|---|---|
| `type` | `Alert` (built-in; Frappe's `notification_skip_email_types = ["Alert"]`, `hooks.py:104`, so no e-mail is ever sent, whatever the user's preference) |
| `for_user` | the recipient |
| `from_user` | the AI trusted-runtime principal |
| `subject` | `Caller waiting on ticket <name>: join the call` (fixed text; no caller name, number, e-mail or summary) |
| `link` | `/app/hd-ticket/<name>`: a relative Desk path, no host |
| `document_type`, `document_name` | **empty**, so Helpdesk's `before_insert` hook (`helpdesk/extends/notification_log.py:4-6`, which rewrites the link to the SPA only when both are set) never matches |
| `source_doctype`, `source_name` | `HD Ticket`, the ticket name |
| `email_header` | the dedupe key `acc-call:<call_key>:<n>` (`n` = escalation number); not rendered by the Desk bell (UNVERIFIED, §8) |
| `email_content`, `attached_file` | empty |

**Dedupe.** One row per (call, escalation, recipient). Under the `AI Session` row lock, an existing row with the same `for_user`, `source_name` and `email_header` means the recipient is already notified for this escalation: no second row. Frappe ignores a preset `name` for this DocType (`naming.py:158-159`), so the key lives in a field.

**Realtime.** After commit, `publish_realtime("acc_call_escalation", {"ticket_id", "status": "waiting", "epoch"}, user=<recipient>)`, as today minus `join_url` (the link is in the row).

## 3. Re-notify (once, at 30 s): `call_notify.renotify`

T30. For each **current** eligible recipient: an existing row for this escalation is set back to unread (`read = 0`) and the realtime ping is sent again; a recipient who became eligible since gets a new row. No recipient gets a second row for the same escalation. If someone is already admitting (T46), no re-notify is sent.

## 4. Unanswered: `call_notify.mark_unanswered`

When the escalation ends without a completed admission (T31, T47, or the guest leaves before anyone joined: `mark_unanswered_if_pending` in the `ended` entry), every row of this escalation is updated: `subject` → `Missed call on ticket <name>: the caller was returned to the AI receptionist` (or `... the caller hung up`), `read = 0`; and a realtime `acc_call_escalation` `{"ticket_id", "status": "unanswered"}` dismisses the open toasts. The unanswered state is bound to the call key and escalation number in `email_header`, never to the row's `read` flag (Helpdesk clears `read` when the ticket is opened, `hd_ticket.js:4-8`). When an admission completes, a realtime `{"status": "answered"}` dismisses the toasts; the rows are left as they are.

## 5. Which bell opens the Desk form

- **Desk bell (the gate):** Desk uses `link` as is when it is set (`frappe/public/js/frappe/ui/notifications/notifications.js:424-426`), so clicking the entry opens `/app/hd-ticket/<name>`. The acceptance gate test clicks the **Desk** bell on the pinned versions (Frappe v16.65.0, Helpdesk v16.3.0) and lands on the Desk form (SYNTHESIS D-02).
- **Helpdesk SPA bell: cannot open Desk.** The SPA bell routes by `document_type`/`document_name` and ignores `link`. With both empty, the entry may show in the SPA list but does not open the Desk form, and does not open the SPA ticket either. This is accepted under O-5: staff working in `/helpdesk` use the Desk bell (or the toast while a Desk tab is open). Exact SPA rendering of an `Alert` row is **UNVERIFIED, S1-9/S2-3** (Playwright, documented as observed).
- **Toast** (S2-3): `frappe.ui.toast({id: "acc-call-<ticket>", duration: 0, ...})` in Desk on the realtime event, updated in place on re-notify, dismissed on `answered`/`unanswered`. Text is fixed and escaped.
- Desk form realtime: `frappe.realtime.publish_to_doc("HD Ticket", <name>, "acc_call_state", {"epoch"})`, a content-free ping that makes an open ticket form re-read `call_panel.join_view` (Helpdesk restricts the doc room to agents).

## 6. `acc_call_live` (protected field on HD Ticket)

| Field | Type | Rule |
|---|---|---|
| `acc_call_live` | Check, read-only | 1 while a live escalation of an open call targets this ticket |
| `acc_call_live_since` | Datetime, read-only | set with it |

- Added by ACC setup as custom fields and to `ticket_setup.AI_TICKET_FIELDS`, so `ticket_guard` refuses every change from every user outside `ticket_guard.ai_ticket_write()` (the existing pattern for `ai_handoff_status`).
- Set by `calls.set_call_live(ticket, true)` on T10 (`frappe.call_live_set`); cleared by `calls.set_call_live(ticket, false)` in the `ended` entry and after a recovery (`reset_after_recovery` clears it in the same transaction).
- **Stale clearing:** a scheduled job every 5 minutes clears `acc_call_live` on any ticket whose `acc_call_live_since` is older than `max_call_ms` + 5 minutes, or whose call session has ended; each clear writes one `AI Action Log` row (`reason = call_live_stale_cleared`).
- Shown as the Desk form headline and the Desk list indicator (`doctype_list_js` `get_indicator`, works while HD Ticket has no Document States; render-tested, S2-3). The Helpdesk SPA lists are not modified (O-5).

## 7. Never

No e-mail (the `Alert` type plus an Email Queue backstop test asserting **no Email Queue row**, not only "nothing delivered"); no native `assign_to` on a live join (joining leaves assignment unchanged, R2 item 17; the only assignment is the native Front Desk rule applied to a callback ticket, Council C4, which must also leave no Email Queue row); no caller free text in any notification field or realtime payload.

## 8. Proof obligations

| Item | Owner |
|---|---|
| Inserted row has the §2 shape; Helpdesk hook did not rewrite `link`; no Email Queue row | S1-9 |
| Desk bell click opens the Desk form on the pinned versions | S1-9 (gate) |
| SPA bell behaviour with an `Alert` row and empty document fields | UNVERIFIED, S2-3 (documented as observed) |
| `email_header` not rendered by the Desk bell or the SPA | UNVERIFIED, S1-9 |
| Disabled-notification staff excluded and counted out of `live_recipients` | S1-9 |
| Non-empty recipient set for every stored category and the safety flag (A-5) | S1-9; P-17 on Preview |
| Callback ticket after an unanswered or no-recipient recovery: flagged, assigned once by the native Front Desk rule, one `ToDo`, no Email Queue row | S1-9 |
| Dedupe under concurrency (two escalation paths, one recipient) | S1-9 |
| `acc_call_live` refused for every writer outside the runtime; stale job | S1-9 |
| Unanswered state survives the ticket being opened | S1-9 |
