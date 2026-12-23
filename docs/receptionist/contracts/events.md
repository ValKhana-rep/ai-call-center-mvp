# Call lifecycle events (contract `acc-receptionist/1`)

Sources: PACKET W10, SYNTHESIS §5 Q17 (internal only, no `AI Event Delivery` row or enqueue), R2-SYNTHESIS §1 item 12 (T0-2 decides the store), RESEARCH-native-reuse §3 conflict 12.

## 1. Decision (R2 item 12): store lifecycle events as `AI Action Log` rows

**Decision.** Lifecycle events are written as `AI Action Log` rows with `action = "call.lifecycle"`, through `boundary.log_action`, by one new trusted-runtime method `calls.record_call_event` (§3). `events.py` is **not** changed: it stays the outbound-delivery module, and no lifecycle event passes through it.

**Why not an internal branch in `events.py`.** `events.py` has exactly one store, `AI Event Delivery`, and every row it writes is a candidate for outward delivery to n8n (`record_event`, `events.py:140-192`; `on_operation_update` mirrors every committed `AI Operation Event`). An "internal" branch would either write `AI Event Delivery` rows with a non-deliverable status, which breaks the proof obligation "zero `AI Event Delivery` rows" and leaves call telemetry one status change away from n8n, or it needs a new protected DocType with its own permissions, Insights block, MIS access and retention job (about 1-1.5 days and new surface to prove).

**Why `AI Action Log`.** It already is a protected, append-only store (`ProtectedDocument`, in `boundary.PROTECTED_DOCTYPES`, writes refused outside the app's audit path, no delete or rename), it is excluded from Insights (`insights_security.py`), MIS-02 already reads it under the reader's own permissions (`mis.py:398, 549, 579`) with the `AI Operations Manager` and `System Manager` read permissions that MIS needs, and `log_action` never touches delivery. It stays within the letter of Q17.

**Costs accepted.**
- Audit rows and call telemetry share one table. They are separated by `action = "call.lifecycle"`; MIS-02's `ai_actions_audited` metric must exclude that action (S1-10), or it would count telemetry as audit.
- Retention is permanent, the same as the audit log, because `AI Action Log` cannot be deleted. This is acceptable only because the rows carry no personal data (§4). Pruning them later would need a separate owner decision to allow deletion from a protected audit DocType.
- Volume: at most about 40 rows per call.

**Superseded.** PACKET W8's "every transition is written to `AI Operation Event`" is withdrawn: an `AI Operation Event` on a committed operation is mirrored into `AI Event Delivery` (`events.on_operation_update`). The worker's own transition log (every row ID of [call-state.md](call-state.md)) stays in the worker's structured log and the harness `events.jsonl`, never in Frappe.

## 2. Event names

**Recorded in Frappe** (MIS rollups and acceptance U7):

| Event | When (table rows) | `data` fields |
|---|---|---|
| `call.requested` | first model session's `start_session` (the reservation's mint time is `at`) | `admission_kind` (`protocol`, `rerun`, `canary`, `none`), `max_call_s` |
| `call.connected` | T01 | - |
| `escalation.requested` | T10, T11 | `n` (1 or 2), `live_recipients` |
| `staff.invited` | T10 (attempt 1), T30 (attempt 2: records that the supervisor attempted the re-notify; when Frappe answers `not_live` nothing is delivered and the worker log also has `renotify.skipped`) | `attempt` |
| `staff.joined` | T41 | `n` (the escalation it answers), `wait_ms` (from `escalation.requested`), `attempt` |
| `hold.started` | T20, T21, T22 (kind `initial`), T50 (kind `staff`) | `kind` |
| `hold.ended` | T41 (`initial`, how `joined`), T70 (`resume`), T71 (`return_to_ai`), T72 (`hang_up`), T74 (`limit`), T75 and T78 (`staff_left`) | `kind`, `how`, `duration_ms` |
| `ai.recovered` | T11 (reason `no_recipients`), T62 | `reason` (`no_recipients`, `unanswered`, `staff_left`, `hold_limit`, `staff_return`), `gap_ms` (AI silent time) |
| `returned_to_ai` | T52, T71 | - |
| `escalation.unanswered` | T11 (`no_recipients`), T31 and T47 (`unanswered`) | `n`, `reason`, `waited_ms` |
| `call.ended` | every row into `ended` | `reason` (`guest_hangup`, `staff_hangup`, `max_duration`, `guest_lost`, `recovery_failed`, `floor_unverifiable`, `no_show`, `ai_unavailable`, `provider_error`; the server accepts `provider_error` before the worker sends it), `by`, `duration_ms` (connect to end, staff segment included), `ai_ms`, `staff_ms`, `hold_ms`, `escalations`, `recovered` (count), `model_sessions` (count of model sessions the call started, A-2) |
| `staff.left` | T54, T57, T75, T78 | `how` (`left`, `lost`; `lost` also on T54 and T75 when the worker locked the person out itself after a failed microphone grant) |
| `escalation.capped` | T12 | - |
| `hold.warned` | T73 | - |
| `recovery.failed` | T65, T67 | `attempts` |

**Worker log only** (structured, same no-PII rule; harness `events.jsonl`): `admission.started`, `admission.released`, `admission.refused`, `admission.token_issued`, `admission.rejoin_token_issued`, `floor.granted`, `floor.revoked_verified`, `staff.reconnecting`, `staff.reconnected`, `guest.reconnecting`, `guest.reconnected`, `renotify.skipped`, `recovery.retry`, `recovery.refused_unverified`, `capability.refused`, `dispatch.duplicate_rejected`, `dispatch.binding_mismatch`, `context.binding_mismatch`, `late_event.ignored`, `event.ignored`, `finalization.completed`, `finalization.abandoned`, `usage.aggregate` (the one usage aggregate of the call, [call-token-api.md](call-token-api.md) §6).

## 3. Write path

`calls.record_call_event` ([desk-methods.md](desk-methods.md) §4): role `AI Trusted Runtime`, `runtime_only`, bound session, unkeyed.

| Field | Rule |
|---|---|
| `event` | one of the 15 Frappe-recorded names |
| `seq` | integer ≥ 1, per call, assigned by the supervisor in emission order |
| `at` | RFC3339 with offset, not more than 300 s in the future |
| `data` | object with only the fields listed for that event; integers ≥ 0 and the listed enums; at most 1024 bytes serialized |

Row written (one per event):

| `AI Action Log` field | Value |
|---|---|
| `action` | `call.lifecycle` |
| `reason` | the event name |
| `actor`, `actor_type`, `role` | the trusted runtime principal (as `log_action` sets them) |
| `target_doctype`, `target_name` | `AI Session`, the bound session |
| `correlation_id` | `<call_key>:<seq>`: the event's unique key |
| `result_code`, `outcome` | `ok`, `success` |
| `details` | `{"v":1,"event":<name>,"call_key":<call_key>,"seq":<seq>,"at":<at>,"ticket":<HD Ticket name or null>,"data":{...}}` |

**Idempotency.** Under the `AI Session` row lock, a row with `action = "call.lifecycle"` and the same `correlation_id` means the event is already recorded: the method returns `ok` with `recorded: false` and writes nothing. The worker retries failed writes with the same `seq`, at most for 10 minutes after `call.ended`, then logs the loss (names only). Because the method is bound to the AI Session, the worker calls `end_session` only after every queued event of the call (`call.ended` included) is recorded or has exhausted this window ([call-state.md](call-state.md) §4 "Finalization"). The worker's 4-minute session keep-alive ([call-state.md](call-state.md) §4 "Session liveness") is a replay of `call.requested` with the same `seq`: it writes nothing and only advances the session's activity. A write refused because the session expired (`ai_session_idle`, `ai_session_expired`) is not retried. A call that never connected records `call.requested` and `call.ended` only if its AI Session was started; otherwise it has no Frappe events (worker log only).

**What the method never does:** call `events.record_event`, `delivery.enqueue_delivery` or anything in `delivery.py`; write `AI Operation`, `AI Operation Event` or `AI Event Delivery`; write any other DocType.

## 4. No personal data

Payloads hold names of states, reasons, counts and durations only. Never: guest or staff identities or names, e-mail addresses, phone numbers, chat or transcript text, verification codes, tokens, room tokens, IP addresses, WebRTC candidate addresses. The ticket name is allowed (it carries no personal data; `events.ENTITY_ID_PASS_THROUGH`). The call key is a random identifier.

## 5. MIS rollups (S1-10)

From `call.lifecycle` rows grouped by `details.call_key`: time to staff join (`staff.joined.wait_ms`), hold time (`hold.ended.duration_ms` by kind), recovery rate (`ai.recovered` over `escalation.requested`), abandon rate (`call.ended` with `by = guest` before `staff.joined` after an `escalation.requested`), unanswered rate (`escalation.unanswered` over `escalation.requested`). Read with `frappe.get_list` under the reader's permissions, as `mis.read_source` does.

**Escalation outcome split (Council C4, A-6).** Each `escalation.requested` row (key `call_key` + `data.n`) is counted in exactly one of the first two metrics:

| Metric | Definition |
|---|---|
| `escalated_joined` | a `staff.joined` row with the same `call_key` and `n` exists |
| `escalated_unanswered` | no such `staff.joined` row: the escalation ended in `escalation.unanswered` (no recipients or nobody answered) or the guest hung up while waiting. A recovery to the AI never turns a missed handoff into a success. |
| `callbacks_pending` | from `HD Ticket`, not from events: Front Desk tickets with status `Open`, `ai_handoff_type = callback` and `ai_handoff_status = requested` ([expected-records.md](expected-records.md) §3) |

`escalated_joined + escalated_unanswered` equals the count of `escalation.requested` rows in the period. The three metrics are added to the AI Operations KPIs report and to `FLOW_REPORT_COLUMNS` (aggregates only). **Call counts** come from `TP Call Log` alone: the `CRM Call Log` is a per-call mirror ([call-logs.md](call-logs.md)) and is never added to `call_logs`, so nothing is double-counted. Per-scenario expected values are in [expected-records.md](expected-records.md) §4.4.

## 6. Proof obligations (S1-10 unless stated)

| # | Obligation |
|---|---|
| P1 | **Schema:** a simulated full call (every Frappe-recorded event) writes exactly the rows of §3, each `details` ≤ 2 KB, validating against the field rules; unknown events and fields are 400. |
| P2 | **Retention:** test that the rows are append-only (update, delete, rename refused for every user, Administrator included) and document permanent retention in docs/12 when the method lands. |
| P3 | **MIS access:** `AI Operations Manager` reads the rows through `get_list`; `Agent`, `Agent Manager`, `Flow User`, the AI roles and website users get none; `ai_actions_audited` excludes `call.lifecycle`. |
| P4 | **Zero outward delivery:** after the simulated call, the count of `AI Event Delivery` rows and of `AI Operation Event` rows is unchanged, and no delivery job was enqueued (patch `delivery.enqueue_delivery` to fail the test if called). |
| P5 | **No PII:** a canary-name and canary-number scan over every `details` value finds nothing. |
| P6 | **Insights, Flow, MCP:** `AI Action Log` stays blocked in Insights (existing `insights_security` checks) and is not readable through Flow or the management-role MCP gate (`nod_mcp`; S1-8 runs the same entry-point matrix as for transcripts). |
| P7 | **Idempotency:** a replay with the same `seq` writes nothing; a different `seq` for the same event name is a new row. |
| P8 | **MIS split:** a simulated day with one joined, one unanswered and one guest-abandoned escalation gives `escalated_joined = 1` and `escalated_unanswered = 2`, whose sum equals the `escalation.requested` count; `callbacks_pending` counts the flagged ticket; `call_logs` counts TP rows only. |

## 7. `interaction.completed` is removed (Council C5)

`interaction.completed` is one of the twelve options of the `event_type` Select on `AI Event Delivery` and `AI Operation Event`. It has no emitter on any branch (docs/12 §4 "Emitters"), and call completion is already covered by the internal `call.ended` event and the TP and CRM call logs. It is therefore **removed** from both Select options, and no call-completion event goes to n8n. n8n delivery is proven with the existing native `ticket.resolved` event (S3-14, Group E).

**The implementing PR (S1-10) performs this check before the removal, and stops and reports if any part fails:**

1. **Stored values:** zero rows with `event_type = "interaction.completed"` in `AI Event Delivery` and in `AI Operation Event`, asserted by a migration-time check on every site the PR is deployed to (CI first, then Preview and Demo when they are deployed). If rows are found, nothing is deleted: stop and report.
2. **Emitters:** no code path writes the value (asserted by a repository search in the PR's tests).
3. **Consumers:** the n8n router (`n8n/workflows/ai-call-center-event-router.json`) has an `interaction.completed` output branch. The PR removes that branch and updates the static n8n contract test (`tests/test_n8n_contract.py`). No other consumer exists in the repository.
4. **Docs:** the same PR removes the value from the event-type lists in docs/03 and docs/12 §4.
