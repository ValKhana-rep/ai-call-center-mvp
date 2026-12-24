# AI receptionist integration: contracts (T0-2, W0c)

Contract version: **`acc-receptionist/1`**.

These documents fix the shapes both build swarms share (Swarm 1: worker, Frappe app, Hub; Swarm 2: call UI, Desk panel, harness), so they can build in parallel. They are binding for every task listed below. Sources: the Council's round-1, round-2 and round-3 rulings (C1-C7) and the owner rulings of 2026-12-18 (including O2, O6, O7), the requirements addenda A-1 to A-8, the T0-1 spike (`docs/receptionist/W0-SPIKE.md`, PR #85, as corrected in its review), and the pinned upstream sources.

## Index

| Contract | Files | Consumed by |
|---|---|---|
| Call state machine | [call-state.md](call-state.md), [call-state.vectors.json](call-state.vectors.json), [tools/check-call-state.mjs](tools/check-call-state.mjs) | S1-4, S1-5, S1-6, S1-9, S1-10, S2-1, S2-2, S2-4, S2-7, S2-8 |
| Floor control | [floor-control.md](floor-control.md) | S1-0, S1-4, S1-5, S2-2 |
| Room metadata | [room-metadata.md](room-metadata.md), [room-metadata.schema.json](room-metadata.schema.json) | S1-4, S2-1, S2-2, S2-4, S2-8 |
| LiveKit tokens and room configuration | [tokens.md](tokens.md) | S1-3, S1-4 |
| Guest call-token endpoint and reservation ledger | [call-token-api.md](call-token-api.md), [call-token.request.schema.json](call-token.request.schema.json), [call-token.response.schema.json](call-token.response.schema.json), [call-token.error.schema.json](call-token.error.schema.json), [campaign-admission.claims.schema.json](campaign-admission.claims.schema.json) | S1-2, S1-3, S1-11, S2-4, S2-7, S2-9 |
| Wren chat context | [chat-context.md](chat-context.md), [chat-history.schema.json](chat-history.schema.json), [chat-context.vectors.json](chat-context.vectors.json), [tools/check-chat-context.mjs](tools/check-chat-context.mjs) | S1-3, S1-5, S1-8, S2-4 |
| Staff call-action capability | [hold-capability.md](hold-capability.md), [hold-capability.claims.schema.json](hold-capability.claims.schema.json) | S1-6, S2-2 |
| Frappe methods | [desk-methods.md](desk-methods.md) | S1-4, S1-6, S1-7, S1-8, S1-9, S1-10, S2-2, S2-3 |
| Lifecycle events (and the R2 item 12 decision) | [events.md](events.md) | S1-4, S1-10 |
| TP and CRM call logs | [call-logs.md](call-logs.md) | S1-7, S2-8 |
| Notifications and `acc_call_live` | [notifications.md](notifications.md) | S1-9, S2-3, S2-8 |
| DOM hooks for the harness | [dom-contract.md](dom-contract.md) | S2-2, S2-4, S2-5, S2-8, S2-10 |
| Transcripts | [transcripts.md](transcripts.md) | S1-4, S1-5, S1-8 |
| Expected records for AH-01..AH-08, routing and stored category, service catalogue, callback ownership, claim versus record | [expected-records.md](expected-records.md), [expected-records.json](expected-records.json), [tools/check-expected-records.mjs](tools/check-expected-records.mjs) | S1-7, S1-9, S1-10, S3-1, S3-2, S3-6, S3-7, S3-11, S2-8, S2-9 |

## Checks

```sh
node docs/receptionist/contracts/tools/check-call-state.mjs        # 61 vectors, every table row, every hang-up, Sol's races, publish/finalization/never-connected rules
node docs/receptionist/contracts/tools/check-chat-context.mjs      # 15 chat-context vectors
node docs/receptionist/contracts/tools/check-expected-records.mjs  # AH-01..AH-08 and never-connected records against the vectors and events.md
```

All three are dependency-free reference models (Node 20+) of the contract, not product code. The Python implementations (S1-3, S1-4) load the same JSON vectors in their own CI tests and must pass them unchanged.

## Versioning

- The version string `acc-receptionist/1` appears in every JSON document here (`contract` or `$id`), in the call-token response (`contract`) and in room metadata (`v: 1`).
- A contract changes **only through a PR** that edits the files here. The PR that implements a task cites the contract version it implements.
- **Compatible change** (a new optional field, a new error code, a new vector, a clarified rule that no implementation contradicts): the version stays `/1`; the PR adds a line to the change log below.
- **Breaking change** (a renamed or removed field, a changed state, transition, timer default or claim, a stricter validation): the version becomes `/2`, and the same PR updates every consumer listed above or keeps both versions readable until they are updated.
- A disagreement between a Markdown table and a JSON file is resolved in favour of the JSON file, and the Markdown is fixed in the next PR.

## Status of claims

Every item that still needs evidence is marked **UNVERIFIED** in its document, with the task that must prove it. The main ones:

| Item | Proof owner |
|---|---|
| Second `AgentSession` after `aclose()` in one job (B′; else Option B) | S1-4 (first CI probe) |
| `update_participant` publish revoke and grant without a forced reconnect; silence thresholds | S1-4, then the first live staff-join call |
| LiveKit refuses a staff publish before the T40 grant and throughout `staff_hold` (publish-disabled staff tokens) | S1-4, then the first live staff-join call |
| `revoke_token_ts` honoured on rejoin by the Cloud project | S1-4, first live staff-join call |
| Room timeouts, `max_participants` and the room-metadata size limit on the Cloud project | S1-3 |
| Gemini Live accepts the seeded context; sessions past 10 minutes on `gemini-3.8-live` | S1-5 |
| Pre-rendered `say(audio=...)` on the real Gemini output path | S1-5, first counted hold call |
| CRM `Phone` placeholders and contact lookup on the pinned CRM | S1-7 |
| TP Call Log row visible and content-free on the ticket in Desk and the SPA | S1-7 |
| SPA bell rendering of an `Alert` row; `email_header` not rendered | S1-9, S2-3 |
| Trusted per-client address from Serve | S1-11 |
| Context compression bounds re-billed context on `gemini-3.8-live`; the per-turn re-billing assumption of the reservation | S1-5, reconciled on round-1 AH-01 |
| New `HD Ticket Type` records leave ACC's priority unchanged and drive no SLA or assignment condition | S3-2 |
| The native Front Desk assignment rule, applied to a callback ticket, makes one round-robin `ToDo` and no Email Queue row | S1-9 |
| ERPNext Appointment auto-assignment `ToDo` for an AI booking | S3-1 |

## Not in this version

- The caller-loop event and usage-log schema for the harness (S2-7b) and the receptionist line asset manifest (S1-5) are specified in those tasks.
- Demo: everything here is Preview-only; Demo stays separately gated (O-7).

## Change log

- `acc-receptionist/1` (T0-2): first version.
- `acc-receptionist/1` (T0-2 amendment, before merge and before any implementation, so no version change): Council round 3 and the owner rulings of 2026-12-18. New expected-records matrix (A-4) with vectors `AH-A` and `AH-05`..`AH-08` and its checker; Front Desk as the only routing target and `ticket_type` as the stored category with the Safety + Urgent flag (C1, A-5); room stay, spa and dining record contracts and the service catalogue (C2); callback ownership through the native Front Desk assignment rule (C4) and the MIS split (A-6, `n` on `staff.joined` and `escalation.unanswered`); `interaction.completed` removal with its pre-check (C5); System Manager and Administrator as explicit transcript readers (O7); `ACC Flow Pilot` retired from the contracts (C3); conservative reservation (A-1), one usage aggregate per call (A-2) and the behavioural `lk.transcription` proof (A-3); stale Nod names and pins in docs/04 and docs/12.
- `acc-receptionist/1` (T0-2 amendment 2, Sol's review of 460eaf5, still before merge and before any contract-version release, so no version change; code already built on task branches must follow): staff admission and rejoin tokens cannot publish; the microphone is granted only server-side (`lk.grant_publish:staff:microphone`, renamed from `lk.restore_publish`) at T40, T56 and T70, never in `staff_hold`; T22/T32 pin the deny object. Silence checks are stamped; Resume (T70) cancels a pending check and its timer; new row G10 ignores stale results. Capabilities carry their verified claims and are rechecked at consume time (new row G09, `403 capability_mismatch`). The `ended` rows confirm their final writes (`worker.await_finalization`) before `end_session`. Never-connected ends (T02-T05, new T04/T05) write no call log and no transcript (expected records §4.5); `calls.end_call_log` requires `started_at`. The actionable escalation ping moves to `calls.set_call_live` after the worker commits T10; `join_view` gains phase `preparing`. Transcripts: metadata-only default print format, second-copy Jinja print residual with canary T2c, zero-DocShare prerequisite enforced at migrate. Expected records §2: the native 30-minute slot grid with exact-interval capacity and `service_code` inside `slot_id`, as built in S3-1. Table 74 rows, 37 vectors.
- `acc-receptionist/1` (T0-2 amendment 3, Sol's review of a31fe87; no version change): `timer.floor_verify` carries its check stamp and a stale queued timeout is discarded (new row G11, V25); `calls.set_call_live(true)` activates only while escalation `n` of the `call_key` is pending, under the ticket lock, with the new `acc_call_live_key` field (late retries are no-ops with no ping); room deletion and job shutdown have separate triggers and the finalization task runs outside the serial queue and reports `finalization.done` (rows E06-E08, V27); a 4-minute session keep-alive and settings bounds keep the AI Session alive through the 10-minute finalization window, with the records left by an expiry spelled out; a capability that expires while queued is refused `401 invalid_capability` (new row G12, V26); hold-capability check 4 refuses `iat` at or before the revocation instant. Table 79 rows, 40 vectors.
- `acc-receptionist/1` (T0-2 amendment 4, Sol round 4 on 65bb76c; no version change): the room is no longer deleted at `end_flush_ms`, because deleting it makes the pinned `livekit-agents` 1.8.12 job shut down and cancel the entrypoint after 15 s (`job_proc_lazy_main.py` 315-320, 477-484). At the flush the guest and staff are removed; the room keeps only the agent until `finalization.done` or the new `finalize_window_ms` backstop (600000), then it is deleted and the job shut down (rows E01, E06-E09; late joins removed by E10, E11; V27, V28; agent-only room timeout UNVERIFIED). Recovery resets are escalation-scoped: grants carry `call_key` and `n`, a reset revokes only escalation `n`'s grants and changes ticket fields only while `acc_call_live_key` / the new `acc_handoff_key` still name it. Polish: E02 wins over G12 after the end; idle arithmetic and per-write expiry losses; late-activation tests split into rollback and response-loss cases. Table 82 rows, 41 vectors.
- `acc-receptionist/1` (T0-2 amendment 5, Sol round 5 on 09f0d41; no version change): `departure_timeout` is a mandatory 660 s in the guest token's `room_config` (owner S1-3), because LiveKit Cloud starts it when the last non-agent leaves; a guest drop is ended by the supervisor's guest grace (C11, C13), not by the room; Cloud acceptance runs for a 3-minute outage and the 600 s backstop. The staff claim, `handoff.validate` and `handoff.complete` are scoped to the current `(call_key, n)` (`grant_superseded`). New row E12 removes a staff reconnect after the end. Table 83 rows, 41 vectors.
- `acc-receptionist/1` (T0-2 amendments 7-8, Sol rounds 7-8; no version change): every realtime event (`acc_call_escalation` `waiting`/`unanswered`/`answered`, the `acc_call_state` doc ping) carries `call_key` and `n`; the Desk toast id is `acc-call-<ticket>-<call_key>-<n>`, `waiting` creates or updates it and `answered`/`unanswered` dismiss only a matching one. `waiting` is published only for an activated escalation (`acc_call_live_key` checked under the ticket lock; re-notify takes `n` and is a no-op `not_live` otherwise). Activation also requires `acc_handoff_key` to name the escalation (`superseded`). All escalation writes keyed by the ticket are scoped to `(call_key, n)` under the ticket lock, the stale-clear job included.
- `acc-receptionist/1` (S1-4c F1, compatible; no version change): two inputs end a call through the state machine. `spend.stop` (the spend guard's five stops, end reason `max_duration`, no goodbye line): row C16 mid-call and row T06 while connecting. `session.lost` (a voice provider error with an open AI session, end reason and notice `provider_error`): row C15, from the states with an open AI session; connecting keeps T03; a late error of an old session changes nothing. Both reasons are added to the room metadata schema and to the call log's `Failed` list. Table 86 rows, 57 vectors.
- `acc-receptionist/1` (R2b, compatible; no version change): input `room.lost` (the worker lost its room) ends the call with `provider_error`: row C17 mid-call and row T07 while connecting, both deleting the room in the row. Table 88 rows, 61 vectors. Row T34 (`initial_hold` + `admission.completed`, a commit that arrives after the staff member has left) returns the guest to the AI with the reset reason `staff_left` and no unanswered mark.
- `acc-receptionist/1` (T0-2 amendment 9, Sol round 9; no version change): one predicate `join_eligible(ticket, call_key, n)` (owner key = live key = the escalation, call session active, its live transfer pending) decides every join path: `join_view` (which now returns `call_key` and `n`), `request_grant(ticket, call_key, n)` (escalation sent by the client, never derived), `handoff.check`, `renotify` and every `waiting` publish. `ticket.escalate` retires a non-matching live key and that escalation's pending grants in its own transaction, so the live key is always empty or equal to the owner key. Desk toasts are created only after `join_view` confirms the same escalation, terminal keys are tombstoned, and open toasts re-check every 15 s.
- `acc-receptionist/1` (R2a; no version change): row G04 is removed (86 to 85 rows). A staff `DUPLICATE_IDENTITY` disconnect is no longer ignored: it starts the staff grace (T55, T76), which the newer connection cancels (T56, T77), and every disconnect reason but `CLIENT_INITIATED` starts the grace for guest and staff. Staff who drop during `staff_admitting` get no grace: T45 releases the admission at once.
- `acc-receptionist/1` (R2b; no row or version change): a handoff completes only after the microphone grant is confirmed. A grant that fails is followed by a revoke and a removal and then enters the table as `staff.disconnected`: `client_initiated`: T45 during an admission, T54 once the handoff is committed (the guest goes back to the AI at once; the committed completion stays in the call log, and T54's reset clears the ticket's `ai_handoff_status` as for every staff member who leaves). Nobody is granted while another staff member is not shown to be silent. A failed room-metadata write is retried, at most 3 tries for an epoch; after the end that is the newest epoch (`ended`), which the caller's page needs.
- `acc-receptionist/1` (R2b, part 2a; no row or version change): 2 s lie between the recovery tries. A handoff that committed before a failed grant put the call back in its hold is stepped as `admission.completed` (T41) and then `staff.disconnected` (T54). A person whose admission ended without a transfer is removed before the AI is released, and a release that has to wait is kept until it is made. An unconfirmed completion keeps the AI held while the person is live, up to the cycle cap.
