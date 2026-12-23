# Call state machine (contract `acc-receptionist/1`)

The voice worker's resident supervisor (B′, SYNTHESIS §3) owns one state machine per call. It is the only writer of call state. Frappe, the Desk panel, the Wren call panel and the harness read the state from room metadata ([room-metadata.md](room-metadata.md)) and never compute it.

- **Machine-readable source:** [call-state.vectors.json](call-state.vectors.json) holds the state list, the production settings, the full transition table and the fake-clock vectors. The table below is generated from it; if the two ever differ, the JSON wins.
- **Reference check:** `node docs/receptionist/contracts/tools/check-call-state.mjs` replays every vector against the table, fails on any unlisted timer, unmatched row or wrong effect, and fails if a row, a hang-up of either role in any state, or a required race has no vector. It also checks three static rules: staff publishing is granted only into a staff floor and never in `staff_hold`; an end from `connecting` writes no call log and no transcript; every other end confirms its final writes before `end_session` (§4 "Finalization"). S1-4 ports the same table to Python and runs the same JSON vectors in CI.
- **Sources:** SEAT-OPUS §2.2 (table), SYNTHESIS §3 (timers, B′), R2-SYNTHESIS §1 items 1, 4, 5, 14, 15 and §6, Sol's round-1 race list, W0-SPIKE §1 as corrected in the PR #85 review.

## 1. States

| State | Meaning | Floor | `agent_phase` | Guest hears |
|---|---|---|---|---|
| `connecting` | Token minted; waiting for the guest to join and the first model session to start. | `none` | `starting` | nothing |
| `ai_active` | The AI receptionist talks with the guest. | `ai` | `live` | the AI |
| `escalation_requested` | A live (`warm_transfer`) escalation committed with at least one eligible recipient; the AI plays the pre-rendered transition line (bounded). | `ai` | `live` | transition line |
| `initial_hold` | Guest on hold waiting for any team member to claim the call. The model session is held (silent and deaf, `ConversationHold`). | `none` | `held` | client hold music, reassurance every 30 s |
| `staff_admitting` | One staff member claimed the call and is being admitted (grant validated, staff connected with publishing disabled, completion pending). | `none`, then `staff` once the AI is verified silent and the worker has granted the staff microphone (T40) | `held` | hold music until the staff speaks |
| `transferred` | `handoff.complete` committed. The model session is closed (no AI audio, no Gemini spend). | `staff` | `off` | the staff member |
| `staff_hold` | Staff put the guest on hold. Staff publishing is revoked server-side. | `none` | `off` | client hold music |
| `ai_recovery` | The AI takes the call back without a staff request (unanswered, staff left, hold limit). | `none`, then `ai` | `held` (pre-transfer) or `starting` (post-transfer) | short silence, then the AI |
| `returned_to_ai` | Same mechanics as `ai_recovery`, started by the staff **Return to AI** action. | `none`, then `ai` | `starting` | short silence, then the AI |
| `ended` | Terminal. Final logs written (none for a call that never connected); guest and staff are removed after `end_flush_ms`; the room is deleted once the finalization reports done, at most `finalize_window_ms` after the end. | `none` | `off` | "Call ended" |

**Mapping to the packet names.** The packet lists `staff_invited` and `initial_hold` as two states. Both start at `escalation_requested` and their timers overlap (SYNTHESIS §3), so this contract has one waiting state, `initial_hold`, with the invite attempt (`1` or `2`) in room metadata. "Staff invited" survives as the lifecycle event `staff.invited`. The packet's "admission (`ConversationHold`)" phase is the named state `staff_admitting`. `connecting` is added because the supervisor exists before the guest joins.

**Recovery origin.** `ai_recovery` records whether it started before the transfer (`pre`: the held model session is released, no new session) or after it (`post`: a new seeded `AgentSession` starts in the same job, S1-5). `returned_to_ai` is always `post`.

## 2. Settings (D-04, production defaults)

Stored in `AI Settings` with bounds validation (S1-6). The worker reads them at call start; a change applies to the next call only. The spend bounds (`max_model_turns`, the context-compression trigger) are reservation settings, not timers, and are specified in [call-token-api.md](call-token-api.md) §6; the worker's spend guard ends the call on `max-turns`, `spend-ceiling`, `context-breach`, `usage-missing` or `max-duration` (S2-7). Since S1-4c F1 those stops are the supervisor input `spend.stop` (row C16 mid-call, row T06 while connecting): the end reason is `max_duration` for all five, with no goodbye line. The exact guard reason stays in the guard's own log line. The `ctx.shutdown` of the spend guard is only the backstop of that input (section 4, "Backstop"). A voice provider error with an open AI session is the input `session.lost` (row C15, reason `provider_error`). The guard's `max-duration` counts from `call.connected`; before that the connect timeout rules (R2b).

**Staff part (S1-4c F1).** While the call is `transferred` or `staff_hold`, the guard sends no `spend.stop` for `max-turns`, `spend-ceiling`, `context-breach` or `usage-missing`: the AI sessions are interrupted and silenced at once, and the stop is remembered. A `spend.stop` of these reasons that was queued before the call became `transferred` is dropped when the supervisor takes it (checked under the lock, as for `session.lost`). When the call would go back to an AI, no session starts and the remembered stop is sent then (row C16, one end, `max_duration`). `max-duration` is not held back. The rows of the table are unchanged; this is the worker's rule for when it sends the input.

**A session start that raises (S1-4c F1).** When a model session start raises after the SDK began (or the job's shutdown cancels it), the worker closes what the SDK left itself, counts that session's usage as missing, and only then signals `recovery.failed` (or, for the first start, `session.failed` while the call is connecting and `session.lost`, row C15, once the caller is connected: no session is attached, so it is that start's loss). A retry starts a session only if the failed one is silenced or gone; otherwise it counts as blocked and the retries fail, as after a session close that raised.

| Setting | Default | Rule |
|---|---|---|
| `connect_timeout_ms` | 130000 | guest token TTL (120 s) plus 10 s |
| `max_call_ms` | 900000 | production maximum, 15 min from `call.connected`. A campaign call uses its reservation's scenario cap (360000-600000) instead; SYNTHESIS C3. |
| `transition_line_max_ms` | 6000 | bounded playout of the transition line; must be below `invite_renotify_ms` |
| `invite_renotify_ms` | 30000 | from `escalation_requested`; exactly one re-notify |
| `initial_hold_max_ms` | 120000 | from `escalation_requested`, overlapping the invite timer; then AI recovery |
| `staff_hold_soft_ms` | 180000 | staff warning; armed only when it falls before the hard limit |
| `staff_hold_hard_max_ms` | 300000 | hard limit = min(this, `connected_at + max_call_ms - recovery_reserve_ms - hold_started_at`) |
| `recovery_reserve_ms` | 60000 | call time kept back so the AI can wrap up after a hard hold limit; a hold with no window left is refused (`hold_window_exhausted`) |
| `staff_grace_ms` | 15000 | staff connection lost (not a deliberate leave) |
| `guest_grace_ms` | 20000 | guest connection lost; LiveKit `Reconnecting` never ends the call by itself |
| `floor_verify_ms` | 2000 | time allowed to verify the previous floor holder is silent; expiry ends the call (fail closed) |
| `recovery_start_ms` | 10000 | time allowed for a new model session to start |
| `recovery_start_attempts` | 2 | attempts before the call ends with `recovery_failed` |
| `max_escalations` | 2 | per call; the third request is refused and the AI offers a ticket or callback |
| `end_flush_ms` | 2000 | delay between the final metadata write and the removal of the guest and staff participants (E01), so clients read the end reason. The room itself is **not** deleted here ("Room lifetime" in §4) |
| `finalize_window_ms` | 600000 | backstop: after the end the room and the job stay alive at most this long, waiting for `finalization.done`; equal to the 10-minute retry window of the final writes ([events.md](events.md) §3). Not a call-length setting |

The 15-minute production maximum is not exercised by the 6-10-minute campaign calls (owner acknowledgement O-D 2). It also sits past the roughly 10-minute connection limit assumed for `gemini-3.8-live` (W0 §2a): context-window compression must be on, and the live canary that proves a long session is **UNVERIFIED, owner of the proof: S1-5** (first counted call that exceeds 10 Gemini-active minutes, or the decision to cap production at 10 minutes).

## 3. Inputs

Every input is one event. The supervisor processes inputs one at a time (a single serial queue per call); an input that arrives while another is being processed waits. Timers are inputs too (`timer.<name>`), fired from the worker's monotonic clock; a timer that fires while another input is queued or running waits in the queue like any input, so it can be consumed after an input that cancelled it. `timer.floor_verify` therefore carries the stamp of its check and is discarded when stale (G11).

**Which time judges an input.** An input is ordered and judged by the time it **arrived**, never earlier than the machine's own time; a timer input by its exact deadline. A timer pass is an input too: it runs the timers due at the time the pass was made, not at the time it reached the head of the queue. The machine's time never goes back.

**Which time a timer counts from.** A step also has one **effect** time: when the queue takes it, read once, never earlier than the time that judges it. Arrival and effect differ only when the step waited (or a timer ran late).

| Timer | Counts from |
|---|---|
| `connect_timeout` | the start of the call (the machine's creation); no row arms it |
| `max_call` | **arrival** of `call.connected` (also `connected_at`): no wait lengthens a call past its reservation |
| `transition_line`, `invite_renotify`, `initial_hold_max` | effect |
| `staff_hold_soft`, `staff_hold_hard` | effect; the hard limit stays capped at `connected_at + max_call_ms - recovery_reserve_ms`, so a hold that took effect after that instant expires at once |
| `staff_grace`, `guest_grace` | effect |
| `floor_verify` | effect |
| `recovery_start` | effect |
| `end_flush`, `finalize_window` | effect |

So a timer row run late arms its own timers from the effect, and one late pass cannot run through a chain of them.

| Event | Source | Payload |
|---|---|---|
| `call.connected` | supervisor: guest present and first model session started | `sid` (guest connection) |
| `session.failed` | first model session could not start | - |
| `ai.escalate` | the model's `ticket.escalate` tool returned `committed` | `live` (request type `warm_transfer`), `recipients` (count of eligible recipients returned by the server, S1-9) |
| `ai.line_done` | transition line finished playing | - |
| `staff.token_request` | `POST /handoff/room-token` reached the worker | `identity` (from `handoff.validate`) |
| `staff.claimed` | a staff participant with an admitted identity connected to the room | `sid`, `identity` |
| `staff.released` | the staff member's page called `handoff.release` or left before completion | - |
| `finalization.done` | the finalization task of an `ended` row finished (end_session run or exhausted) | - |
| `timer.finalize_window` | `finalize_window_ms` after the end, if `finalization.done` has not arrived (E09) | - |
| `floor.verified` | the previous floor holder is confirmed silent ([floor-control.md](floor-control.md) §3) | `party` (`ai` or `staff`), `check` (the stamp of the silence check it answers; a result for a cancelled or replaced check is stale, row G10) |
| `admission.completed` / `admission.refused` | `handoff.complete` committed / the existing completion cycles gave up (`MAX_COMPLETION_CYCLES`) | - |
| `staff.disconnected` / `guest.disconnected` | LiveKit `ParticipantDisconnected` | `sid`, `reason`: `client_initiated`, `connection_timeout`, `signal_close`, `duplicate_identity`, `unknown`, `transient` |
| `staff.reconnected` / `guest.reconnected` | the same identity is present again | `sid`, `identity` |
| `cap.hold`, `cap.resume`, `cap.return_to_ai`, `cap.hang_up` | a verified hold capability ([hold-capability.md](hold-capability.md)) | `epoch` (the epoch the staff panel acted on) and the verified claims (`sub`, `identity`, `claim_gen`, `iat`, `jti`); the supervisor rechecks them when it consumes the input (row G09, [hold-capability.md](hold-capability.md) §4) |
| `recovery.ready` / `recovery.failed` | the recovery session started (or the held session was released) / failed to start | - |
| `job.request` | LiveKit offered another job for this room | - |
| `spend.stop` | the worker's spend guard stopped the call (S2-7; the guard's reason is in its own log line, not in the event) | - |
| `session.lost` | the voice provider's AI session closed with an error, and that session is the call's current one and was not closed by the worker. Sent only in a state with an open AI session (rows C15); in `connecting` the same error is `session.failed` (T03) | - |

**Disconnect reasons** (RESEARCH-native-reuse T0-2, A-15): a named hang-up ends at once; everything else starts the grace; no lost connection is ignored. `CLIENT_INITIATED` is the only named hang-up. `DUPLICATE_IDENTITY` (guest and staff), `CONNECTION_TIMEOUT`, `SIGNAL_CLOSE`, `UNKNOWN_REASON` or none, every other `livekit-protocol` `DisconnectReason` name (`PARTICIPANT_REMOVED`, `ROOM_DELETED`, `JOIN_FAILURE`, `MEDIA_FAILURE` and so on) and a name a later SDK adds start the grace; the newer connection of the same identity cancels it (C12, T56, T77). The worker maps every name without its own entry to `transient`. A newer connection seen **before** the old one's disconnect leaves that notice with a stale `sid` (G02, G03). Only in `staff_admitting` would that order release the admission (T45), because no row takes the newer connection's `sid` there; the pinned SDK cannot deliver it (`rtc/room.py` raises for a participant that is still present). The worker's own removals (`lk.remove_participant`) happen only in a step that has left the staff part or ended the call, so the late notice meets an ignoring row. Which reasons LiveKit really sends: **UNVERIFIED** until a live call. One exception to the grace: staff who drop during `staff_admitting` get none, T45 releases the admission at once.

**A microphone grant that fails** (R2b). The grant of T40, T56 and T70 gets two tries of 2 s. `admission.completed` is not sent before the server has confirmed it. When both fail, the worker revokes and removes, then steps `staff.disconnected` with `client_initiated`: T45 in `staff_admitting`; once the handoff is committed T54, so the guest is with the AI at once and there is no grace for a person the worker has locked out itself (the committed completion stays; `frappe.reset_after_recovery:staff_left` clears the ticket's `ai_handoff_status`, as for every staff member who leaves). A grant that succeeds for a connection that has been replaced is not confirmed either. Before a grant, every other staff member whose grant was never undone for certain must be shown silent; otherwise the grant counts as failed. A grant given up because the connection changed revokes nothing, and the ordinary rows apply. Our own removal can therefore happen inside the staff part, unlike the other removals of this table. If neither the revoke nor the removal is answered, the AI is not released and no recovery session starts until a removal is answered; the recovery otherwise fails (T64, T65). A release of the conversation that has to wait for this is kept and asked again each second; a mute is no silence while the grant may be on. While the worker's own room connection is not up, the floor check counts a staff member silent as before (absent from the cached participant list, or cached as muted), and also on an answered revoke or removal. When `handoff.complete` has committed for an admission whose grant then fails before the call is back in its hold, the worker steps `admission.completed` (T41) first, so the loss is T54 and not T45.

**The pause between recovery tries** (R2b). Before a failed try is signalled as `recovery.failed` and another try is left, the worker waits 2 s, outside the call's serial queue, so a short fault does not use up both tries. A newer start (also the one of `recovery_start`), the call's end and the shutdown cancel the pause. There is none after the last try, nor for a session that could not be silenced.

**Stale events.** Presence is keyed by identity **and** connection `sid`. A disconnect whose `sid` is not the current connection of that identity is ignored (`late_event.ignored`): this covers delayed disconnect notices that arrive after a reconnect.

## 4. Effects vocabulary

Effects run in the listed order. An effect that calls Frappe never blocks the state change: the state is already written and the call is retried with the same idempotency key (S1-7, S1-9). Effects that touch the floor are awaited before the floor is granted to anyone (§5). `worker.await_finalization` does not block either: it starts a background task ("Finalization" below).

| Effect | Meaning |
|---|---|
| `ai.say:<line>` | play a pre-rendered receptionist line with `say(audio=..., add_to_chat_ctx=False, allow_interruptions=False)` (R2 item 2). Lines: `transition`, `no_recipients`, `recovery` (per recovery reason), `max_duration`. Fallback if the asset or playback fails: a fixed `generate_reply(instructions=...)`. `transition` (T10) and `no_recipients` (T11) are asked for while the `escalate` tool call is still open: with a realtime model, and no asset or one that cannot play, their fixed text goes into that tool result instead, chosen before the tool returns, and the model's own reply to the result is the line. For `transition`, `ai.line_done` then follows only when the first reply that starts after the SDK has handed that result to the model plugin has played in full; otherwise the `transition_line` timer starts the hold (T20). Emergency transitions never wait for playout. |
| `ai.say_cut` | stop the transition line at once |
| `ai.hold` / `ai.release_hold` | engage / release `ConversationHold` on the live session (silent and deaf). The release of T31 and T61 is followed by `recovery.ready` once it is done (a spawned signal, owed only in a recovery state with no open silence check, and once per release); a failed release closes the held session and signals `recovery.failed` instead, so the session T64 starts is the only one |
| `ai.session_close` | `aclose()` the model session; `RoomIO` detaches; the job stays connected. The session's finalized usage is read after `aclose()` and kept in the call's usage list before any next session starts (A-2) |
| `ai.session_start:seeded` | start a new `AgentSession` in the same job: `RoomOptions(participant_identity=<mint-time guest identity>, close_on_disconnect=False, text_input=False, text_output=False)`, seeded per [chat-context.md](chat-context.md) §6; register a shutdown callback that closes this session (W0 §1.a). The started session is pending, not the call's AI, until `recovery.ready` is accepted (T62): a step that closes the AI session closes a pending one with it, and a start that is not adopted for any reason is silenced, closed and counted once |
| `ai.interrupt_if_live` | interrupt AI speech while the guest is away; `user_away_timeout` is suppressed during holds and graces |
| `ai.tool_refuse:escalation_cap` | the escalation tool returns a fixed refusal to the model before calling Frappe; the model offers a ticket or callback |
| `lk.revoke_publish:staff` | `RoomService.update_participant(UpdateParticipantRequest(room=<room>, identity=<staff identity>, permission=ParticipantPermission(can_publish=False, can_subscribe=True, can_publish_sources=[], can_publish_data=False)))`; the enforcing step ([floor-control.md](floor-control.md) §2, full-object rule) |
| `lk.grant_publish:staff:microphone` | `RoomService.update_participant(UpdateParticipantRequest(room=<room>, identity=<staff identity>, permission=ParticipantPermission(can_publish=True, can_subscribe=True, can_publish_sources=[TrackSource.MICROPHONE], can_publish_data=False)))` ([floor-control.md](floor-control.md) §2). **The only way staff ever get to publish**: staff tokens carry no publish right ([tokens.md](tokens.md) §3). Used in exactly three rows: T40 (after the AI is verified silent), T56 (a rejoin in `transferred`, where no model session exists) and T70 (Resume). Never in a row that leaves the call in `staff_hold`. The floor is published as `staff` only after the call returns; a failed grant after its retries is fed back as `staff.released` (T44) in `staff_admitting`, and as `staff.disconnected` with reason `client_initiated` (T54) in `transferred`. |
| `lk.remove_participant:staff` | `remove_participant` with `revoke_token_ts` set to now ([tokens.md](tokens.md) §5) |
| `lk.mint_staff_token:no_publish`, `lk.mint_staff_rejoin_token:no_publish` | worker mints the staff room token with publishing **disabled** (`can_publish=false`, no publish sources; [tokens.md](tokens.md) §3) |
| `lk.delete_room` | `delete_room`; ends every participant connection, the agent's included. The pinned SDK then shuts the job down by itself ("Room lifetime" below), so it runs only after `finalization.done` (E06, E07) or the `finalize_window` backstop (E09), always followed by `job.shutdown` |
| `lk.remove_participants:non_agent` | `remove_participant` with `revoke_token_ts` = now for every participant that is not the agent (the guest and any staff identity); the agent and the room stay (E01, E06) |
| `lk.remove_participant:guest` | `remove_participant` for a guest identity that connects to an ended room (E11) |
| `worker.abandon_finalization` | the backstop fired before `finalization.done`: stop the finalization task, log every write not yet confirmed as lost (names only) and do not attempt `end_session` (E09) |
| `floor.verify_silent:<party>` | start the silence check of [floor-control.md](floor-control.md) §3 and stamp it with a new check number; its result is the `floor.verified` input or the `timer.floor_verify` timeout, **both** carrying that stamp. Starting a new check or cancelling the `floor_verify` timer (T40, T43-T45, T60, T61, T70, T79) invalidates the previous stamp: a later result for it is ignored (G10), and so is a timeout for it that was already queued when the check was cancelled (G11) |
| `worker.refuse_admissions` | from now on `POST /handoff/room-token` is refused (`admission_closed`) for this call |
| `worker.refuse_completion` | a completion is not attested while the floor is not the staff member's |
| `worker.reply:<status>` | reply to the capability or token request that caused the row |
| `job.reject_terminate` | `on_request` → `reject(terminate=True)` |
| `job.shutdown` | `ctx.shutdown()`, right after `lk.delete_room` in the same row (E06, E07, E09); the room deletion would end the job anyway ("Room lifetime" below), this makes it explicit |
| `frappe.call_log_start`, `frappe.call_log_end` | [call-logs.md](call-logs.md) |
| `frappe.call_live_set`, `frappe.call_live_clear` | `acc_call_live` ([notifications.md](notifications.md) §6). The set (`live=true`) is conditional in Frappe: under the ticket row lock it activates only while escalation `n` of this `call_key` is still pending, and only while the ticket's `acc_handoff_key` still names this escalation, so a retry that arrives after a recovery or the end cleared it, or after a newer escalation took the ticket, is a no-op with no ping ([notifications.md](notifications.md) §6 "Activation guard") |
| `frappe.renotify`, `frappe.mark_unanswered`, `frappe.mark_unanswered_if_pending` | [notifications.md](notifications.md) Re-notify publishes `waiting` only while `join_eligible(ticket, call_key, n)` holds under the ticket lock ([desk-methods.md](desk-methods.md) §4); otherwise it is a committed no-op (`not_live`) and is not retried. T30's `staff.invited` (attempt 2) records the attempt either way; a `not_live` answer is also logged as `renotify.skipped` |
| `frappe.reset_after_recovery:<reason>` | `handoff.reset_after_recovery` ([desk-methods.md](desk-methods.md) §4): revokes pending grants, releases the claim and resets `ai_handoff_status`; for `unanswered` and `no_recipients` it flags a Front Desk callback instead (Council C4, [expected-records.md](expected-records.md) §3) |
| `frappe.handoff_validate` | `handoff.validate` (existing) |
| `frappe.store_transcript`, `frappe.end_session` | [transcripts.md](transcripts.md); `session.end_session` (existing) |
| `frappe.end_session_if_started` | never-connected end only: `session.end_session` if the call's AI Session was started, else nothing |
| `worker.await_finalization` | start the call's **finalization task** and return at once: the serial queue never blocks on it. The task waits until every Frappe write of the call that needs the bound AI Session is confirmed or has exhausted its retries ("Finalization" below), then runs the next effect (`frappe.end_session` or `frappe.end_session_if_started`) to completion or exhaustion, then enqueues the input `finalization.done`. The in-flight resets and unanswered marks are settled immediately before the end-session effect, after the other final writes, with the whole remaining window; a reset or mark is lost only if Frappe stays unreachable for the whole window, or if the job shuts down without finalization (the `ctx.shutdown` backstop of a spend stop or a provider error, "Backstop" below) |
| `ledger.settle` | settle the call's reservation with the **one usage aggregate** of the call: the sum of the finalized usage of every model session it started (A-2, [call-token-api.md](call-token-api.md) §6) |

**`ended` entry order** (every row into `ended`): cancel all timers; write the final metadata (state `ended`, end reason) as part of the transition, so clients see the end at once; refuse admissions; close the model session; remove the staff participant (with `revoke_token_ts`); mark the notification unanswered when an escalation was pending and nobody completed admission; clear `acc_call_live`; final TP and CRM call log update; store the transcript; settle the ledger; record the row's lifecycle events ([events.md](events.md)); start the finalization task (`worker.await_finalization`), which runs `end_session` last; arm `end_flush` and `finalize_window`. Then: at `end_flush_ms`, remove the guest and any staff participant (E01; the room and the agent stay); when the task is done (`finalization.done`), or at the latest at `finalize_window_ms`, delete the room and shut the job down (E06, E07, E09). Inputs that arrive in `ended` meanwhile are answered by E02-E05, E10 and E11.

**Backstop (S1-4c F1).** A spend stop (`spend.stop`) or a provider error (`session.lost`) is submitted to the state machine. If the submit raises, or the state is not `ended` within 10 s, the job calls `ctx.shutdown` as before. A spend stop held back because staff have the call (section 2, "Staff part") is not a failed submit: it starts no backstop. The check reads the state only: a call that is `ended` (its finalization running) is never cut off, and the backstop runs at most once. The model is interrupted before anything else on a spend stop, and no model turn follows a stop (the queued status notes and lines are gated too).

**Finalization (Sol finding 5).** Every runtime method that writes the call's records (`calls.end_call_log`, `calls.store_transcript`, `calls.record_call_event`, `call_notify.mark_unanswered`, `calls.set_call_live`, `handoff.reset_after_recovery`) is bound to the call's AI Session, and an ended session's credential is refused (docs/12 §1.5, `ai_session_ended`). So `end_session` must not run while any of them can still be retried. The finalization task waits until each such write of the call (the final call-log end, the transcript, `call.ended` and any earlier lifecycle event still queued, the unanswered mark, any reset of a recovery that is still in flight, and the `acc_call_live` clear) is **confirmed**, or has **exhausted** its retries; the retry window for all of them is the existing one of [events.md](events.md) §3: at most 10 minutes after the end instant. A write that exhausts its window is logged as lost (names only). Only then does it run `frappe.end_session` (with its own retries inside the same window). The task runs outside the serial queue and reports back only through `finalization.done`. It never outlives the room: the room is deleted only after it ("Room lifetime" below). If the worker dies inside the window, the server-side expiry closes the session, as for any runtime that never calls back (docs/12 §1.5).

**Room lifetime (Sol round 4, finding 1).** In the pinned `livekit-agents` 1.8.12 (tag `livekit-agents@1.8.12`, `livekit/agents/ipc/job_proc_lazy_main.py`), the job process registers a handler on the room's `disconnected` event that resolves its shutdown future (lines 315-320, reason `room disconnected`), and `_shutdown_job` then waits at most 15 s for the entrypoint before cancelling it (lines 477-484, `asyncio.wait_for(..., timeout=15)`, then `cancel_and_wait`). Deleting the room disconnects the agent, so a finalization task inside the job would be cancelled about 15 s after `delete_room`. Therefore the room is **not** deleted at `end_flush_ms`:

- **At `end_flush_ms` (E01):** every non-agent participant (guest, staff) is removed with `revoke_token_ts`. The model sessions are already closed by the `ended` row (`ai.session_close`), so no Gemini time is spent. The final `ended` metadata is already published.
- **Until `finalization.done` (E07) or `finalize_window_ms` (E09), whichever comes first:** the room holds only the agent. Then `delete_room` and `ctx.shutdown()`. If the task finished before the flush, the flush row does all of it at once (E06).
- **No new joins.** The removed guest and staff tokens are revoked (`revoke_token_ts`); the worker refuses staff tokens in `ended` (E03), and every guest mint creates a new call key and room ([tokens.md](tokens.md) §1: one room per call, a fresh ULID per mint), so no new guest token names this room. A participant that still connects is removed at once (E10 and E12 staff, E11 guest).
- **`departure_timeout` = 660 s, mandatory (Sol round 5, finding 1).** LiveKit Cloud starts the departure timer when the last **non-agent** participant leaves, so the former 20 s would close the room about 20 s after the flush and the SDK would end the job mid-finalization. The room is therefore created with `departure_timeout` = `finalize_window_ms` + 60 s = 660 s ([tokens.md](tokens.md) §4). The room configuration is set in the guest token's `room_config`, so its owner is **S1-3** (guest token), and S1-4's supervisor relies on it.
- **Side effect: the room timer no longer ends a call when the guest drops.** That job is the supervisor's own: a guest connection lost mid-call starts `guest_grace_ms` (20 s, C11) and, if the guest does not come back, C13 ends the call (`guest_lost`; T05 before connect); a deliberate leave ends it at once (C10, T04). The `ended` row closes the model session at once, so no model runs after a guest is gone for good; the room then holds only the agent until the finalization ends. If the worker itself dies, the agent leaves too; no model can run (the session lived in the job) and the room, now empty, closes after `departure_timeout` (at most 660 s) with nobody in it.
- **Cost bound.** Only in the Frappe-outage case does the room outlive the flush by more than a few seconds: at most `finalize_window_ms` (10 minutes) of LiveKit agent-participant time per call, with no other participant, no model session and no Gemini or OpenRouter spend. In the normal case `finalization.done` arrives within seconds.

**Session liveness during the window (Sol round 2, finding 4).** The limits are in `apps/ai_call_center/ai_call_center/sessions.py`: idle `session_idle_minutes` (default `DEFAULT_IDLE_MINUTES = 15`, line 58), refused once `now - last_activity_at >= idle` (`_expiry_reason`, lines 160-167, reason `ai_session_idle`); absolute `expires_at = started_at + session_absolute_minutes` (default `DEFAULT_ABSOLUTE_MINUTES = 60`, line 59; set at start, lines 200-214; never extended), reason `ai_session_expired`. Every session-bound request advances `last_activity_at` when it binds (lines 294-304), even one that writes nothing. The rule:

- **Keep-alive.** From `start_session` until `end_session`, in every state and through the finalization window, the supervisor makes a session-bound call whenever 4 minutes (`session_keepalive_ms` = 240000) have passed without a successful one. The keep-alive is a replay of the call's `call.requested` event (`calls.record_call_event` with the same `seq`): a committed no-op (`recorded: false`, [events.md](events.md) §3) whose binding touches the session. The finalization writes are first attempted at the end instant, so a reachable Frappe records activity at the end itself.
- **Consequence.** A request is refused once `now - last_activity_at >= idle`, so the idle deadline is `last_activity_at + 15 min`, refused **at** that instant. While Frappe answers the 4-minute keep-alive, the last bind before the end is at most 4 minutes old, so the deadline is at least end + 11 minutes. In the worst case the bounds allow, the last bind was 5 minutes before the end: the deadline is then end + 10 minutes exactly, the instant the retry window closes, so a write attempted inside the window (before end + 10 min) is never refused for idleness; one at exactly end + 10 min would be, and is outside the window anyway. Every later success moves the deadline again. A 15-minute call (plus at most 130 s of `connecting`) and the 10-minute window end well before the absolute deadline.
- **Settings bounds** (S1-6, `AI Settings` validation): `session_idle_minutes` ≥ 15 (keep-alive 4 + window 10 + 1) and `session_absolute_minutes` ≥ ceil((`connect_timeout_ms` + `max_call_ms`) / 60000) + 10 + 5 (33 with the production defaults; the default is 60).
- **If a limit is hit anyway** (Frappe unreachable from at least 5 minutes before the end until past the deadline, or the absolute cap reached): a write refused with `401 session_expired` (`ai_session_idle` or `ai_session_expired`) is terminal: it is not retried, counts as exhausted and is logged as lost (names only), and `end_session` is not attempted (the session is already closed by expiry). What each lost write leaves behind:
  - `calls.end_call_log`: the TP and CRM call logs stay `In Progress` with no end time, duration, final receiver or links (they do not exist at all if `calls.start_call_log` was also lost).
  - `calls.store_transcript`: no `AI Call Transcript` and no pointer comments.
  - `calls.record_call_event`: the missing lifecycle rows (at least `call.ended`), so MIS lacks the call's end, duration and, for an escalation, its outcome split.
  - `call_notify.mark_unanswered`: the escalation's Notification Log rows keep the "Caller waiting" subject and the open toasts are not dismissed.
  - `calls.set_call_live(false)`: `acc_call_live` stays 1 until the stale job clears it ([notifications.md](notifications.md) §6 treats an expired session like an ended one).
  - `session.end_session` (not attempted): the session is already refused by expiry; its pending grants are not revoked by it, but the worker refuses every admission in `ended` and the grants expire on their own 5-minute limit.
  - The reservation ledger is local and is settled in any case.
  S2-8 reports such a call as incomplete, never as passed.

*Why ordering and not a post-close grant.* A narrowly scoped "finalize after close" permission would be a new session mode in the boundary (a credential that is refused for every method but four, for ten minutes), with its own tests and a new way for an ended session to write. Ordering needs no boundary change: the methods already accept the open session, and keeping it open up to 10 minutes longer opens nothing, because the worker refuses admissions and capabilities from the moment the row runs (`worker.refuse_admissions`, E02, E03) and `handoff.validate` is only called by the worker.

**Never connected (Sol finding 8).** Rows T02, T03, T04, T05 and T06 (the spend stop while connecting) end a call that never reached `call.connected` (`never_connected: true` in the JSON). There is no call-log row to end (`calls.start_call_log` runs only at T01) and no transcript (nothing was said), so these rows run no `frappe.call_log_end`, `frappe.store_transcript`, `frappe.mark_unanswered_if_pending` or `frappe.call_live_clear` (no escalation is possible before T01). They settle the ledger and close the AI Session only if one was started (`frappe.end_session_if_started`, after the same barrier for `call.ended`). Expected records: [expected-records.md](expected-records.md) §4.5.

## 5. Invariants

1. **One floor.** At most one of `ai` and `staff` holds the floor. The floor is granted only after the previous holder is verified silent ([floor-control.md](floor-control.md)).
2. **No AI during the staff segment.** In `transferred` and `staff_hold` no model session exists. Any AI audio there is a critical defect (Q7).
3. **Grants die at recovery.** Every row into `ai_recovery`, `returned_to_ai` or `ended` refuses admissions in the worker first, then revokes the pending grants in Frappe. A late Join is refused with clear copy.
4. **Hang up is not Return to AI.** `cap.hang_up` ends the call for everyone; `cap.return_to_ai` keeps the guest with the AI. They are separate controls and separate capabilities.
5. **Escalation cap.** `escalations` counts live escalation requests (including those with no recipients); at `max_escalations` the request is refused before any ticket write.
6. **Monotonic epoch.** Every change of the published metadata increments `epoch` by exactly 1; nothing else does ([room-metadata.md](room-metadata.md) §3). Vector V19 pins the numbers.
7. **Single dispatch.** Any further job request for a room that already has a supervisor, or whose call has ended, is rejected with `terminate=True` (V14).
8. **Mint-time pinning.** The model's input is always the guest identity recorded at mint time; staff are never pinned (`pin_caller` is removed, S1-4).
9. **No staff publish before the grant.** Staff join with publishing disabled (admission and rejoin tokens, [tokens.md](tokens.md) §3). Publishing is granted only by `lk.grant_publish:staff:microphone`, server-side, after the AI is verified silent (T40), on a rejoin in `transferred` (T56) or on Resume (T70); never while the call is in `staff_hold`.
10. **Stamped silence checks.** A `floor.verified` result or a `timer.floor_verify` timeout counts only for the check it answers; once that check is cancelled or replaced it is ignored (G10, G11), even if it was already queued behind the input that cancelled it (V25). Resume (T70) cancels a pending hold check and its timer, so no `floor_verify` timer outlives the hold.
11. **Capabilities are rechecked at consume time.** A queued `cap.*` input is refused if, when the supervisor takes it, it has expired (G12, `401 invalid_capability`) or its claims no longer match the current admission, the staff connection or the revocation instant (G09, `403 capability_mismatch`), before the epoch check (G01).
12. **The room outlives the participants, not the finalization.** At `end_flush_ms` the guest and staff are removed; the room and the agent stay until `finalization.done` or `finalize_window_ms`, then the room is deleted and the job shut down (E01, E06, E07, E09). Deleting the room earlier would end the job and cancel the finalization (pinned SDK).
13. **After the end, the end wins.** In `ended`, a capability is answered `409 call_ended` (E02) whatever else is wrong with it; G01, G09 and G12 apply only before the end.

## 6. Transition table

Rows are tried in order; the first row whose state, event and guard match wins. "any but ended" rows (G, C, Z) apply to every state except `ended`. A target field `(same)` means unchanged.

**Guards:** `cap_expired` (the queued capability's `exp` plus 5 s leeway has passed at consume time); `finalized`, `not_finalized` (the finalization task has reported `finalization.done`); `flushed`, `not_flushed` (`end_flush` has removed the participants and the room is not yet deleted); `cap_claims_stale` (the consume-time recheck of [hold-capability.md](hold-capability.md) §4 failed: admission, connection, revocation or replay); `verify_stale` (no silence check is open, or the result's or timeout's `check` stamp is not the open check's); `cap_epoch_stale` (capability epoch ≠ current epoch); `sid_stale` (connection is not the current one of that identity); `client_initiated`, `transient` (disconnect reason, §3); `live_with_recipients`, `live_no_recipients`, `at_cap`, `not_live` (escalation request vs `max_escalations`); `verify_ai`, `verify_staff_post`, `verify_staff_pre`, `verify_staff_hold`, `verify_done`, `verify_pending` (which silence check is open); `floor_staff`, `floor_not_staff`; `hold_window_ok`, `hold_window_exhausted` (remaining window, §2); `retry_left`, `no_retry_left` (recovery attempts); `rejoin_allowed` (same staff identity, absent, staff grace running, fewer than 2 rejoins).

<!-- generated from call-state.vectors.json -->
| ID | From | Event | Guard | To | Floor | Timers (start / cancel) | Effects (in order) | Audit names |
|---|---|---|---|---|---|---|---|---|
| G12 | any but ended | `cap` | cap_expired | (same) | (same) |  | `worker.reply:401 invalid_capability` | `capability.refused` |
| G09 | any but ended | `cap` | cap_claims_stale | (same) | (same) |  | `worker.reply:403 capability_mismatch` | `capability.refused` |
| G01 | any but ended | `cap` | cap_epoch_stale | (same) | (same) |  | `worker.reply:409 stale_epoch` | `capability.refused` |
| G02 | any but ended | `guest.disconnected` | sid_stale | (same) | (same) |  |  | `late_event.ignored` |
| G03 | any but ended | `staff.disconnected` | sid_stale | (same) | (same) |  |  | `late_event.ignored` |
| G10 | any but ended | `floor.verified` | verify_stale | (same) | (same) |  |  | `late_event.ignored` |
| G05 | any but ended | `job.request` |  | (same) | (same) |  | `job.reject_terminate` | `dispatch.duplicate_rejected` |
| G11 | any but ended | `timer.floor_verify` | verify_stale | (same) | (same) |  |  | `late_event.ignored` |
| G06 | any but ended | `timer.floor_verify` |  | ended (floor_unverifiable, by system) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `lk.remove_participant:staff`, `frappe.mark_unanswered_if_pending`, `frappe.call_live_clear`, `frappe.call_log_end`, `frappe.store_transcript`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session` | `call.ended` |
| A01 | escalation_requested, initial_hold | `staff.token_request` |  | (same) | (same) |  | `frappe.handoff_validate`, `lk.mint_staff_token:no_publish` | `admission.token_issued` |
| A02 | transferred, staff_hold | `staff.token_request` | rejoin_allowed | (same) | (same) |  | `lk.mint_staff_rejoin_token:no_publish` | `admission.rejoin_token_issued` |
| G07 | any but ended | `staff.token_request` |  | (same) | (same) |  | `worker.reply:refused admission_closed` | `admission.refused` |
| T01 | connecting | `call.connected` |  | ai_active | ai | max_call / connect_timeout | `frappe.call_log_start` | `call.connected` |
| T02 | connecting | `timer.connect_timeout` |  | ended (no_show, by system) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session_if_started` | `call.ended` |
| T03 | connecting | `session.failed` |  | ended (ai_unavailable, by system) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session_if_started` | `call.ended` |
| T04 | connecting | `guest.disconnected` | client_initiated | ended (guest_hangup, by guest) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session_if_started` | `call.ended` |
| T05 | connecting | `timer.guest_grace` |  | ended (guest_lost, by system) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session_if_started` | `call.ended` |
| T06 | connecting | `spend.stop` |  | ended (max_duration, by system) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session_if_started` | `call.ended` |
| T10 | ai_active | `ai.escalate` | live_with_recipients | escalation_requested | ai | transition_line, invite_renotify, initial_hold_max / - | `frappe.call_live_set`, `ai.say:transition` | `escalation.requested`, `staff.invited` |
| T11 | ai_active | `ai.escalate` | live_no_recipients | ai_active | ai |  | `frappe.reset_after_recovery:no_recipients`, `ai.say:no_recipients` | `escalation.requested`, `escalation.unanswered`, `ai.recovered` |
| T12 | ai_active | `ai.escalate` | at_cap | ai_active | ai |  | `ai.tool_refuse:escalation_cap` | `escalation.capped` |
| T13 | ai_active | `ai.escalate` | not_live | ai_active | ai |  |  |  |
| T20 | escalation_requested | `timer.transition_line` |  | initial_hold | none |  | `ai.hold` | `hold.started` |
| T21 | escalation_requested | `ai.line_done` |  | initial_hold | none | - / transition_line | `ai.hold` | `hold.started` |
| T22 | escalation_requested | `staff.claimed` |  | staff_admitting | none | floor_verify / transition_line | `lk.revoke_publish:staff`, `ai.say_cut`, `ai.hold`, `floor.verify_silent:ai` | `hold.started`, `admission.started` |
| T30 | initial_hold | `timer.invite_renotify` |  | initial_hold | none |  | `frappe.renotify` | `staff.invited` |
| T31 | initial_hold | `timer.initial_hold_max` |  | ai_recovery (unanswered, pre) | none | - / invite_renotify | `worker.refuse_admissions`, `frappe.reset_after_recovery:unanswered`, `frappe.mark_unanswered`, `ai.release_hold` | `escalation.unanswered` |
| T32 | initial_hold | `staff.claimed` |  | staff_admitting | none | floor_verify / - | `lk.revoke_publish:staff`, `floor.verify_silent:ai` | `admission.started` |
| T33 | initial_hold | `staff.released` |  | (same) | (same) |  |  | `admission.released` |
| T40 | staff_admitting | `floor.verified` | verify_ai | (same) | staff | - / floor_verify | `lk.grant_publish:staff:microphone` | `floor.granted` |
| T41 | staff_admitting | `admission.completed` | floor_staff | transferred | staff | - / invite_renotify, initial_hold_max | `ai.session_close` | `hold.ended`, `staff.joined` |
| T42 | staff_admitting | `admission.completed` | floor_not_staff | (same) | (same) |  | `worker.refuse_completion` | `admission.refused` |
| T43 | staff_admitting | `admission.refused` |  | initial_hold | none | - / floor_verify | `lk.remove_participant:staff` | `admission.refused` |
| T44 | staff_admitting | `staff.released` |  | initial_hold | none | - / floor_verify | `lk.remove_participant:staff` | `admission.released` |
| T45 | staff_admitting | `staff.disconnected` |  | initial_hold | none | - / floor_verify |  | `admission.released` |
| T46 | staff_admitting | `timer.invite_renotify` |  | (same) | (same) |  |  | `renotify.skipped` |
| T47 | staff_admitting | `timer.initial_hold_max` |  | ai_recovery (unanswered, pre) | none | floor_verify / invite_renotify | `worker.refuse_admissions`, `lk.revoke_publish:staff`, `lk.remove_participant:staff`, `frappe.reset_after_recovery:unanswered`, `frappe.mark_unanswered`, `floor.verify_silent:staff` | `escalation.unanswered` |
| T50 | transferred | `cap.hold` | hold_window_ok | staff_hold | none | staff_hold_soft, staff_hold_hard, floor_verify / - | `lk.revoke_publish:staff`, `floor.verify_silent:staff`, `worker.reply:200` | `hold.started` |
| T51 | transferred | `cap.hold` | hold_window_exhausted | (same) | (same) |  | `worker.reply:409 hold_window_exhausted` | `capability.refused` |
| T52 | transferred | `cap.return_to_ai` |  | returned_to_ai (staff_return, post) | none | floor_verify / staff_grace | `worker.reply:200`, `worker.refuse_admissions`, `lk.revoke_publish:staff`, `lk.remove_participant:staff`, `frappe.reset_after_recovery:returned_to_ai`, `floor.verify_silent:staff` | `returned_to_ai` |
| T53 | transferred | `cap.hang_up` |  | ended (staff_hangup, by staff) | none | end_flush, finalize_window / * | `worker.reply:200`, `worker.refuse_admissions`, `ai.session_close`, `lk.remove_participant:staff`, `frappe.mark_unanswered_if_pending`, `frappe.call_live_clear`, `frappe.call_log_end`, `frappe.store_transcript`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session` | `call.ended` |
| T54 | transferred | `staff.disconnected` | client_initiated | ai_recovery (staff_left, post) | none | floor_verify / staff_grace | `worker.refuse_admissions`, `lk.remove_participant:staff`, `frappe.reset_after_recovery:staff_left`, `floor.verify_silent:staff` | `staff.left` |
| T55 | transferred | `staff.disconnected` | transient | (same) | staff | staff_grace / - |  | `staff.reconnecting` |
| T56 | transferred | `staff.reconnected` |  | (same) | staff | - / staff_grace | `lk.grant_publish:staff:microphone` | `staff.reconnected` |
| T57 | transferred | `timer.staff_grace` |  | ai_recovery (staff_left, post) | none | floor_verify / - | `worker.refuse_admissions`, `lk.remove_participant:staff`, `frappe.reset_after_recovery:staff_left`, `floor.verify_silent:staff` | `staff.left` |
| T70 | staff_hold | `cap.resume` |  | transferred | staff | - / staff_hold_soft, staff_hold_hard, floor_verify | `lk.grant_publish:staff:microphone`, `worker.reply:200` | `hold.ended` |
| T71 | staff_hold | `cap.return_to_ai` |  | returned_to_ai (staff_return, post) | none | floor_verify / staff_hold_soft, staff_hold_hard, staff_grace | `worker.reply:200`, `worker.refuse_admissions`, `lk.remove_participant:staff`, `frappe.reset_after_recovery:returned_to_ai`, `floor.verify_silent:staff` | `hold.ended`, `returned_to_ai` |
| T72 | staff_hold | `cap.hang_up` |  | ended (staff_hangup, by staff) | none | end_flush, finalize_window / * | `worker.reply:200`, `worker.refuse_admissions`, `ai.session_close`, `lk.remove_participant:staff`, `frappe.mark_unanswered_if_pending`, `frappe.call_live_clear`, `frappe.call_log_end`, `frappe.store_transcript`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session` | `hold.ended`, `call.ended` |
| T79 | staff_hold | `floor.verified` | verify_staff_hold | (same) | none | - / floor_verify |  | `floor.revoked_verified` |
| T73 | staff_hold | `timer.staff_hold_soft` |  | (same) | none |  |  | `hold.warned` |
| T74 | staff_hold | `timer.staff_hold_hard` |  | ai_recovery (hold_limit, post) | none | floor_verify / staff_hold_soft, staff_grace | `worker.refuse_admissions`, `lk.remove_participant:staff`, `frappe.reset_after_recovery:hold_limit`, `floor.verify_silent:staff` | `hold.ended` |
| T75 | staff_hold | `staff.disconnected` | client_initiated | ai_recovery (staff_left, post) | none | floor_verify / staff_hold_soft, staff_hold_hard, staff_grace | `worker.refuse_admissions`, `lk.remove_participant:staff`, `frappe.reset_after_recovery:staff_left`, `floor.verify_silent:staff` | `hold.ended`, `staff.left` |
| T76 | staff_hold | `staff.disconnected` | transient | (same) | none | staff_grace / - |  | `staff.reconnecting` |
| T77 | staff_hold | `staff.reconnected` |  | (same) | none | floor_verify / staff_grace | `lk.revoke_publish:staff`, `floor.verify_silent:staff` | `staff.reconnected` |
| T78 | staff_hold | `timer.staff_grace` |  | ai_recovery (staff_left, post) | none | floor_verify / staff_hold_soft, staff_hold_hard | `worker.refuse_admissions`, `lk.remove_participant:staff`, `frappe.reset_after_recovery:staff_left`, `floor.verify_silent:staff` | `hold.ended`, `staff.left` |
| T60 | ai_recovery, returned_to_ai | `floor.verified` | verify_staff_post | (same) | none | recovery_start / floor_verify | `ai.session_start:seeded` |  |
| T61 | ai_recovery | `floor.verified` | verify_staff_pre | (same) | none | - / floor_verify | `ai.release_hold` |  |
| T62 | ai_recovery, returned_to_ai | `recovery.ready` | verify_done | ai_active | ai | - / recovery_start | `ai.say:recovery` | `ai.recovered` |
| T63 | ai_recovery, returned_to_ai | `recovery.ready` | verify_pending | (same) | (same) |  | `ai.session_close` | `recovery.refused_unverified` |
| T64 | ai_recovery, returned_to_ai | `recovery.failed` | retry_left | (same) | none | recovery_start / - | `ai.session_start:seeded` | `recovery.retry` |
| T65 | ai_recovery, returned_to_ai | `recovery.failed` | no_retry_left | ended (recovery_failed, by system) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `lk.remove_participant:staff`, `frappe.mark_unanswered_if_pending`, `frappe.call_live_clear`, `frappe.call_log_end`, `frappe.store_transcript`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session` | `recovery.failed`, `call.ended` |
| T66 | ai_recovery, returned_to_ai | `timer.recovery_start` | retry_left | (same) | none | recovery_start / - | `ai.session_close`, `ai.session_start:seeded` | `recovery.retry` |
| T67 | ai_recovery, returned_to_ai | `timer.recovery_start` | no_retry_left | ended (recovery_failed, by system) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `lk.remove_participant:staff`, `frappe.mark_unanswered_if_pending`, `frappe.call_live_clear`, `frappe.call_log_end`, `frappe.store_transcript`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session` | `recovery.failed`, `call.ended` |
| G08 | any but ended | `staff.claimed` |  | (same) | (same) |  | `lk.remove_participant:staff` | `admission.refused` |
| C01 | any but ended | `cap` |  | (same) | (same) |  | `worker.reply:409 action_not_allowed` | `capability.refused` |
| C10 | any but ended | `guest.disconnected` | client_initiated | ended (guest_hangup, by guest) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `lk.remove_participant:staff`, `frappe.mark_unanswered_if_pending`, `frappe.call_live_clear`, `frappe.call_log_end`, `frappe.store_transcript`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session` | `call.ended` |
| C11 | any but ended | `guest.disconnected` | transient | (same) | (same) | guest_grace / - | `ai.interrupt_if_live` | `guest.reconnecting` |
| C12 | any but ended | `guest.reconnected` |  | (same) | (same) | - / guest_grace |  | `guest.reconnected` |
| C13 | any but ended | `timer.guest_grace` |  | ended (guest_lost, by system) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `lk.remove_participant:staff`, `frappe.mark_unanswered_if_pending`, `frappe.call_live_clear`, `frappe.call_log_end`, `frappe.store_transcript`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session` | `call.ended` |
| C15 | ai_active, escalation_requested, initial_hold, staff_admitting, ai_recovery, returned_to_ai | `session.lost` |  | ended (provider_error, by system) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `lk.remove_participant:staff`, `frappe.mark_unanswered_if_pending`, `frappe.call_live_clear`, `frappe.call_log_end`, `frappe.store_transcript`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session` | `call.ended` |
| C14 | any but ended | `timer.max_call` (the state machine's own timer: T01 arms `max_call` with the call's reserved length, and the supervisor's timer raises it when that runs out; the S2-7 guard's stops `max-duration`, `max-turns`, `spend-ceiling`, `context-breach` and `usage-missing` do not use this row: they arrive as `spend.stop`, row C16, with the same end). No goodbye is spoken on this row: `ai.say_if_floor:max_duration` runs with the floor `none`, so LineSpeaker skips it |  | ended (max_duration, by system) | none | end_flush, finalize_window / * | `ai.say_if_floor:max_duration`, `worker.refuse_admissions`, `ai.session_close`, `lk.remove_participant:staff`, `frappe.mark_unanswered_if_pending`, `frappe.call_live_clear`, `frappe.call_log_end`, `frappe.store_transcript`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session` | `call.ended` |
| C16 | any but ended | `spend.stop` |  | ended (max_duration, by system) | none | end_flush, finalize_window / * | `worker.refuse_admissions`, `ai.session_close`, `lk.remove_participant:staff`, `frappe.mark_unanswered_if_pending`, `frappe.call_live_clear`, `frappe.call_log_end`, `frappe.store_transcript`, `ledger.settle`, `worker.await_finalization`, `frappe.end_session` | `call.ended` |
| E01 | ended | `timer.end_flush` | not_finalized | (same) | (same) |  | `lk.remove_participants:non_agent` |  |
| E06 | ended | `timer.end_flush` | finalized | (same) | (same) |  | `lk.remove_participants:non_agent`, `lk.delete_room`, `job.shutdown` |  |
| E07 | ended | `finalization.done` | flushed | (same) | (same) | - / finalize_window | `lk.delete_room`, `job.shutdown` | `finalization.completed` |
| E08 | ended | `finalization.done` | not_flushed | (same) | (same) | - / finalize_window |  | `finalization.completed` |
| E09 | ended | `timer.finalize_window` |  | (same) | (same) |  | `worker.abandon_finalization`, `lk.delete_room`, `job.shutdown` | `finalization.abandoned` |
| E02 | ended | `cap` |  | (same) | (same) |  | `worker.reply:409 call_ended` | `capability.refused` |
| E03 | ended | `staff.token_request` |  | (same) | (same) |  | `worker.reply:refused admission_closed` | `admission.refused` |
| E04 | ended | `job.request` |  | (same) | (same) |  | `job.reject_terminate` | `dispatch.duplicate_rejected` |
| E10 | ended | `staff.claimed` |  | (same) | (same) |  | `lk.remove_participant:staff` | `admission.refused` |
| E11 | ended | `guest.reconnected` |  | (same) | (same) |  | `lk.remove_participant:guest` | `late_event.ignored` |
| E12 | ended | `staff.reconnected` |  | (same) | (same) |  | `lk.remove_participant:staff` | `admission.refused` |
| E05 | ended | `*` |  | (same) | (same) |  |  | `late_event.ignored` |
| Z01 | any but ended | `*` |  | (same) | (same) |  |  | `event.ignored` |

## 7. Vectors

Each vector starts in `connecting` at time 0 with epoch 1 and the production settings (a vector may override settings). Each step has an absolute time on the fake clock, an input and the expected result: the matching row, and optionally the state, floor, epoch, notice, hold, escalation count, end reason, effects (an ordered subsequence of the row's effects), audit names, armed timer deadlines and cancelled timers. A step named `timer.<name>` asserts that the timer is armed for exactly that instant. Capability steps carry `epoch: "current"` or `"stale"`, and `claims: "stale"` when the consume-time recheck fails (default `"current"`). A `floor.verified` or `timer.floor_verify` step may carry `check: "stale"` (for a cancelled or replaced check; default `"current"`). A timer step marked `queued: true` fired before the previous input was consumed: the checker requires that its timer was cancelled at or after its deadline and that it is stale. `claims: "expired"` marks a capability that expired while queued.

| Group | Vectors |
|---|---|
| Main paths | V01 happy path, V02 nobody answers, V03 no recipients and escalation cap, V04 hold limits, V05 test cap and hold window, V09 Return to AI twice |
| Hang-ups | V01, V10, V11, V12a-V12h: a guest hang-up and a staff hang-up attempt in every non-ended state |
| Sol's races | `delayed_disconnect` V06, V15; `duplicate_dispatch` V14; `pending_invite` V02; `reconnect_race` V06, V08, V15, V18, V22; `staff_drop_on_hold` V06; `failed_recovery` V07, V08; `immediate_resume` V21 (after Hold), V22 (after a rejoin on hold), V25; `revoke_while_queued` V23; `queued_stale_timeout` V25; `expired_while_queued` V26; `late_finalization` V27 |
| Admission edges | V13, V17, V18 |
| Publish grant | V01, V21 (T40 grant after the AI is silent, T70 on Resume), V22 (no grant on a rejoin on hold), V23 (T56 grant on a rejoin in `transferred`) |
| Finalization order | V01, V05, V21, V22, V23 (final writes, then `worker.await_finalization`, then `end_session`); V01, V21 (`finalization.done` after the flush: room deleted then), V24 (before the flush: one row does it all), V27 (Frappe down at the end, recovers after 3 minutes; late joins removed), V28 (no report within the window: backstop) |
| Queued inputs | V25 (stale `floor_verify` timeout queued behind Resume), V26 (capability expired while queued), V23 (revoked while queued) |
| Never connected | V12a, V16a, V16b, V24 |
| Fail closed | V16a, V16b, V17 |
| Epoch | V19 |
| Spend stop and provider error (S1-4c F1): each stop in every state with a model session, the stop while connecting, a provider error in every state with an open session, two errors, a stop with a hang-up at the same moment | V42-V57 (`spend.stop` rows T06, C16; `session.lost` row C15) |
| Expected records ([expected-records.md](expected-records.md)) | AH-A (AH-01..AH-04), AH-05, AH-06, AH-07, AH-08 |

The S1-4 Python test loads the same JSON, drives the supervisor with a virtual clock (upstream `virtual_time.py`, RESEARCH-native-reuse S1-4) and fake rooms, and asserts the same expectations. The reservation side of a duplicate dispatch (the `on_request` check before any supervisor exists) is specified in [call-token-api.md](call-token-api.md) §6.

## 8. Client rules

- Clients render state, floor, hold, notice and timers from room metadata only, and ignore a metadata document whose `epoch` is not greater than the last one applied.
- If the agent participant leaves while the last metadata is not `ended`, the client shows "Call ended" after 5 s and disconnects (worker or job died). The ledger marks the reservation ambiguous ([call-token-api.md](call-token-api.md) §6) and a stale-clear job clears `acc_call_live` ([notifications.md](notifications.md) §6).
- `lk.agent.state` may drive the speaking animation only while `agent_phase` is `live`; after `aclose()` it is stale (W0 §1.b).

## 9. Open items

| Item | Status | Proof owner |
|---|---|---|
| Second `AgentSession` after `aclose()` in one job (B′) | source-confirmed, not run | S1-4 first CI probe (failure means Option B) |
| `DisconnectReason` mapping (§3) | UNVERIFIED | S1-4 |
| `ConversationHold` silence counts as "AI verified silent" | UNVERIFIED (no audio measured) | S1-4 test with the upstream fake I/O, then the first live staff-join call |
| Pre-rendered `say(audio=...)` on the real Gemini output path | UNVERIFIED | S1-5 CI with FakeLLM; first counted hold call (R2 §1a) |
| Long-session behaviour of `gemini-3.8-live` past 10 minutes | UNVERIFIED | S1-5 |
| `recipients` count in the `ticket.escalate` result | new field | S1-9 |
| LiveKit refuses a staff publish before T40 and throughout `staff_hold` (token without publish rights, then the full-object grant) | test | S1-4 against the fake room; the first live staff-join call ([floor-control.md](floor-control.md) §6) |
| A transient Frappe failure during the `ended` finalization is retried and `end_session` runs only afterwards; exhaustion after 10 minutes logs the loss | test | S1-4 with S1-7 and S1-8 (fake clock, failing then recovering fake Frappe) |
| **Pinned-SDK integration check and Cloud acceptance (Sol rounds 4 and 5):** with the real `livekit-agents` 1.8.12 job runner, a room created with `departure_timeout` 660 s, on the Cloud project, in **separate runs**: (a) Frappe is down at the end and recovers after 3 minutes: at `end_flush_ms` the guest and staff are removed, the room stays open with the agent alone and the job keeps running (no `room disconnected` shutdown, no entrypoint cancellation); the writes and `end_session` complete; only then is the room deleted and the job process exits (V27); (b) Frappe stays down: the job survives until the 600 s backstop (E09), then the room is deleted and the job exits (V28). A third check: a guest that drops mid-call and does not return ends the call after `guest_grace_ms` with the model session closed (C11, C13) | test | S1-4 (job and supervisor), S1-3 (`room_config`), first live call on the Cloud project |
| Session liveness: keep-alive every 4 min; Frappe recovers 1 minute **before** the idle deadline (writes and `end_session` succeed) and 1 minute **after** it (first write refused `ai_session_idle`, treated as exhausted, nothing retried, loss logged, `end_session` not attempted); the same for the absolute deadline; settings validation refuses limits below the bounds | test | S1-4 (worker, fake clock) with the Frappe session tests (S1-6 for the settings bounds) |
