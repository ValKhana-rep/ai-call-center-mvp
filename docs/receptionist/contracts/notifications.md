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

**Every realtime event names its escalation.** Each `acc_call_escalation` event (`waiting`, `unanswered`, `answered`) and each `acc_call_state` doc ping carries `call_key` and the escalation number `n` next to the ticket (the call key is a random identifier, no personal data; [events.md](events.md) §4). A `waiting` event triggers a `join_view` check, and only a positive answer for the same escalation creates the toast keyed `(ticket, call_key, n)` or updates it in place; `answered` and `unanswered` dismiss the toast with that exact key if there is one and record its tombstone even when no toast exists (§5 "Toast" state table); an `acc_call_state` ping only triggers a re-read of `call_panel.join_view`, which is always safe.

**Realtime (Sol finding 7).** The escalation transaction writes the durable rows only and sends **no** actionable ping: it commits before the worker has processed `ai.escalate`, so a ping sent then could reach a staff member while the call is still `ai_active`, and a Join would be refused (G07). The actionable ping is sent later, by Frappe, inside the published trusted-runtime method `calls.set_call_live(ticket, live=true, n, epoch)` ([desk-methods.md](desk-methods.md) §4), which the worker calls as effect `frappe.call_live_set` of row T10 **after** the T10 state and its metadata epoch are committed ([call-state.md](call-state.md) §4: effects run after the state is written). After its own commit that method sets `acc_call_live` and sends, for each recipient that has a row of this escalation, `publish_realtime("acc_call_escalation", {"ticket_id", "call_key", "n", "status": "waiting", "epoch"}, user=<recipient>)` (as today minus `join_url`; the link is in the row), plus the content-free `acc_call_state` doc ping of §5. `epoch` is the T10 metadata epoch from the request. Retries reuse the key `live-<call_key>-<n>-on`; a replay re-sends nothing.

**`waiting` only for a join-eligible escalation (Sol rounds 8-9).** Every publish of `waiting` (the activation and the re-notify) happens only after its sender has confirmed, under the HD Ticket row lock, `join_eligible(ticket, call_key, n)` for the ping's escalation ([desk-methods.md](desk-methods.md) §4), so Join is never offered while `join_view` still says `preparing` or `request_grant` would answer `409 call_not_live`.

**The commit-to-T10 gap.** Between the escalation commit and the `set_call_live` commit (normally well under a second; longer only when the worker is slow or Frappe retries), a recipient can already see the bell row. If they open the ticket, `call_panel.join_view` reports `call.phase = "preparing"` (a committed live escalation, `acc_call_live` not yet set): the Desk panel shows "Preparing the call..." with Join **disabled**, re-reads `join_view` on the `acc_call_state` ping and, as a fallback, every 2 s for at most 30 s, then shows `waiting` with Join enabled. No toast is shown before the actionable ping. If the worker never reaches T10 (T11 no recipients, a refused or failed call), the escalation's rows are marked unanswered as in §4 and the phase becomes `none`.

## 3. Re-notify (once, at 30 s): `call_notify.renotify`

T30. Under the HD Ticket row lock the method first checks `join_eligible(ticket, call_key, n)` ([desk-methods.md](desk-methods.md) §4). If it is false (the T10 activation is still retrying, someone already completed the admission, or the escalation is closed or superseded), it commits a no-op (`{changed: false, reason: "not_live"}`), changes no row and sends **no** ping; the worker does not retry it (the re-notify is skipped, logged `renotify.skipped`), and the later successful activation sends the `waiting` pings itself. Otherwise, for each **current** eligible recipient: an existing row for this escalation is set back to unread (`read = 0`) and the realtime ping is sent again with the epoch from the request (the call is already past T10, so this ping is actionable); a recipient who became eligible since gets a new row. No recipient gets a second row for the same escalation. If someone is already admitting (T46), no re-notify is sent.

## 4. Unanswered: `call_notify.mark_unanswered`

When the escalation ends without a completed admission (T31, T47, or the guest leaves before anyone joined: `mark_unanswered_if_pending` in the `ended` entry), every row of this escalation (rows keyed by `email_header` = `acc-call:<call_key>:<n>`) is updated, under the HD Ticket row lock; the method changes no ticket field, so a late mark for escalation 1 cannot touch escalation 2's rows or state: `subject` → `Missed call on ticket <name>: the caller was returned to the AI receptionist` (or `... the caller hung up`), `read = 0`; and a realtime `acc_call_escalation` `{"ticket_id", "call_key", "n", "status": "unanswered"}` dismisses the open toasts. The unanswered state is bound to the call key and escalation number in `email_header`, never to the row's `read` flag (Helpdesk clears `read` when the ticket is opened, `hd_ticket.js:4-8`). When an admission completes, a realtime `acc_call_escalation` `{"ticket_id", "call_key", "n", "status": "answered"}` dismisses the toasts; the rows are left as they are.

## 5. Which bell opens the Desk form

- **Desk bell (the gate):** Desk uses `link` as is when it is set (`frappe/public/js/frappe/ui/notifications/notifications.js:424-426`), so clicking the entry opens `/app/hd-ticket/<name>`. The acceptance gate test clicks the **Desk** bell on the pinned versions (Frappe v16.65.0, Helpdesk v16.3.0) and lands on the Desk form (SYNTHESIS D-02).
- **Helpdesk SPA bell: cannot open Desk.** The SPA bell routes by `document_type`/`document_name` and ignores `link`. With both empty, the entry may show in the SPA list but does not open the Desk form, and does not open the SPA ticket either. This is accepted under O-5: staff working in `/helpdesk` use the Desk bell (or the toast while a Desk tab is open). Exact SPA rendering of an `Alert` row is **UNVERIFIED, S1-9/S2-3** (Playwright, documented as observed).
- **Toast** (S2-3): `frappe.ui.toast({id: "acc-call-<ticket>-<call_key>-<n>", duration: 0, ...})` in Desk, keyed per escalation `K = (ticket, call_key, n)`, not per ticket. Text is fixed and escaped. The toast is a hint, never the authority: Join sends the `call_key` and `n` from `join_view` to `request_grant`, which re-evaluates `join_eligible` under the lock. Per Desk page session, each key follows the state machine below (Sol rounds 7, 9, 10 and 11).

  **Per-key state.** `state` ∈ `none` | `pending` | `open` | `tombstoned`; `in_flight` (a `join_view` request for this key is outstanding: at most one per key); `seq` (increases with every request issued for the key; a response carries the `seq` of its request). Tombstones are keys only and are kept for the whole page session, with **no eviction**.

  **Answers.** A `join_view(ticket)` response is **positive** for K when `call.phase = "waiting"` and its `call_key` and `n` equal K's; **negative** for any other answer from the server (another phase, another escalation, `404`, `403`); an **error** (network failure, timeout, `401`, 5xx) is neither.

  | State | Input | Condition | Action | Next state |
  |---|---|---|---|---|
  | `none` | `waiting` | - | issue `join_view` (`seq` + 1, `in_flight`) | `pending` |
  | `none` | `answered` / `unanswered` | - | record the tombstone (no toast exists) | `tombstoned` |
  | `pending` | positive | `seq` is the latest issued | create the toast; clear `in_flight` | `open` |
  | `pending` | negative | any `seq` | record the tombstone; clear `in_flight` | `tombstoned` |
  | `pending` | error | - | clear `in_flight` | `none` |
  | `pending` | `waiting` | `in_flight` | coalesce: no new request | `pending` |
  | `pending` | `answered` / `unanswered` | - | record the tombstone (the outstanding response will be ignored) | `tombstoned` |
  | `open` | poll tick (every 15 s) or `waiting` | not `in_flight` | issue `join_view` (`seq` + 1, `in_flight`) | `open` |
  | `open` | poll tick or `waiting` | `in_flight` | coalesce: no new request | `open` |
  | `open` | positive | `seq` is the latest issued | update the toast in place; clear `in_flight` | `open` |
  | `open` | negative | any `seq` | dismiss the toast; record the tombstone; clear `in_flight` | `tombstoned` |
  | `open` | error | - | keep the toast; clear `in_flight` (the next tick retries) | `open` |
  | `open` | `answered` / `unanswered` | - | dismiss the toast; record the tombstone | `tombstoned` |
  | `open` | user closes the toast | - | record the tombstone | `tombstoned` |
  | `tombstoned` | anything (events, ticks, any response) | - | nothing: no request is issued, no toast is created | `tombstoned` |

  **Why it is monotonic.** `tombstoned` is absorbing (the last row; no row leaves it, and nothing evicts it). A negative answer is never dropped: it applies whatever its `seq`, because the closure of `(call_key, n)` is terminal on the server (`join_eligible` never becomes true again for that key once its live key is cleared, retired or its handoff completed; [desk-methods.md](desk-methods.md) §4), so a negative answer cannot be stale. (A `preparing` answer for K cannot precede a positive one either: `waiting` is published only after the activation has committed, and the live key is never set again once cleared. A `403`/`404` after a permission change is also final for this page session, which is the intended outcome; a `401` or a network failure counts as an error, not a negative.) A positive answer creates or updates a toast only when it is the latest issued for the key and the key is not tombstoned. With at most one request in flight per key, a lost terminal event is always followed by a negative answer: the first response after the close dismisses the toast, at the polling interval (15 s) plus the response time.

- Desk form realtime: `frappe.realtime.publish_to_doc("HD Ticket", <name>, "acc_call_state", {"call_key", "n", "epoch"})`, a content-free ping that makes an open ticket form re-read `call_panel.join_view` (Helpdesk restricts the doc room to agents).

## 6. `acc_call_live` (protected field on HD Ticket)

| Field | Type | Rule |
|---|---|---|
| `acc_call_live` | Check, read-only | 1 while a live escalation of an open call targets this ticket |
| `acc_call_live_since` | Datetime, read-only | set with it |
| `acc_call_live_key` | Data, read-only | `<call_key>:<n>` of the live escalation; empty when not live (activation guard below) |
| `acc_handoff_key` | Data, read-only | `<call_key>:<n>` of the escalation that last set the handoff fields (written by `ticket.escalate`; [desk-methods.md](desk-methods.md) §4) |

- Added by ACC setup as custom fields and to `ticket_setup.AI_TICKET_FIELDS`, so `ticket_guard` refuses every change from every user outside `ticket_guard.ai_ticket_write()` (the existing pattern for `ai_handoff_status`).
- Set by `calls.set_call_live(ticket, true, n, epoch)` on T10 (`frappe.call_live_set`), which also sends the actionable ping (§2); cleared by `calls.set_call_live(ticket, false)` in the `ended` entry and after a recovery (`reset_after_recovery` clears it in the same transaction).
- **Activation guard (Sol round 2, finding 2).** A `live = true` request can arrive late: its first attempt failed or its response was lost, and the worker retries it (same key `live-<call_key>-<n>-on`) after the recovery or the end of that escalation already cleared the flag. So the method first takes the HD Ticket row lock (`SELECT ... FOR UPDATE`; `calls.set_call_live(false)`, `call_notify.mark_unanswered` and `handoff.reset_after_recovery` take the same lock first) and activates **only if escalation `n` of this `call_key` is still pending**: (a) the bound AI Session is active and its `external_session_ref` is `call_key`; (b) the session's committed `ticket.escalate` number `n` (`warm_transfer`) targets this ticket; (c) no committed operation of the session closes that escalation: `live-<call_key>-<n>-off`, `reset-<call_key>-<n>` or `unanswered-<call_key>-<n>` (the idempotency keys of [desk-methods.md](desk-methods.md) §4); (d) **the ticket's `acc_handoff_key` equals `<call_key>:<n>`** (Sol round 8): the handoff now belongs to this escalation and not to a newer one of the same call or another call, so a delayed activation of escalation 1 cannot overwrite escalation 2's `acc_call_live_key`. Otherwise it commits a no-op: `{changed: false, reason: "escalation_closed"}` for (a)-(c), `{changed: false, reason: "superseded"}` for (d), no field change, **no realtime ping**, one `AI Action Log` row. While active, the ticket also stores `acc_call_live_key = <call_key>:<n>` (Data, read-only, protected like `acc_call_live`), and a `live = false`, an unanswered mark or a reset changes ticket fields only when the stored keys are its own `<call_key>:<n>`, so a late clear or reset of escalation 1 cannot clear or overwrite escalation 2; a reset also revokes only escalation `n`'s grants ([desk-methods.md](desk-methods.md) §4). Recovery (`reset_after_recovery`) and termination (`live = false`, `mark_unanswered`) therefore invalidate the escalation for good.
- **Retired by a newer escalation.** `ticket.escalate` taking ownership for `(call_key, n)` clears a live key that names anything else, revokes that escalation's pending grants and audits it, in its own transaction ([desk-methods.md](desk-methods.md) §1). So a ticket is never `acc_call_live` for one escalation while owned by another.
- **Stale clearing:** a scheduled job every 5 minutes clears `acc_call_live` and `acc_call_live_key` on a ticket only for the escalation the key names: when `acc_call_live_since` is older than `max_call_ms` + 5 minutes, or when the AI Session whose `external_session_ref` is the key's `call_key` has ended or expired (idle or absolute). It locks the ticket row and re-reads the key before clearing, so a newer escalation activated meanwhile is left alone; each clear writes one `AI Action Log` row (`reason = call_live_stale_cleared`).
- Shown as the Desk form headline and the Desk list indicator (`doctype_list_js` `get_indicator`, works while HD Ticket has no Document States; render-tested, S2-3). The Helpdesk SPA lists are not modified (O-5).

## 7. Never

No e-mail (the `Alert` type plus an Email Queue backstop test asserting **no Email Queue row**, not only "nothing delivered"); no native `assign_to` on a live join (joining leaves assignment unchanged, R2 item 17; the only assignment is the native Front Desk rule applied to a callback ticket, Council C4, which must also leave no Email Queue row); no caller free text in any notification field or realtime payload.

## 8. Proof obligations

| Item | Owner |
|---|---|
| Inserted row has the §2 shape; Helpdesk hook did not rewrite `link`; no Email Queue row | S1-9 |
| The escalation transaction sends no `acc_call_escalation` ping; `set_call_live(live=true)` sends exactly one `waiting` ping per recipient with the request's epoch, after its commit, and none on a replay; `join_view` reports `preparing` between the two commits and `waiting` after | S1-9 |
| **Activation delayed through T30:** the T10 `set_call_live(true)` keeps failing past 30 s; T30's `renotify` finds `acc_call_live_key` empty, commits `not_live`, changes no row and publishes nothing; `join_view` stays `preparing`. When the activation finally commits, it sends the `waiting` pings; `request_grant` then succeeds. | S1-9 |
| **Delayed activation after a newer escalation:** escalation 1's `set_call_live(true)` fails; escalation 1 is recovered but its closure records (`reset-<ck>-1`, `live-<ck>-1-off`) have not committed; escalation 2 escalates (`acc_handoff_key` = `<ck>:2`) and activates (`acc_call_live_key` = `<ck>:2`), and Bob holds a pending grant on it; then escalation 1's activation retry arrives: refused as `superseded` (guard d), `acc_call_live_key` stays `<ck>:2`, no ping, one audit row; Bob's grant still validates. | S1-9 |
| **Gap between escalation 2's escalate commit and its activation:** escalation 1 was recovered but `reset-<ck>-1` is delayed (live key still `<ck>:1`); escalation 2's `ticket.escalate` commits: in the same transaction `acc_call_live_key` is cleared (audited `call_live_retired`) and escalation 1's pending grants are revoked. Until escalation 2 activates: `join_view` reports `preparing` for `<ck>:2`; `request_grant(T, ck, 1)` and `request_grant(T, ck, 2)` are refused `call_not_live`; `renotify` for 1 and for 2 is a no-op with no ping; `validate`/`complete` with an escalation-1 grant are refused `grant_superseded`; the delayed `reset-<ck>-1`, `live-<ck>-1-off` and `unanswered-<ck>-1` change none of escalation 2's fields. After activation every check passes for `<ck>:2` only. | S1-9 |
| **Slow responses, lost terminal (Desk, Sol round 11):** `join_view` takes 16 s per response and the escalation's `unanswered` event is lost: polls never overlap (a tick while a request is in flight is coalesced), and the **first negative response** after the close dismisses the toast and tombstones it. | S2-3 |
| **No eviction (Desk, Sol round 11):** the user closes the toast for K, then more than 200 other keys are tombstoned in the same page session, then a `waiting` for K arrives: no `join_view` request is issued and no toast appears. | S2-3 |
| **State table (Desk):** a unit test drives every row of the per-key state table of §5, including a negative answer with an old `seq` (applied) and a positive answer with an old `seq` (dropped). | S2-3 |
| **Response order (Desk, Sol round 10):** a re-notify `waiting` arrives and its `join_view` request is delayed; meanwhile the escalation closes without a delivered terminal event and the next polling recheck's response dismisses the toast (key tombstoned); then the delayed response (`waiting`, older sequence) arrives: it is dropped and **no toast** is recreated. Also: a user-closed toast is not reopened by a later `waiting` for the same key. | S2-3 |
| **Terminal before waiting (Desk):** for one key, `unanswered` is delivered before a delayed `waiting` (and, in a second run, `waiting` is delivered while its `join_view` request is in flight and `unanswered` arrives before the response): no toast is created. A `waiting` for an escalation whose `join_view` names another `(call_key, n)` creates no toast. An open toast whose escalation closes without a delivered terminal event closes at the first polling response after the close (polling interval 15 s plus the response time). | S2-3 |
| **Committed `ticket.escalate` replay:** a retry of escalation 1's `ticket.escalate` (same key) after escalation 2 took ownership returns the stored result and rewrites nothing: `acc_handoff_key` stays `<ck>:2`, nothing is retired, no grant revoked, no Notification Log row added. | S1-9 |
| **Sweep (ticket-keyed writes):** for each of `ticket.escalate` (replay), `set_call_live(true)`, `set_call_live(false)`, `renotify`, `mark_unanswered`, `reset_after_recovery`, `request_grant` with an old `(call_key, n)`, `handoff.validate`, `handoff.complete`, `handoff.release` and the stale-clear job, a retry for escalation 1 that lands after escalation 2 activated changes none of escalation 2's ticket fields, grants, Notification Log rows or toasts. | S1-9 |
| Desk panel in the gap: Join disabled on `preparing`, enabled on the `acc_call_state` ping or the 2 s re-read; toast only on the actionable ping | S2-2, S2-3 |
| **Late unanswered ping:** escalation 1 of a call on ticket T ends unanswered, but its `unanswered` ping is delayed; escalation 2 of the same call on T sends its `waiting` ping and the Desk shows toast `acc-call-T-<ck>-2`; then escalation 1's `unanswered` ping (`call_key` = `<ck>`, `n` = 1) arrives: toast `acc-call-T-<ck>-2` stays open and Join stays enabled; only a toast for `n` = 1, if still open, is dismissed. Server side: every published payload carries `call_key` and `n` | S1-9 (payloads), S2-3 (toast keying) |
| Desk bell click opens the Desk form on the pinned versions | S1-9 (gate) |
| SPA bell behaviour with an `Alert` row and empty document fields | UNVERIFIED, S2-3 (documented as observed) |
| `email_header` not rendered by the Desk bell or the SPA | UNVERIFIED, S1-9 |
| Disabled-notification staff excluded and counted out of `live_recipients` | S1-9 |
| Non-empty recipient set for every stored category and the safety flag (A-5) | S1-9; P-17 on Preview |
| Callback ticket after an unanswered or no-recipient recovery: flagged, assigned once by the native Front Desk rule, one `ToDo`, no Email Queue row | S1-9 |
| Dedupe under concurrency (two escalation paths, one recipient) | S1-9 |
| `acc_call_live` refused for every writer outside the runtime; stale job | S1-9 |
| **Late activation, rollback case:** the `set_call_live(true)` attempt fails inside its transaction (fault injected after the lock), so nothing commits; `reset_after_recovery` (and, in a second run, `set_call_live(false)` at the end) commits; the `true` attempt is retried with the same key and now runs for the first time: a committed no-op (`escalation_closed`), `acc_call_live` stays 0, no `acc_call_escalation` or `acc_call_state` ping (patched `publish_realtime` fails the test if called), one audit row. | S1-9 |
| **Late activation, committed-response-loss case:** the `true` attempt commits and pings, but its response is dropped; the clear commits; the retry with the same key is a journal replay: it returns the stored result and changes no field (`acc_call_live` stays 0) and sends **no** second ping. | S1-9 |
| A late `false` or reset for escalation 1 does not clear or overwrite escalation 2 (keys `acc_call_live_key`, `acc_handoff_key`). | S1-9 |
| Unanswered state survives the ticket being opened | S1-9 |
