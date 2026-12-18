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
| Staff | `RoomService.update_participant(room, identity, permission=ParticipantPermission(can_publish=False, can_subscribe=True, can_publish_data=False))` (livekit-api `room_service.py:190`). The server unpublishes the participant's tracks. | the Desk panel shows "On hold" and disables its mute toggle; `mute_published_track` is never relied on |
| Staff, Resume | `update_participant(... can_publish=True, can_publish_sources=["microphone"], can_publish_data=False)`. Only the microphone is restored; never camera or screen share. | the panel republishes the microphone after `ParticipantPermissionsChanged` |
| Staff, leaving the call (recovery, Return to AI, end) | `remove_participant(room, identity)` with `revoke_token_ts` = now, so the same token cannot rejoin ([tokens.md](tokens.md) §5) | panel shows the reason |
| AI | the model session is held (`ConversationHold`: output interrupted and disabled, input unlinked) or closed (`aclose()`, which unpublishes the agent audio track). The supervisor itself publishes no audio track at any time. | none |

`mute_published_track` relies on a cooperative client and cannot satisfy a server-enforced assertion (RESEARCH-native-reuse A-12, B-03), so it is never the enforcing step.

## 3. Verify silent before grant

Before the floor moves to the other party, the supervisor verifies that the previous holder is silent:

1. **Staff silent** means: the staff participant has no published audio track (`TrackUnpublished` seen, or no microphone publication in the participant's track list), or the participant is gone. Muted-but-published does **not** count.
2. **AI silent** means: the model session is held or closed, its audio output reports no playout in progress, and the agent participant has no audio track publication that is unmuted and carrying audio. Measuring energy with `rtc.AudioStream` on the agent track (RESEARCH-native-reuse S1-4, `echo-agent.py`) is the evidence; the threshold and window are **S1-4's** to fix and test (suggested: RMS below -50 dBFS for 300 ms).
3. The check runs for at most `floor_verify_ms` (2000). The result is the `floor.verified` input. If the deadline passes, the call **fails closed**: row G06 ends it with `floor_unverifiable`. Nobody is granted a floor that could overlap.
4. A staff member who reconnects while on hold (`staff.reconnected` in `staff_hold`) is revoked again and re-verified (row T77): a full rejoin with a fresh token would otherwise publish again.

Where the check sits in the table: staff claim → verify AI (T22, T32, then T40); staff hold → verify staff (T50, T79); every post-transfer recovery and Return to AI → verify staff before the new model session starts (T52, T54, T57, T71, T74, T75, T78, then T60); pre-transfer recovery with a staff member mid-admission → verify staff before the held session is released (T47, then T61).

## 4. Transcription off on every session

Every `AgentSession` the worker starts (the first one and every recovery session) uses `RoomOptions(text_input=False, text_output=False, participant_identity=<mint-time guest identity>, close_on_disconnect=False)`. `text_output` defaults to enabled when omitted (`room_io/types.py:119,160`), which streams `lk.transcription` to every subscriber, staff browsers included (R2 risk 1). Shipping first as S1-0; S1-4 applies it to recovery sessions.

Test (S1-0, S1-4): a fake room subscriber in the guest role and one in the staff role receive zero `lk.transcription` text streams and zero transcription segments from an initial and a recovery session.

## 5. Data channel

- Guest: `can_publish_data=True`, used only for the four caller-channel RPCs (`receptionist.state`, `receptionist.verification.deliver`, `receptionist.verification.submit`, `receptionist.confirmation.answer`; `caller_channel.py:42-46`). The worker registers no other RPC method and no data or text-stream handler; `text_input=False` disables the SDK chat input. Every RPC checks that the caller identity is the mint-time guest identity and the room is this call's room.
- Staff: `can_publish_data=False` in the token and in every permission update. Staff actions travel only as Frappe-signed capabilities over HTTPS ([hold-capability.md](hold-capability.md)).
- Agent/supervisor: publishes room metadata through the server API, not over the data channel.

## 6. Proof obligations

| Item | Status | Owner |
|---|---|---|
| `update_participant(can_publish=False)` unpublishes immediately without a forced reconnect; restore works | UNVERIFIED (docs only) | S1-4 tests against the fake room, then the first live staff-join call |
| Revoke, restore, reconnect and fail-closed behaviour | to prove before live acceptance (R2 item 4) | S1-4 |
| Silence detection thresholds (§3) | to fix | S1-4 |
| Zero transcription events to guest and staff | test | S1-0, S1-4 |
| Guest RPC works with `can_publish_data=True` and the worker rejects any other data | test | S1-3 |
