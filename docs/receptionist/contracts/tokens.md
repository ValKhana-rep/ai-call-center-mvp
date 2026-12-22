# LiveKit tokens and room configuration (contract `acc-receptionist/1`)

All tokens are minted by the worker (livekit-api 1.2.3 `AccessToken`; W0 §3). Frappe never mints a LiveKit token and holds no LiveKit credential (docs/12 §1.10). Every grant is set **explicitly**, including the ones whose default would already be right (RESEARCH-native-reuse B-01), because the serializer drops `None` (`access_token.py:167-174`) and LiveKit's documented defaults disagree in places (W0 §3).

## 1. Names

| Name | Form | Notes |
|---|---|---|
| Room / call key | `acc-call-<ulid>` (26 lower-case Crockford base32 characters) | one room per call; the AI Session's `external_session_ref` (under 140 characters, never hashed) |
| Guest identity | `guest-<ulid>` (a second, independent ULID) | recorded in the reservation at mint time; the only identity the model listens to |
| Staff identity | the Frappe user name of the admitted staff member (as today, `handoff.py` `RoomGrant`) | from `handoff.validate`, never from the request |

## 2. Guest token

| Claim | Value |
|---|---|
| `identity` | `guest-<ulid>` |
| `name` | `Guest` |
| `ttl` | 120 s (initial connect window only; a token's TTL does not bound the session, RESEARCH-native-reuse S1-3) |
| `attributes` | `{"acc.role": "guest"}`: informational, server-set; never used by any client or the worker for a decision |
| `metadata` | none |
| `video.room_join` | `true` |
| `video.room` | the call key |
| `video.can_publish` | `true` |
| `video.can_publish_sources` | `["microphone"]` |
| `video.can_subscribe` | `true` |
| `video.can_publish_data` | `true`: the four caller-channel RPCs need it (formerly `agent/demo/caller.js:70`; the page was retired in S2-10, the RPC surface stays); the data surface is limited by the worker ([floor-control.md](floor-control.md) §5) |
| `video.can_update_own_metadata` | `false` |
| `video.hidden`, `video.recorder`, `video.room_admin`, `video.room_create`, `video.room_list`, `video.room_record`, `video.agent`, `video.can_manage_agent_session` | `false` |
| `room_config` | §4 |

## 3. Staff tokens

**Admission token** (minted when `POST /handoff/room-token` passes `handoff.validate`, row A01, effect `lk.mint_staff_token:no_publish`). **Publishing is disabled in the token** (Sol finding 1): a staff member can join, subscribe and hear the hold, but cannot publish anything until the worker grants the microphone server-side with the full `ParticipantPermission` after the AI is verified silent (T40, `lk.grant_publish:staff:microphone`, [floor-control.md](floor-control.md) §2). Before this change the token carried `can_publish=true`, so staff could speak over the AI between connecting and the floor check.

| Claim | Value |
|---|---|
| `identity` / `name` | staff user / display name from `handoff.validate` |
| `ttl` | 120 s |
| `video.room_join`, `video.room` | `true`, the call key |
| `video.can_publish` | `false` (set explicitly) |
| `video.can_publish_sources` | `[]` (set explicitly: no publish source) |
| `video.can_subscribe` | `true` |
| `video.can_publish_data` | `false` |
| `video.can_update_own_metadata` | `false` |
| every other grant listed for the guest | `false` |
| `room_config` | none (a staff token never creates or configures a room) |

**Rejoin token** (row A02): only in `transferred` or `staff_hold`, only for the identity of the current admission, only while that identity is absent and the staff grace is running, at most 2 per admission, presented with the same handoff token the admission used (the worker keeps its hash for the admission; `handoff.validate` is not called again because the grant is consumed). Effect `lk.mint_staff_rejoin_token:no_publish`. Same claims as the admission token (**publishing disabled**), `ttl` 30 s. A rejoin in `transferred` is granted the microphone on connect (T56: the floor is the staff member's and no model session exists). A rejoin in `staff_hold` stays without publishing: T77 re-sends the full deny object (defensive, in case a token with publish rights was ever minted) and re-verifies silence; the microphone comes back only on Resume (T70).

## 4. Room configuration (in the guest token)

`AccessToken.with_room_config(RoomConfiguration(...))` (`access_token.py:266-268`). It applies only when the room is first created, so a replayed or second token for an existing room cannot change it or dispatch again (W0 §1.d).

| Field | Value | Why |
|---|---|---|
| `name` | the call key | |
| `agents` | `[RoomAgentDispatch(agent_name="ai-receptionist", metadata=<dispatch metadata>, restart_policy=JRP_NEVER)]` | `JRP_ON_FAILURE` is the proto default and would re-dispatch a failed paid job (R2 risk 2) |
| `max_participants` | 3 | guest, staff and one rejoin overlap; whether agents count is UNVERIFIED (docs say they do not); the supervisor removes any second guest or second staff identity regardless |
| `empty_timeout` | 30 s | a room nobody joined is closed soon after the 120 s token window |
| `departure_timeout` | **660 s, mandatory** | `finalize_window_ms` + 60 s. LiveKit Cloud starts this timer when the last non-agent participant leaves; after the end flush the room holds only the agent while the finalization runs, so a shorter value would close the room and end the job ([call-state.md](call-state.md) §4 "Room lifetime"). A guest who drops mid-call is handled by the supervisor's own `guest_grace_ms` (C11, C13), not by this timer. Owner: S1-3 (it sets `room_config`) |
| `metadata` | none at creation; the supervisor writes the first document | |

**Dispatch metadata** (opaque, at most 256 bytes, compact JSON): `{"v":1,"reservation":"res-<ulid>","ctx":"ctx-<22 base64url chars>"|null}`. It transits LiveKit Cloud, so it carries **no chat text and no personal data**, only references. The worker treats it as untrusted input: `on_request` parses it strictly (unknown keys, wrong formats or over-length reject the job), then validates the reservation and context reference against its own ledger and the job's room ([call-token-api.md](call-token-api.md) §6, [chat-context.md](chat-context.md) §5). It is never read from `JobAcceptArguments.metadata`.

## 5. Revocation (`revoke_token_ts`)

`remove_participant` with `revoke_token_ts` set to the current time makes tokens issued before that instant unusable for rejoining for the documented window (RESEARCH-native-reuse B-02; R2 item 14). Used:

| When | Who |
|---|---|
| AI recovery, Return to AI, staff hold hard limit, staff left after the grace | the staff participant (even if already disconnected) |
| Call end (any reason) | the staff participant at once; the guest and any other non-agent participant at `end_flush_ms`; `delete_room` only after the finalization reports done or `finalize_window_ms` passes ([call-state.md](call-state.md) §4 "Room lifetime") |
| A second guest or staff identity appears | that participant |

`handoff.release` and recovery also revoke the Frappe grants (a recovery reset revokes the pending grants of its own escalation only, [desk-methods.md](desk-methods.md) §4; the call end revokes all of them through `revoke_for_session`, `handoff.py:296`), so a staff member who held a grant but never connected cannot be admitted later: the worker refuses at once (`worker.refuse_admissions`) and `handoff.validate` refuses with `grant_revoked`.

**UNVERIFIED** (owner of the proof: **S1-4**, then the first live staff-join call): the Cloud project honours `revoke_token_ts` on rejoin, and an old grant is denied after a reconnect (R2 item 14).

## 6. Not allowed

- A client-sent `room_config`, agent name, identity, room name, attributes or metadata in the token request (refused as `unknown_field`).
- `TokenSource.endpoint` in the browser: it caches valid tokens (`TokenSource.ts:35-47`); clients use a plain `fetch` ([call-token-api.md](call-token-api.md) §2).
- Token or room names in logs other than the call key; never a token value.

## 7. Proof obligations

| Item | Owner |
|---|---|
| Decoded guest and staff tokens equal §2 and §3 exactly, every grant explicit; the admission and rejoin tokens decode to `can_publish=false` and `can_publish_sources=[]` | S1-3 (guest), S1-4 (staff, rejoin) |
| **LiveKit refuses a staff publish before the grant and throughout hold:** a staff client connected with the admission token tries to publish a microphone track before T40 and is refused (no track published); after T40 it publishes; after T50 (Hold) and after a T77 rejoin on hold every publish attempt is refused until T70 (Resume) | S1-4 against the fake room (asserting the exact permission objects), then the first live staff-join call on the Cloud project |
| `room_config` present only in the guest token; `JRP_NEVER` set | S1-3 |
| `max_participants`, `empty_timeout` semantics on the Cloud project | UNVERIFIED, S1-3 documentation check plus the first live call |
| `departure_timeout` = 660 s in the decoded guest token's `room_config`; the Cloud acceptance runs of [call-state.md](call-state.md) §9 (job survives a 3-minute Frappe outage, and the 600 s backstop) | S1-3 (token), S1-4 (runs) |
| A token for an existing room does not re-dispatch | S1-3 race test (duplicate-dispatch vector V14 covers the supervisor side) |
