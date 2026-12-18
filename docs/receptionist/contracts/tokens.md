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
| `video.can_publish_data` | `true`: the four caller-channel RPCs need it (`agent/demo/caller.js:70`); the data surface is limited by the worker ([floor-control.md](floor-control.md) §5) |
| `video.can_update_own_metadata` | `false` |
| `video.hidden`, `video.recorder`, `video.room_admin`, `video.room_create`, `video.room_list`, `video.room_record`, `video.agent`, `video.can_manage_agent_session` | `false` |
| `room_config` | §4 |

## 3. Staff tokens

**Admission token** (minted when `POST /handoff/room-token` passes `handoff.validate`, rows A01):

| Claim | Value |
|---|---|
| `identity` / `name` | staff user / display name from `handoff.validate` |
| `ttl` | 120 s |
| `video.room_join`, `video.room` | `true`, the call key |
| `video.can_publish`, `video.can_publish_sources` | `true`, `["microphone"]` |
| `video.can_subscribe` | `true` |
| `video.can_publish_data` | `false` |
| `video.can_update_own_metadata` | `false` |
| every other grant listed for the guest | `false` |
| `room_config` | none (a staff token never creates or configures a room) |

**Rejoin token** (row A02): only in `transferred` or `staff_hold`, only for the identity of the current admission, only while that identity is absent and the staff grace is running, at most 2 per admission, presented with the same handoff token the admission used (the worker keeps its hash for the admission; `handoff.validate` is not called again because the grant is consumed). Same claims as the admission token, `ttl` 30 s. A rejoin in `staff_hold` is revoked again on connect (T77).

## 4. Room configuration (in the guest token)

`AccessToken.with_room_config(RoomConfiguration(...))` (`access_token.py:266-268`). It applies only when the room is first created, so a replayed or second token for an existing room cannot change it or dispatch again (W0 §1.d).

| Field | Value | Why |
|---|---|---|
| `name` | the call key | |
| `agents` | `[RoomAgentDispatch(agent_name="ai-receptionist", metadata=<dispatch metadata>, restart_policy=JRP_NEVER)]` | `JRP_ON_FAILURE` is the proto default and would re-dispatch a failed paid job (R2 risk 2) |
| `max_participants` | 3 | guest, staff and one rejoin overlap; whether agents count is UNVERIFIED (docs say they do not); the supervisor removes any second guest or second staff identity regardless |
| `empty_timeout` | 30 s | a room nobody joined is closed soon after the 120 s token window |
| `departure_timeout` | 20 s | equal to the guest grace |
| `metadata` | none at creation; the supervisor writes the first document | |

**Dispatch metadata** (opaque, at most 256 bytes, compact JSON): `{"v":1,"reservation":"res-<ulid>","ctx":"ctx-<22 base64url chars>"|null}`. It transits LiveKit Cloud, so it carries **no chat text and no personal data**, only references. The worker treats it as untrusted input: `on_request` parses it strictly (unknown keys, wrong formats or over-length reject the job), then validates the reservation and context reference against its own ledger and the job's room ([call-token-api.md](call-token-api.md) §6, [chat-context.md](chat-context.md) §5). It is never read from `JobAcceptArguments.metadata`.

## 5. Revocation (`revoke_token_ts`)

`remove_participant` with `revoke_token_ts` set to the current time makes tokens issued before that instant unusable for rejoining for the documented window (RESEARCH-native-reuse B-02; R2 item 14). Used:

| When | Who |
|---|---|
| AI recovery, Return to AI, staff hold hard limit, staff left after the grace | the staff participant (even if already disconnected) |
| Call end (any reason) | the staff participant, then `delete_room` |
| A second guest or staff identity appears | that participant |

`handoff.release` and recovery also revoke the Frappe grants (`revoke_for_session`, `handoff.py:296`), so a staff member who held a grant but never connected cannot be admitted later: the worker refuses at once (`worker.refuse_admissions`) and `handoff.validate` refuses with `grant_revoked`.

**UNVERIFIED** (owner of the proof: **S1-4**, then the first live staff-join call): the Cloud project honours `revoke_token_ts` on rejoin, and an old grant is denied after a reconnect (R2 item 14).

## 6. Not allowed

- A client-sent `room_config`, agent name, identity, room name, attributes or metadata in the token request (refused as `unknown_field`).
- `TokenSource.endpoint` in the browser: it caches valid tokens (`TokenSource.ts:35-47`); clients use a plain `fetch` ([call-token-api.md](call-token-api.md) §2).
- Token or room names in logs other than the call key; never a token value.

## 7. Proof obligations

| Item | Owner |
|---|---|
| Decoded guest and staff tokens equal §2 and §3 exactly, every grant explicit | S1-3 (guest), S1-4 (staff, rejoin) |
| `room_config` present only in the guest token; `JRP_NEVER` set | S1-3 |
| `max_participants`, `empty_timeout`, `departure_timeout` semantics on the Cloud project | UNVERIFIED, S1-3 documentation check plus the first live call |
| A token for an existing room does not re-dispatch | S1-3 race test (duplicate-dispatch vector V14 covers the supervisor side) |
