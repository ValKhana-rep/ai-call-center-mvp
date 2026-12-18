# Frappe methods for the call (contract `acc-receptionist/1`)

Every method here goes through `@ai_method(roles, methods, fields, ...)` and the boundary (`boundary.py`), never a bare `frappe.whitelist`. Errors use the boundary envelope (`{"message": {"status", "code"}}`; the reason is only in `AI Action Log`), as everywhere in docs/12. Each implementing PR adds its methods to `boundary.PUBLISHED_METHODS`, to the docs/12 §2.1 method table and to `ai_call_center/tests/support.py` together: `tests/test_docs12_oc13.py` binds the three, so this contract does **not** add them to docs/12 §2.1 ahead of the code.

## 1. Existing methods, unchanged

| Method | Use in the call |
|---|---|
| `handoff.request_grant(ticket_id)` | staff Join from the Desk panel. **Gains** (S1-9): the grant records `call_key` and `escalation` (`n`), read under the ticket lock from the ticket's `acc_call_live_key`; a ticket whose `acc_call_live_key` is empty (no live escalation yet, or already closed) is refused `409 conflict` (`call_not_live`), which is also what the panel's `preparing` phase avoids. **The claim is scoped to the current escalation** (Sol round 5, finding 2): "one live grant per call" (`_live_grant_of_other_user`) counts only pending, unexpired grants of the same session **and** the same `(call_key, n)`; a grant left pending from an earlier escalation of the call does not block a claim on the current one. |
| `handoff.release(ticket_id, grant_id)` | staff leaves before admission (panel Leave, failed join, `pagehide`) |
| `handoff.list_pending`, `handoff.validate`, `handoff.complete` | worker admission (docs/12 §1.10). **Gains** (S1-9): the grant check (`handoff.check`) also requires that the grant's `(call_key, n)` equals the ticket's current `acc_call_live_key` and that its `escalation_operation` equals the ticket's pending handoff operation (today only the session is compared); otherwise `403 policy_refused` (`grant_superseded`). `list_pending` lists only grants of the current `(call_key, n)`. |
| `ticket.escalate` | model tool; its committed result **gains** `live_recipients` (integer count, no names) for `warm_transfer` requests so the worker can recover at once when it is 0 (S1-9). It **gains** an optional `category` (the stored ticket type, [expected-records.md](expected-records.md) §1; S3-2). Every ticket it creates goes to Front Desk (Council C1). For a `warm_transfer` it **writes** `acc_handoff_key = <call_key>:<n>` with the handoff fields (escalation ownership, §4; S1-9). |
| `ticket.create_ticket` | model tool; **gains** an optional `request` object (room stay or dining, [expected-records.md](expected-records.md) §2; S3-1). Every ticket goes to Front Desk. |
| `ticket.assign_ticket` | refuses `Billing`, `Clinical Escalations` and `Privacy Review` (`policy_refused`, `team_not_routable`; S3-2) |
| `calls.log_call` | kept; refuses with `call_already_logged` once `calls.start_call_log` created the session's row |
| `session.end_session` | unchanged; revokes pending grants (`session_ended`). The worker calls it **last** in an `ended` row, after every other session-bound write of the call is confirmed or has exhausted its retries ([call-state.md](call-state.md) §4 "Finalization"); for a call that never connected only if the AI Session was started |

## 2. Staff methods (Desk call panel)

Module `ai_call_center.api.call_panel` (new). Roles `Agent`, `Agent Manager` (`handoff.STAFF_ROLES`). Each starts with `handoff.staff_refusal(user, fresh=False)` and `handoff.ticket_permitted(user, ticket_id)`; a ticket the user may not see, a missing ticket and a ticket with no call are one identical `404 not_found`.

| Method | HTTP | Request | Success data | Refusals (code, audited reason) |
|---|---|---|---|---|
| `call_panel.join_view` | GET | `ticket_id` (1-140) | `ticket_id`, `subject`, `status`, `priority`, `team`, `customer` (through the caller's own read permissions, as `handoff.join_view`), `display_name`, `call` = `{phase: "preparing" \| "waiting" \| "transferred" \| "none", admitted: bool}` (`admitted` = the caller is the staff member of the current admission). `preparing`: a live escalation of an open call is committed but `acc_call_live` is not yet set, i.e. the worker has not yet committed T10 (Join not yet allowed); `waiting`: `acc_call_live = 1` for this ticket ([notifications.md](notifications.md) §2 "Realtime") | 403 `forbidden` (`staff_not_authorized`); 404 `not_found` (`ticket_not_visible`, `no_call`) |
| `call_panel.join_config` | GET | none | `room_token_path`, `call_action_path` (same-origin paths from site config `ai_call_center_worker_path`, default `/acc-worker`, plus `/handoff/room-token` and `/handoff/call-action`), `livekit_url` (site config `ai_call_center_livekit_url`, `wss://` only) | 403 `forbidden`; 404 `not_found` (`not_configured`) |
| `call_panel.issue_capability` | POST | `ticket_id` (1-140), `action` (`hold` \| `resume` \| `return_to_ai` \| `hang_up`), `epoch` (integer 1-1000000) | `capability` (returned once), `expires_at` (RFC3339), `action` | 403 `forbidden` (`staff_not_authorized`, `not_admitted_staff`); 404 `not_found`; 409 `conflict` (`call_not_transferred`); 429 `rate_limited`; 400 field errors. Gates in [hold-capability.md](hold-capability.md) §2. |

- `join_view` and `join_config` replace the `www/ai-call-center/join` page's server data (S1-9); the page itself is removed in S2-10.
- `issue_capability` is unkeyed (a capability is single-use and short-lived; a lost response is answered by asking again). It writes one `AI Action Log` row per issue with names only.
- `handoff.join_url(ticket)` changes to the Desk form, relative `/app/hd-ticket/<name>` (S1-9).

## 3. Worker endpoints the Desk panel calls (not Frappe methods)

| Endpoint | Body | Contract |
|---|---|---|
| `POST <worker_path>/handoff/room-token` | `{"handoff_token", "ticket_id"}` (existing, `handoff_endpoint.py`) | refused unless the call state allows admission (rows A01, A02, G07) |
| `POST <worker_path>/handoff/call-action` | `{"capability"}` | [hold-capability.md](hold-capability.md) §4 |

## 4. Trusted-runtime methods (worker supervisor)

Role `AI Trusted Runtime` only, `runtime_only=True`, bound `X-AI-Session` this runtime started (the same rules as `calls.log_call`, docs/12 §2.3). The receptionist credential is refused. Keyed methods take an `Idempotency-Key`; the key forms below make retries safe.

| Method | Keyed (kind) | Request | Effect | Called by (call-state effect) |
|---|---|---|---|---|
| `handoff.reset_after_recovery` | yes (`handoff.reset`), key `reset-<call_key>-<escalation n>` | `ticket_id`, `n` (the escalation it resets), `reason` (`no_recipients` \| `unanswered` \| `staff_left` \| `hold_limit` \| `returned_to_ai`) | **Escalation-scoped (Sol round 4, finding 2).** A reset can arrive late (its first attempt failed and the worker retries it after escalation `n + 1` already started), so it must touch escalation `n` only. In one transaction, under the HD Ticket row lock (the lock `calls.set_call_live` and `call_notify.mark_unanswered` take first): (1) **record the closure** of escalation `n` (the committed operation with key `reset-<call_key>-<n>` is the closure record that the activation guard of [notifications.md](notifications.md) §6 reads); (2) **revoke only the pending grants of escalation `n`**: grants carry `call_key` and `escalation` `n` (below), so the filter is `session` + `escalation = n` + `status = pending`, reason `recovery`. The claim (one live grant per call) is a pending grant, so this releases the claim of escalation `n` only; a pending grant of a later escalation survives. The session-wide `revoke_for_session` is no longer used here (it stays for `end_session` and a completed handoff); (3) **ticket fields only if they still belong to `n`**: if `acc_handoff_key` (or `acc_call_live_key`, when set) names `<call_key>:<m>` with `m > n`, or another call key, the reset changes no ticket field, assigns nothing and returns `changed: false` (`reason: "superseded"`); otherwise, inside `ticket_guard.ai_ticket_write()`, set `ai_last_operation`, clear `acc_call_live` and `acc_call_live_key`, and set the handoff fields by reason. **`unanswered`, `no_recipients`** (a failed live handoff, Council C4): flag the callback, `ai_handoff_type = "callback"`, `ai_handoff_status = "requested"` (status stays `Open`), then apply the Front Desk team's native assignment rule once (round robin, one native `ToDo`; [expected-records.md](expected-records.md) §3). **`staff_left`, `hold_limit`, `returned_to_ai`**: set `ai_handoff_status` to empty (no pending live handoff). Audit `allowed_diff = {ai_handoff_status: [previous, new], ai_handoff_type: [previous, new], reason}`. A ticket already in the target state is a committed no-op (`changed: false`); a callback ticket that already has an open `ToDo` is not assigned again. A ticket not of this session is 403 `policy_refused` (`ticket_out_of_scope`). No §4 event. | `frappe.reset_after_recovery:<reason>` |
| `call_notify.renotify` | yes (`call_notify.renotify`), key `renotify-<call_key>-<escalation n>` | `ticket_id`, `n`, `epoch` (the current room-metadata epoch, carried by the ping); under the ticket lock it acts only if `acc_call_live_key` = `<call_key>:<n>`, else a committed no-op `not_live` with no ping ([notifications.md](notifications.md) §3) | [notifications.md](notifications.md) §3 | `frappe.renotify` |
| `call_notify.mark_unanswered` | yes (`call_notify.unanswered`), key `unanswered-<call_key>-<escalation n>` | `ticket_id`, `reason` (`unanswered` \| `guest_left`) | [notifications.md](notifications.md) §4 | `frappe.mark_unanswered`, `frappe.mark_unanswered_if_pending` |
| `calls.set_call_live` | yes (`calls.set_call_live`), key `live-<call_key>-<escalation n>-<on\|off>` | `ticket_id`, `live` (bool), `n` (escalation number), `epoch` (integer ≥ 1, the room-metadata epoch of the T10 state; required when `live`) | [notifications.md](notifications.md) §6; `live = true` activates only while escalation `n` of this `call_key` is still pending **and** the ticket's `acc_handoff_key` is `<call_key>:<n>`, under the ticket row lock ("Activation guard"; otherwise a committed no-op `escalation_closed` or `superseded` with no ping); `live = false` clears only when `acc_call_live_key` is `<call_key>:<n>`; when it activates, after its own commit, it sends the **actionable** realtime pings of [notifications.md](notifications.md) §2 (the escalation transaction sends none) | `frappe.call_live_set` (T10, after the worker committed the state), `frappe.call_live_clear` |
| `calls.start_call_log` | yes (`calls.start_call_log`), key `start-<call_key>` | `direction`, `started_at` | [call-logs.md](call-logs.md) §3 | `frappe.call_log_start` |
| `calls.end_call_log` | yes (`calls.end_call_log`), key `end-<call_key>` | `started_at` (required; the connect time, for the lost-start repair), `ended_at`, `status`, `outcome`, `summary`, `ticket_id?`, `staff_user?` | [call-logs.md](call-logs.md) §4 | `frappe.call_log_end` |
| `calls.record_call_event` | no (dedupe on `call_key` + `seq`) | `event`, `seq`, `at`, `data` | [events.md](events.md) §3 | every audit name in the table that is a lifecycle event |
| `calls.store_transcript` | yes (`calls.store_transcript`), key `transcript-<call_key>` | [transcripts.md](transcripts.md) §4 | [transcripts.md](transcripts.md) | `frappe.store_transcript` |

"Escalation n" is the call's escalation count (1 or 2), so the second escalation of a call gets its own keys.

**Escalation ownership fields on HD Ticket** (protected like `acc_call_live`, [notifications.md](notifications.md) §6): `acc_call_live_key` (`<call_key>:<n>` while live) and `acc_handoff_key` (`<call_key>:<n>`, written by `ticket.escalate` for a `warm_transfer` in the same transaction that sets the handoff fields, and left in place after the escalation closes). Every write keyed by the ticket that concerns one escalation takes the HD Ticket row lock and acts only while these keys still name its own `(call_key, n)`: activation requires `acc_handoff_key` = `<call_key>:<n>`; re-notify, clear, reset, the stale-clear job and `handoff.complete` (through `handoff.check`) require `acc_call_live_key` = `<call_key>:<n>` (a reset also accepts an unset live key while `acc_handoff_key` still names it); `mark_unanswered` changes only its own Notification Log rows. A retry of an earlier escalation landing after a newer one is therefore a no-op. `ticket.escalate` itself is keyed and journaled: a replay returns the stored result and rewrites nothing.

**Ticket scope.** Every runtime method that takes `ticket_id` accepts only a ticket that a committed `AI Operation` of the bound session targets (the `calls._ticket_in_session` rule); any other ticket is 403 `policy_refused` (`ticket_out_of_scope`), identically for a missing one.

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
