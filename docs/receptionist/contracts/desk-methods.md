# Frappe methods for the call (contract `acc-receptionist/1`)

Every method here goes through `@ai_method(roles, methods, fields, ...)` and the boundary (`boundary.py`), never a bare `frappe.whitelist`. Errors use the boundary envelope (`{"message": {"status", "code"}}`; the reason is only in `AI Action Log`), as everywhere in docs/12. Each implementing PR adds its methods to `boundary.PUBLISHED_METHODS`, to the docs/12 §2.1 method table and to `ai_call_center/tests/support.py` together: `tests/test_docs12_oc13.py` binds the three, so this contract does **not** add them to docs/12 §2.1 ahead of the code.

## 1. Existing methods, unchanged

| Method | Use in the call |
|---|---|
| `handoff.request_grant(ticket_id, call_key, n)` | staff Join from the Desk panel. **Gains** (S1-9, Sol round 9): the client sends the `call_key` and `n` it is joining, taken from `call_panel.join_view` (or the toast that `join_view` confirmed), never derived by the server from the ticket's current state. Under the HD Ticket row lock the server requires `join_eligible(ticket, call_key, n)` (§4 "Escalation ownership"); otherwise `409 conflict` (`call_not_live`). The grant records that `call_key` and `escalation` `n`. **The claim is scoped to the escalation** (Sol round 5): "one live grant per call" (`_live_grant_of_other_user`) counts only pending, unexpired grants of the same session **and** the same `(call_key, n)`. |
| `handoff.release(ticket_id, grant_id)` | staff leaves before admission (panel Leave, failed join, `pagehide`) |
| `handoff.list_pending`, `handoff.validate`, `handoff.complete` | worker admission (docs/12 §1.10). **Gains** (S1-9): the grant check (`handoff.check`) requires `join_eligible(ticket, grant.call_key, grant.n)` under the ticket lock and that the grant's `escalation_operation` is the ticket's pending handoff operation (today only the session is compared); otherwise `403 policy_refused` (`grant_superseded`). `complete` evaluates it in its own transaction, so a change between validate and complete is caught. `list_pending` lists only grants for which `join_eligible` holds. |
| `ticket.escalate` | model tool; its committed result **gains** `live_recipients` (integer count, no names) for `warm_transfer` requests so the worker can recover at once when it is 0 (S1-9). It **gains** an optional `category` (the stored ticket type, [expected-records.md](expected-records.md) §1; S3-2). Every ticket it creates goes to Front Desk (Council C1). For a `warm_transfer` it **takes ownership** of the ticket for `(call_key, n)` in its own transaction, under the HD Ticket row lock: it writes `acc_handoff_key = <call_key>:<n>` with the handoff fields and, if `acc_call_live_key` is set to anything other than `<call_key>:<n>` (an earlier escalation of this call whose reset is delayed, or another call), **retires** it in the same transaction: clears `acc_call_live`, `acc_call_live_since` and `acc_call_live_key`, revokes the pending grants recorded for that old `(call_key, n)` (reason `superseded`), and writes one `AI Action Log` row (`reason = call_live_retired`, old and new keys). No ping is sent for the retired escalation; its open toasts close by the Desk rules of [notifications.md](notifications.md) §5 (escalation ownership, §4; S1-9). |
| `ticket.create_ticket` | model tool; **gains** an optional `request` object (room stay or dining, [expected-records.md](expected-records.md) §2; S3-1). Every ticket goes to Front Desk. |
| `ticket.assign_ticket` | refuses `Billing`, `Clinical Escalations` and `Privacy Review` (`policy_refused`, `team_not_routable`; S3-2) |
| `calls.log_call` | kept; refuses with `call_already_logged` once `calls.start_call_log` created the session's row |
| `session.end_session` | unchanged; revokes pending grants (`session_ended`). The worker calls it **last** in an `ended` row, after every other session-bound write of the call is confirmed or has exhausted its retries ([call-state.md](call-state.md) §4 "Finalization"); for a call that never connected only if the AI Session was started |

## 2. Staff methods (Desk call panel)

Module `ai_call_center.api.call_panel` (new). Roles `Agent`, `Agent Manager` (`handoff.STAFF_ROLES`). Each starts with `handoff.staff_refusal(user, fresh=False)` and `handoff.ticket_permitted(user, ticket_id)`; a ticket the user may not see, a missing ticket and a ticket with no call are one identical `404 not_found`.

| Method | HTTP | Request | Success data | Refusals (code, audited reason) |
|---|---|---|---|---|
| `call_panel.join_view` | GET | `ticket_id` (1-140) | `ticket_id`, `subject`, `status`, `priority`, `team`, `customer` (through the caller's own read permissions; the former server helper `handoff.join_view` was removed in S2-10), `display_name`, `call` = `{phase: "preparing" \| "waiting" \| "transferred" \| "none", call_key, n, admitted: bool}`. `call_key` and `n` name the escalation in `acc_handoff_key` (null for `none`); `admitted` = the caller is the staff member of the current admission. `waiting`: `join_eligible(ticket, call_key, n)` (§4); `preparing`: that escalation is owned (`acc_handoff_key`) and its live transfer is pending, but it is not yet activated (Join not allowed); `transferred`: its admission completed. The Desk sends exactly this `call_key` and `n` with `request_grant` ([notifications.md](notifications.md) §2) | 403 `forbidden` (`staff_not_authorized`); 404 `not_found` (`ticket_not_visible`, `no_call`) |
| `call_panel.join_config` | GET | none | `room_token_path`, `call_action_path` (same-origin paths from site config `ai_call_center_worker_path`, default `/acc-worker`, plus `/handoff/room-token` and `/handoff/call-action`), `livekit_url` (site config `ai_call_center_livekit_url`, `wss://` only) | 403 `forbidden`; 404 `not_found` (`not_configured`) |
| `call_panel.issue_capability` | POST | `ticket_id` (1-140), `action` (`hold` \| `resume` \| `return_to_ai` \| `hang_up`), `epoch` (integer 1-1000000) | `capability` (returned once), `expires_at` (RFC3339), `action` | 403 `forbidden` (`staff_not_authorized`, `not_admitted_staff`); 404 `not_found`; 409 `conflict` (`call_not_transferred`); 429 `rate_limited`; 400 field errors. Gates in [hold-capability.md](hold-capability.md) §2. |

- `join_view` and `join_config` replace the `www/ai-call-center/join` page's server data (S1-9); the page itself was removed in S2-10 (`www/ai-call-center/join.html`, `join.py` and `public/js/staff_join.js`), and `handoff.join_config`/`handoff.join_csp` went with it.
- `issue_capability` is unkeyed (a capability is single-use and short-lived; a lost response is answered by asking again). It writes one `AI Action Log` row per issue with names only.
- `handoff.join_url(ticket)` changes to the Desk form, relative `/app/hd-ticket/<name>` (S1-9).

## 3. Worker endpoints the Desk panel calls (not Frappe methods)

| Endpoint | Body | Contract |
|---|---|---|
| `POST <worker_path>/handoff/room-token` | `{"handoff_token", "ticket_id"}` (existing, `handoff_endpoint.py`) | refused unless the call state allows admission (rows A01, A02, G07) |
| `POST <worker_path>/handoff/call-action` | `{"capability"}` | [hold-capability.md](hold-capability.md) §4; origin, key and single-process rules in §7 |

## 4. Trusted-runtime methods (worker supervisor)

Role `AI Trusted Runtime` only, `runtime_only=True`, bound `X-AI-Session` this runtime started (the same rules as `calls.log_call`, docs/12 §2.3). The receptionist credential is refused. Keyed methods take an `Idempotency-Key`; the key forms below make retries safe.

| Method | Keyed (kind) | Request | Effect | Called by (call-state effect) |
|---|---|---|---|---|
| `handoff.reset_after_recovery` | yes (`handoff.reset`), key `reset-<call_key>-<escalation n>` | `ticket_id`, `n` (the escalation it resets), `reason` (`no_recipients` \| `unanswered` \| `staff_left` \| `hold_limit` \| `returned_to_ai`) | **Escalation-scoped (Sol round 4, finding 2).** A reset can arrive late (its first attempt failed and the worker retries it after escalation `n + 1` already started), so it must touch escalation `n` only. In one transaction, under the HD Ticket row lock (the lock `calls.set_call_live` and `call_notify.mark_unanswered` take first): (1) **record the closure** of escalation `n` (the committed operation with key `reset-<call_key>-<n>` is the closure record that the activation guard of [notifications.md](notifications.md) §6 reads); (2) **revoke only the pending grants of escalation `n`**: grants carry `call_key` and `escalation` `n` (below), so the filter is `session` + `escalation = n` + `status = pending`, reason `recovery`. The claim (one live grant per call) is a pending grant, so this releases the claim of escalation `n` only; a pending grant of a later escalation survives. The session-wide `revoke_for_session` is no longer used here (it stays for `end_session` and a completed handoff); (3) **ticket fields only if they still belong to `n`**: if `acc_handoff_key` (or `acc_call_live_key`, when set) names `<call_key>:<m>` with `m > n`, or another call key, the reset changes no ticket field, assigns nothing and returns `changed: false` (`reason: "superseded"`); otherwise, inside `ticket_guard.ai_ticket_write()`, set `ai_last_operation`, clear `acc_call_live` and `acc_call_live_key`, and set the handoff fields by reason. **`unanswered`, `no_recipients`** (a failed live handoff, Council C4): flag the callback, `ai_handoff_type = "callback"`, `ai_handoff_status = "requested"` (status stays `Open`), then apply the Front Desk team's native assignment rule once (round robin, one native `ToDo`; [expected-records.md](expected-records.md) §3). **`staff_left`, `hold_limit`, `returned_to_ai`**: set `ai_handoff_status` to empty (no pending live handoff). Audit `allowed_diff = {ai_handoff_status: [previous, new], ai_handoff_type: [previous, new], reason}`. A ticket already in the target state is a committed no-op (`changed: false`); a callback ticket that already has an open `ToDo` is not assigned again. A ticket not of this session is 403 `policy_refused` (`ticket_out_of_scope`). No §4 event. | `frappe.reset_after_recovery:<reason>` |
| `call_notify.renotify` | yes (`call_notify.renotify`), key `renotify-<call_key>-<escalation n>` | `ticket_id`, `n`, `epoch` (the current room-metadata epoch, carried by the ping); under the ticket lock it acts only if `join_eligible(ticket, call_key, n)` holds (§4), else a committed no-op `not_live` with no ping ([notifications.md](notifications.md) §3) | [notifications.md](notifications.md) §3 | `frappe.renotify` |
| `call_notify.mark_unanswered` | yes (`call_notify.unanswered`), key `unanswered-<call_key>-<escalation n>` | `ticket_id`, `reason` (`unanswered` \| `guest_left`) | [notifications.md](notifications.md) §4 | `frappe.mark_unanswered`, `frappe.mark_unanswered_if_pending` |
| `calls.set_call_live` | yes (`calls.set_call_live`), key `live-<call_key>-<escalation n>-<on\|off>` | `ticket_id`, `live` (bool), `n` (escalation number), `epoch` (integer ≥ 1, the room-metadata epoch of the T10 state; required when `live`) | [notifications.md](notifications.md) §6; `live = true` activates only while escalation `n` of this `call_key` is still pending **and** the ticket's `acc_handoff_key` is `<call_key>:<n>`, under the ticket row lock ("Activation guard"; otherwise a committed no-op `escalation_closed` or `superseded` with no ping); `live = false` clears only when `acc_call_live_key` is `<call_key>:<n>`; when it activates, after its own commit, it sends the **actionable** realtime pings of [notifications.md](notifications.md) §2 (the escalation transaction sends none) | `frappe.call_live_set` (T10, after the worker committed the state), `frappe.call_live_clear` |
| `calls.start_call_log` | yes (`calls.start_call_log`), key `start-<call_key>` | `direction`, `started_at` | [call-logs.md](call-logs.md) §3 | `frappe.call_log_start` |
| `calls.end_call_log` | yes (`calls.end_call_log`), key `end-<call_key>` | `started_at` (required; the connect time, for the lost-start repair), `ended_at`, `status`, `outcome`, `summary`, `ticket_id?`, `staff_user?` | [call-logs.md](call-logs.md) §4 | `frappe.call_log_end` |
| `calls.record_call_event` | no (dedupe on `call_key` + `seq`) | `event`, `seq`, `at`, `data` | [events.md](events.md) §3 | every audit name in the table that is a lifecycle event |
| `calls.store_transcript` | yes (`calls.store_transcript`), key `transcript-<call_key>` | [transcripts.md](transcripts.md) §4 | [transcripts.md](transcripts.md) | `frappe.store_transcript` |

"Escalation n" is the call's escalation count (1 or 2), so the second escalation of a call gets its own keys.

**Escalation ownership fields on HD Ticket** (protected like `acc_call_live`, [notifications.md](notifications.md) §6): `acc_handoff_key` (`<call_key>:<n>` of the escalation that owns the ticket's handoff; written only by `ticket.escalate`, left in place after the escalation closes) and `acc_call_live_key` (`<call_key>:<n>` while that escalation is activated). **Invariant:** `acc_call_live_key` is empty or equal to `acc_handoff_key`. It holds because the only writer that sets the live key (`set_call_live(true)`) requires `acc_handoff_key = <call_key>:<n>`, every other writer only clears it, and `ticket.escalate` retires a live key that does not match the ownership it takes, in the same transaction.

**One predicate (Sol round 9).** `join_eligible(ticket, call_key, n)` is true exactly when (1) `acc_handoff_key = <call_key>:<n>`; (2) `acc_call_live = 1` and `acc_call_live_key = <call_key>:<n>`; (3) the AI Session whose `external_session_ref` is `call_key` is active (not ended, not expired); (4) the ticket's pending handoff (`handoff.pending_handoff`) is a live transfer of that session's escalation `n` (so it is false once the call is `transferred`, closed or replaced). It is the only rule for "may someone join this escalation now". Users: `call_panel.join_view` (phase `waiting`; read without lock, advisory), and, under the HD Ticket row lock, `handoff.request_grant`, `handoff.check` (validate, complete, `list_pending`), `call_notify.renotify` and every `waiting` publish (`set_call_live(true)` evaluates it after its own write, before publishing after commit).

**Scoped writes.** Every write keyed by the ticket that concerns one escalation takes the HD Ticket row lock and acts only for its own `(call_key, n)`: activation requires `acc_handoff_key = <call_key>:<n>` (else `superseded`) and the closure guard; re-notify requires `join_eligible`; `set_call_live(false)`, the stale-clear job and a reset clear the live key only if it is `<call_key>:<n>`; a reset changes handoff fields only while `acc_handoff_key` is `<call_key>:<n>` and revokes only grants of `(call_key, n)`; `mark_unanswered` changes only its own Notification Log rows; `handoff.complete` goes through `handoff.check`; `handoff.release` revokes only the caller's own named grant. A retry of an earlier escalation landing after a newer one is therefore a no-op. `ticket.escalate` itself is keyed and journaled: a replay returns the stored result and rewrites nothing (it does not retire anything again).

**Ticket scope.** Every runtime method that takes `ticket_id` accepts only a ticket that a committed `AI Operation` of the bound session targets (the `calls._ticket_in_session` rule); any other ticket is 403 `policy_refused` (`ticket_out_of_scope`), identically for a missing one.

## 4a. Caller's name and callback number (S1-4c G1, server part)

Owner decision 2026-12-22 (PR G): the AI may take a name and number from an **unverified** caller, for a requested
callback only. This is the server contract that the worker (G2) must use. G1 adds no worker code.

**`ticket.set_callback_details`** (`ai_call_center.api.ticket.set_callback_details`, `POST`, keyed, `session=REQUIRED`,
`runtime_only`):

- Caller: `AI Trusted Runtime` only, with the `X-AI-Session` it started. A conversational principal (`AI Receptionist`,
  `AI Automation`, or the configured receptionist user) is refused even when it also holds the runtime role.
- Request body: `ticket_id` (1-140), `name`, `number`. Send the values in the body only, with an `Idempotency-Key`
  header (1-128 printable ASCII). Nothing in the URL: `name` and `number` are `body_only`, so a value in the query
  string is refused (400 `invalid_request`) before anything runs.
- `name`: 1-80 characters after trimming and collapsing spaces; letters and combining marks, the space, a straight
  apostrophe `'` (a curly one is folded to it), `.` and `-`; at least one letter; no digits, no `@`, no `://`, no
  `www.`, no dot followed by `com`, `net`, `org`, `io`, `co`, `uk`, `info` or `biz`. `J.Smith` and `St.John` are
  accepted. Refused as `invalid_request` (400, reason `name_invalid`). Shapes such as `ayla.app` are accepted on purpose:
  only the known endings above are refused, not every web address.
- `number`: an optional leading `+` and 7-15 digits; spaces, `-`, `(` and `)` are dropped first; stored in that
  normalised form. Refused as `invalid_request` (400, reason `number_invalid`).
- Success: `200`, `status: committed`, `data: {ticket_id, saved: true}`. The same key with the same values replays the
  stored result. The same key with other values is `409 idempotency_conflict` (reason `request_mismatch`, audit only).
- Refused as `403 policy_refused` (the reason stays on the server, never in the body): `ticket_out_of_scope` (not a
  ticket of this session), `session_verified` (the session was verified at any time), `not_requested_callback`
  (`ai_callback` is not 1, `ai_handoff_type` is not `callback`, or `ai_handoff_status` is not `requested`),
  `ticket_not_open` (resolved or closed), `callback_details_already_saved`.
  The ticket's status, callback flags and `acc_callback_details_at` are read in the locking read itself (`SELECT ...
  FOR UPDATE`), so a change committed while the request waited for the lock is seen with `innodb_snapshot_isolation`
  OFF; with it ON the same case answers a retryable `409 operation_in_progress`, and the retry is then refused.
- **One save per ticket, ever.** Any earlier committed save on the ticket, in any session and with any values, refuses
  every later save with `callback_details_already_saved`, including a save of the same values under a new key. The
  worker retries a lost response with the SAME key. A reopened ticket does not get the values back.
- Nothing is saved on a refusal, and nothing is saved when the write fails (the operation rolls back, `500`).
- Storage: three `HD Ticket` fields, `acc_callback_name`, `acc_callback_number`, `acc_callback_details_at`, at
  **permission level 8** (the coordinator-approved deviation from the spec's level 9: level 8 is read and written natively
  only by System Manager, Agent and Agent Manager, so no customer role (`HD Customer`, `HD Customer Manager`) and no
  Nod role (`AI Team Supervisor`, `AI Operations Manager`) reads them; no DocPerm, role or nod_access grant changed).
  Read-only, no copy, not in list view, global search or print. A direct field update (no `save`, so no Version row,
  no assignment, no e-mail, no realtime ping). No Contact, Customer or Lead is read or created.
- Merge: Helpdesk's `merge_ticket` (`hd_ticket/api.py`, agent only) copies the source's comments, communications and
  files to the target and none of the callback fields; the source keeps its values and is closed as before.
- Staff cannot change the values. Agent, Agent Manager and System Manager have level 8 write, but `ticket_guard`
  refuses every change to these fields outside this method, for every user, by `save` and by `frappe.client.set_value`.
  The fields therefore never look confirmed by a staff edit.
- Who is staff here: Helpdesk v16.3.0 `is_agent()` is true for Administrator, for an active HD Agent record, or for the
  Agent and Agent Manager roles. A System Manager is staff for these fields only WITH an HD Agent record; without one it
  is refused the ticket altogether (no read, no values). Nod roles and customer roles read nothing (level 8 is not
  theirs).
- Deletion: `ticket_guard.ticket_on_trash` empties the three fields on the document object before Frappe writes its
  `Deleted Document` copy, so a deleted ticket keeps neither value. The route that deletes such a ticket is Helpdesk's
  `delete_ticket` (Administrator only, `force=True`). Other staff cannot delete it: Frappe's own delete without force
  raises `LinkExistsError` after `on_trash`, because `AI Operation.target_name` links to the ticket (existing behaviour),
  and the stored values stay in the database. That is unchanged by G1.
- Split: `api.split_ticket` (Helpdesk) copies the ticket and inserts the copy; the insert carries the AI fields and is
  refused by `ticket_validate`, so no second ticket carries the values.
- The journal and the audit: the operation fingerprint and payload carry only HMAC-SHA256 digests of the normalised
  values (`AI Settings.pepper_secret`, domain-separated per field); the operation result and the audit `allowed_diff`
  carry `true`/`false` only; no event row is written. A refused or invalid request writes no Error Log row with a value.
- Limitations (not closed by G1, owner to decide): (1) an administrator's own e-mail template, print format, webhook or
  report that names these fields would send or show them; G1 adds no such template, and no ACC path sends them. (2) An
  open ticket form does not refresh when the details arrive. Any full save from a form opened before the details arrived
  is refused with 403 (`ticket_guard`: the stale copy of the read-only fields differs from the stored values) until the
  form is reloaded; the save is not lost silently. This applies to every save of that ticket, not only to a callback
  change. Not tested by a bench test in G1.
- **L-68** (closed): the retention job of this section does not erase `Access Log`, where Frappe keeps the filter of an
  export. A `before_insert` hook (`callback_details.mask_access_log`) replaces the whole filter text by a fixed marker
  when it names `acc_callback_name` or `acc_callback_number`, and patch `mask_callback_access_log_filters` does the same
  once for older rows. The audit row itself is kept. Until Frappe's scheduled `save_to_db` inserts it (every 15
  minutes), the raw filter still waits in Redis' deferred-insert queue. Tested: `TestAccessLogCallbackFilters`
  (`test_s1_4c_g1_callback_details.py`).
- **Still open** (copies that neither the retention job nor the marker reaches): a list filter a user saved
  (`__UserSettings`), saved views and reports that name these fields, the printed report HTML that `Access Log` keeps in
  its `page` field, and an exported file itself.
- Retention: a daily job (`callback_details.purge`, as `management.sweep_proposals`: a fresh transaction per ticket)
  empties the three fields 30 days after saving, or 7 days after the ticket is resolved, whichever is first (a resolved
  ticket is one whose status is in an `HD Ticket Status` of category `Resolved`; its time is `resolution_date`, or
  `modified` when that is empty). Per ticket: the expiry is re-checked by a locking read with `FOR UPDATE NOWAIT`, so a
  ticket reopened after the listing is kept; a ticket that cannot be locked at once is skipped, logged by exception
  class only, and caught by the next run; the job commits once per ticket cleared. For each ticket cleared, the erasure
  and one count-only `AI Action Log` row (`action` `ticket.callback_details_purge`, details `tickets_cleared` = 1, no
  ticket name, no value) are written in ONE transaction and committed together: a row exists exactly when its ticket was
  erased, and a rolled-back ticket has neither. Outcomes per due ticket: erased; kept (no longer due when re-checked);
  locked (MariaDB answers `NOWAIT` with error 1205, raised by Frappe as `QueryTimeoutError`; a deadlock or "record has
  changed", 1213 or 1020, `QueryDeadlockError`, counts the same): that ticket's transaction is rolled back, a WARNING
  line is written, the run goes on with the next ticket, and the next run catches it; any other failure (rolled back
  alone, counted). When any other failure happened, one ERROR line is written with the counts and the exception class
  name only, and if NONE was erased the job raises `PurgeFailed` (no cause, no ticket name, no value in the message), so
  the scheduler marks the run Failed. When tickets were due, NONE was erased and only locks or deadlocks happened, one
  ERROR line with counts only is written and the job does not raise. Log lines carry no ticket name and no value. With
  developer mode on, the stored error of a failed run also holds local variables, so ticket numbers (never a name or
  number of a caller) appear in it.

| Check | Where | Test |
|---|---|---|
| Runtime role only; receptionist refused | `api/ticket.py` `set_callback_details` decorator (`roles`, `runtime_only`) | `test_s1_4c_g1_callback_details.py` role tests |
| Refusals by reason | `api/ticket.py` `set_callback_details` / `execute`; reason in the one audit row | `test_refusals_leave_no_details_and_name_their_reason` and siblings |
| Shape (`name_invalid`, `number_invalid`) before the claim | `callback_details.name_field`, `number_field` | `test_name_shape_is_checked_on_the_function`, `test_number_shape_is_checked_on_the_function` |
| Level 8 reads per role (form, API, report, export, search, Insights) | `ticket_setup.custom_fields` | `test_s1_4c_g1_level_eight_reads.py` |
| Only the three staff roles hold level 8 | Custom DocPerm rows of `HD Ticket` | `test_only_the_staff_roles_hold_level_eight_on_ticket` |
| Staff cannot change the values | `ticket_guard.ticket_validate` | `test_staff_cannot_change_the_values_by_save_or_set_value` |
| Deletion and split | `ticket_guard.ticket_on_trash`, `ticket_validate` | `test_helpdesk_delete_keeps_no_value_in_deleted_document`, `test_a_refused_native_delete_keeps_the_stored_values`, `test_split_copy_carries_no_value`, `test_the_three_fields_alone_refuse_an_insert` |
| Canary (no raw value in any stored row or Error Log) | all of the above | `test_canary_is_in_the_three_fields_and_nowhere_else`, `test_refused_and_invalid_requests_leave_no_value_in_error_log` |

## 5. Roles summary

| Principal | May call |
|---|---|
| Staff (`Agent`, `Agent Manager`, active HD Agent, ticket write, no AI role, not `Administrator`) | §2, `handoff.request_grant`, `handoff.release` |
| `AI Trusted Runtime` (worker) | §4, the existing runtime methods |
| `AI Receptionist` (the model's credential) | `ticket.escalate` and the other existing model tools only; never §2 or §4 |
| `Flow User`, the management roles (`AI Team Supervisor`, `AI Operations Manager`), `AI Automation`, MCP principals, website users, guests | none of these methods |

## 6. Proof obligations

| Item | Owner |
|---|---|
| §2 methods: role, `staff_refusal`, `ticket_permitted`, identical 404, AI-role request gate, CSRF on a login session | S1-9 (`join_view`, `join_config`), S1-6 (`issue_capability`) |
| `reset_after_recovery`: grants revoked in the same transaction, status reset or callback flag audited, native assignment applied once for a callback, idempotent replay, ticket scope | S1-4 server part with S1-9 |
| **Delayed reset:** escalation 1 is recovered and its `reset-<ck>-1` attempt fails; escalation 2 starts (`acc_call_live_key` and `acc_handoff_key` = `<ck>:2`) and a staff member holds a pending grant (the claim) for it; then the `reset-<ck>-1` retry commits. Assert: the closure of escalation 1 is recorded; escalation 2's pending grant and claim survive (still `pending`, same staff); `ai_handoff_type`, `ai_handoff_status`, `acc_call_live`, `acc_call_live_key` and `acc_handoff_key` are unchanged; no ToDo is created; the response is `changed: false`, `superseded`. A grant of escalation 1 still pending at that time is revoked. | S1-9 (with S1-4) |
| **Stale grant before the reset retry**, in this order: escalation 1 of a call is recovered while Alice holds a pending grant for it, and `reset-<ck>-1` has not yet committed; escalation 2 starts on the same call. (1) Bob claims escalation 2 and is **not** refused `claimed_by_other` (Alice's grant is of escalation 1); his grant stays **pending**. (2) `handoff.list_pending` includes Bob's grant and omits Alice's. (3) `handoff.validate` and `handoff.complete` with Alice's old grant are both refused with HTTP `403 policy_refused`, audited reason `grant_superseded`. (4) The delayed `reset-<ck>-1` retry commits and revokes **only** Alice's grant; Bob's grant is still pending. (5) Bob's grant validates and completes. (Completion revokes every other pending grant of the session, `handoff_completed`, `handoff.py:226`, which is why the reset must come before it.) | S1-9 |
| Method table, `PUBLISHED_METHODS` and `support.py` updated together | each implementing PR |
| `live_recipients` in the `ticket.escalate` result | S1-9 |
