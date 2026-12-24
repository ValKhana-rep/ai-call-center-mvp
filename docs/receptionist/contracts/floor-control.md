# Floor control (contract `acc-receptionist/1`)

Sources: SYNTHESIS §3 ("before granting the floor to the other party, the old publisher is revoked or muted and no live audio is verified"), R2-SYNTHESIS §1 items 4 and 5, RESEARCH-native-reuse §3 conflict 4, W0-SPIKE §1.

## 1. One floor owner

The call has one floor owner besides the guest: `ai`, `staff` or `none`. The guest always keeps their microphone (they are never floor-controlled by the server). The floor per state is fixed by [call-state.md](call-state.md) §1 and published in room metadata (`floor`).

| Floor | Who may produce audio the guest hears |
|---|---|
| `ai` | the model session's audio output only |
| `staff` | the admitted staff participant's microphone only |
| `none` | nobody (client hold music and pre-rendered client cues are local to the browser, not room audio) |

## 2. Enforcement: server permission first, mute is UX

| Party | Enforcing step (server-side) | UX only |
|---|---|---|
| Staff, revoke (hold, and every revoke before the floor moves) | `RoomService.update_participant(UpdateParticipantRequest(room=<room>, identity=<staff identity>, permission=ParticipantPermission(can_publish=False, can_subscribe=True, can_publish_sources=[], can_publish_data=False)))` (python-sdks livekit-api `room_service.py:286`). The server unpublishes the participant's tracks; staff keep hearing the call. | the Desk panel shows "On hold" and disables its mute toggle; `mute_published_track` is never relied on |
| Staff, grant (`lk.grant_publish:staff:microphone`: the floor moves to staff after the AI is verified silent, T40; a rejoin in `transferred`, T56; Resume, T70). Staff tokens carry no publish right ([tokens.md](tokens.md) §3), so this call is the only way staff ever publish, and it is never made while the call is in `staff_hold` | `RoomService.update_participant(UpdateParticipantRequest(room=<room>, identity=<staff identity>, permission=ParticipantPermission(can_publish=True, can_subscribe=True, can_publish_sources=[TrackSource.MICROPHONE], can_publish_data=False)))`. Only the microphone is granted; never camera or screen share. | the panel publishes the microphone only after `ParticipantPermissionsChanged` reports `canPublish`; it never tries to publish at connect |
| Staff, leaving the call (recovery, Return to AI, end) | `remove_participant(room, identity)` with `revoke_token_ts` = now, so the same token cannot rejoin ([tokens.md](tokens.md) §5) | panel shows the reason |
| AI | the model session is held (`ConversationHold`: output interrupted and disabled, input unlinked) or closed (`aclose()`, which unpublishes the agent audio track). The supervisor itself publishes no audio track at any time. | none |

`mute_published_track` relies on a cooperative client and cannot satisfy a server-enforced assertion (RESEARCH-native-reuse A-12, B-03), so it is never the enforcing step.

**Full-object rule.** Every `update_participant` call in these contracts (revoke, grant, hold and every re-revoke) sends the complete `ParticipantPermission` written out above, never a partial one. The update replaces the participant's whole permission, and proto3 reads an unset bool as `False`: a grant without `can_subscribe=True` would deafen the staff member, and one without `can_publish_data=False` written out leaves that intent implicit. The fields not listed (`hidden`, `recorder`, `can_update_metadata`, `agent`, `can_subscribe_metrics`, `can_manage_agent_session`) stay `False`, which matches the staff token ([tokens.md](tokens.md); the token itself also has `can_publish=false`). A test asserts the exact request object for each call.

**Enum spelling.** `ParticipantPermission.can_publish_sources` is a repeated protobuf enum: use `TrackSource.MICROPHONE` (uppercase, from `livekit.protocol.models`). The token's `VideoGrants.can_publish_sources` is a list of lowercase strings (`["microphone"]`, [tokens.md](tokens.md)). Passing the string form to `ParticipantPermission` is wrong.

## 3. Verify silent before grant

Before the floor moves to the other party, the supervisor verifies that the previous holder is silent:

1. **Staff silent** means: the staff participant has no published audio track (`TrackUnpublished` seen, or no microphone publication in the participant's track list), or the participant is gone. Muted-but-published does **not** count while the microphone grant may still stand (no revoke or removal was answered and the person has not left): a mute can be undone at any moment, so only no microphone track, or being gone, counts. Once a revoke or removal is answered, a muted or unsubscribed track counts as silent. While the worker's connection is down or the person is only listed as last seen, a confirmed revoke or removal (after the last grant, for this connection) counts even if the cached list still shows a track.
2. **AI silent** means: the model session is held or closed, its audio output reports no playout in progress, and the agent participant has no audio track publication that is unmuted and carrying audio. Measuring energy with `rtc.AudioStream` on the agent track (RESEARCH-native-reuse S1-4, `echo-agent.py`) is the evidence; the threshold and window are **S1-4's** to fix and test (suggested: RMS below -50 dBFS for 300 ms). For a held session, "no playout in progress" is read from the session itself, all at one moment: output is off, the hold's interrupt was delivered without an error, no speech that can still make sound is left (a speech is over when it is done, or when it is interrupted and its last generation is done, although its tool may still run), the only audio publication is the session's own, and no frame is buffered or queued on it; whatever cannot be read counts as playing.
3. The check runs for at most `floor_verify_ms` (2000), counted from the start of the check: the `floor_verify` timer armed with the row is set anew, with the same stamp, when `floor.verify_silent` runs, so the row's earlier requests do not use the time up. The advisory mute has one limit of 0.5 s for all tracks together. The result is the `floor.verified` input. If the deadline passes, the call **fails closed**: row G06 ends it with `floor_unverifiable`. Nobody is granted a floor that could overlap.
4. A staff member who reconnects while on hold (`staff.reconnected` in `staff_hold`) joins with a rejoin token that cannot publish; the worker still re-sends the full deny object and re-verifies (row T77), so a token minted with publish rights by mistake is caught.
5. **Stamped checks.** Each `floor.verify_silent` starts a new numbered check, and its result carries the number. Its timeout input (`timer.floor_verify`) carries the same number. When the check is cancelled (Resume T70, admission end T43-T45) or replaced by a new one, a later result for it is ignored (row G10), its `floor_verify` timer is cancelled with it, and a timeout for it that had already fired and was waiting in the serial queue is discarded when consumed (row G11, vector V25), so it can no longer end a resumed call through G06. Resume therefore never leaves a `floor_verify` timer armed in `transferred` (vectors V21 and V22): the hold check only proves the staff member is silent, and Resume hands the floor back to the same staff member.

Where the check sits in the table: staff claim → pin the deny object and verify AI (T22, T32), then grant the staff microphone (T40); staff hold → verify staff (T50, T79; Resume T70 cancels a pending check); every post-transfer recovery and Return to AI → verify staff before the new model session starts (T52, T54, T57, T71, T74, T75, T78, then T60); pre-transfer recovery with a staff member mid-admission → verify staff before the held session is released (T47, then T61).

## 4. Transcription off on every session

Every `AgentSession` the worker starts (the first one and every recovery session) uses `RoomOptions(text_input=False, text_output=False, participant_identity=<mint-time guest identity>, close_on_disconnect=False)`. `text_output` defaults to enabled when omitted (`room_io/types.py:119,160`), which streams `lk.transcription` to every subscriber, staff browsers included (R2 risk 1). Shipping first as S1-0; S1-4 applies it to recovery sessions.

Test (S1-0, S1-4): a fake room subscriber in the guest role and one in the staff role receive zero `lk.transcription` text streams and zero transcription segments from an initial and a recovery session.

**Behavioural proof of B-20 (A-3).** The config-level test above (shipped in #87) is not enough. S1-4 vendors the upstream fake set of the pinned `livekit-agents` (fake room, fake participants, fake I/O) and adds a behavioural test:

1. Build the session exactly as the worker does, through the pinned `RoomIO` with the `RoomOptions` above, for an initial and a recovery session.
2. Inject **user** transcript events (the guest's `user_input_transcribed`, interim and final) and **agent** transcript events (assistant speech with synchronized transcription) through that `RoomIO`.
3. Assert **zero** `lk.transcription` text-stream deliveries and zero transcription segments at a subscriber in the guest role and one in the staff role.
4. **Enabled control:** the same injection with `text_output` left at its default (enabled) must deliver at least one `lk.transcription` stream to each subscriber. If the control sees nothing, the test fails: it proves the test can detect a delivery.

S2-8 asserts the same at the browser level in the offline fake-LiveKit run: no `lk.transcription` text stream reaches the Wren call panel or the Desk panel.

## 5. Data channel

- Guest: `can_publish_data=True`, used only for the three caller-channel RPCs (`receptionist.state`, `receptionist.verification.submit`, `receptionist.confirmation.answer`; `caller_channel.py`). The three are registered once per call, after a first AI session start that succeeded (a failed first start ends the call, and nothing is registered); each request is answered by the adopted AI session only. The worker registers no other RPC method and no data or text-stream handler; `text_input=False` disables the SDK chat input. Every RPC checks that the caller identity is the mint-time guest identity and the room is this call's room.
- Staff: `can_publish_data=False` in the token and in every permission update. Staff actions travel only as Frappe-signed capabilities over HTTPS ([hold-capability.md](hold-capability.md)).
- Agent/supervisor: publishes room metadata through the server API, not over the data channel.

## 6. Proof obligations

| Item | Status | Owner |
|---|---|---|
| The revoke `update_participant` (full object, §2) unpublishes immediately without a forced reconnect and staff still hear the call; the grant object enables the microphone only | UNVERIFIED (docs only) | S1-4 tests against the fake room, then the first live staff-join call |
| Revoke, grant, reconnect and fail-closed behaviour | to prove before live acceptance (R2 item 4) | S1-4 |
| LiveKit refuses a staff publish before the T40 grant, throughout `staff_hold` and after a rejoin on hold, until T70 ([tokens.md](tokens.md) §7) | test | S1-4 (fake room), first live staff-join call |
| A late `floor.verified` for a cancelled check is ignored and no `floor_verify` timer survives Resume (V21, V22) | test | S1-4 (JSON vectors) |
| Silence detection thresholds (§3) | to fix | S1-4 |
| Zero transcription events to guest and staff (config test) | test | S1-0, S1-4 |
| Behavioural B-20 proof with injected user and agent transcripts through the pinned `RoomIO`, plus the enabled control (A-3) | test | S1-4 (vendors the upstream fakes), S2-8 (browser level) |
| Guest RPC works with `can_publish_data=True` and the worker rejects any other data | test | S1-3 |
