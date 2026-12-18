# Room metadata (contract `acc-receptionist/1`)

Schema: [room-metadata.schema.json](room-metadata.schema.json). Written by the supervisor ([call-state.md](call-state.md)); read by the Wren call panel, the Desk call panel and the harness.

## 1. Who writes, who reads

- **Writer:** the worker's supervisor only, through `RoomService.update_room_metadata` (livekit-api `room_service.py:123`). Frappe never writes it (it holds no LiveKit credential, docs/12 §1.10). No participant can: guest and staff tokens carry no `room_admin` grant and `can_update_own_metadata=False` ([tokens.md](tokens.md)).
- **Readers:** every client reads call state, floor, hold, notices and timers from this document only (`RoomEvent.RoomMetadataChanged` and `room.metadata` at connect).
- **Never read for decisions:** participant attributes and participant metadata. The guest holds `can_publish_data` (for the D-03 RPCs) and participant fields are not an authority. `lk.agent.state` (a participant attribute) may drive only the speaking animation, and only while `agent_phase` is `live`, because it keeps its last value after the session closes (W0 §1.b, §1.e).
- No ordering is assumed between `RoomMetadataChanged` and `ParticipantAttributesChanged` events (RESEARCH-native-reuse B-04).

## 2. Document

Compact JSON (no insignificant whitespace), UTF-8, **at most 1024 bytes**, always the **full** document (never a patch). Fields:

| Field | Type | Meaning |
|---|---|---|
| `v` | `1` | document version |
| `epoch` | integer ≥ 1 | monotonic counter (§3) |
| `call_key` | `acc-call-<ulid>` | logical call key; equal to the room name ([call-logs.md](call-logs.md) §2) |
| `state` | enum | [call-state.md](call-state.md) §1 |
| `floor` | `ai` \| `staff` \| `none` | who may speak besides the guest ([floor-control.md](floor-control.md)) |
| `agent_phase` | `starting` \| `live` \| `held` \| `off` | the model-session phase, owned by the supervisor; independent of `lk.agent.state` |
| `hold` | `null` \| `initial` \| `staff` | drives the hold banner, client hold music and the 30 s reassurance (`initial` and `staff`) |
| `notice` | enum or `null` | fixed copy key for both panels ([dom-contract.md](dom-contract.md) §4) |
| `escalations` | `{count, max}` | live escalations so far and the per-call cap |
| `invite_attempt` | `null` \| 1 \| 2 | while waiting for staff: first notification or the one re-notify |
| `recovery_reason` | enum or `null` | in `ai_recovery` / `returned_to_ai` only |
| `grace` | array of `guest`, `staff` | which party's reconnection grace is running |
| `staff_present` | boolean | a staff participant is connected (no name, no identity) |
| `end` | `null` or `{reason, by}` | set only in `ended` |
| `clock` | object | `call_elapsed_ms`, `hold_elapsed_ms`, `hold_warn_in_ms`, `hold_limit_in_ms`, `max_call_in_ms` at the moment of the write, from the worker's monotonic clock |

**No personal data.** No names, identities, ticket names, phone numbers, e-mail addresses, chat text, codes or tokens. The guest can read everything here. `staff_present` is a boolean; the staff display name reaches the guest only as fixed copy ("A team member has joined").

**Timers in the UI.** Clients never compare wall clocks. On receipt they record `performance.now()` and display `clock.call_elapsed_ms + (performance.now() - received_at)`, which is drift-free and skew-free. Countdowns use the `*_in_ms` fields the same way.

Example (`staff_hold`, 402 bytes):

```json
{"v":1,"epoch":8,"call_key":"acc-call-01jf3x8q2v7m4k9n6p5r3t2w1y","state":"staff_hold","floor":"none","agent_phase":"off","hold":"staff","notice":null,"escalations":{"count":1,"max":2},"invite_attempt":null,"recovery_reason":null,"grace":[],"staff_present":true,"end":null,"clock":{"call_elapsed_ms":29000,"hold_elapsed_ms":0,"hold_warn_in_ms":180000,"hold_limit_in_ms":300000,"max_call_in_ms":872000}}
```

## 3. Epoch

- `epoch` starts at 1 with the first write (state `connecting`) and increases by exactly 1 whenever any field other than `clock` changes. A write that would change only `clock` is not made (the client timers run locally). Vector V19 in [call-state.vectors.json](call-state.vectors.json) pins the sequence.
- The supervisor writes under its serial input queue, so two writes never race; the epoch is held in memory and is never reused within a call.
- **Clients** apply a document only if its `epoch` is greater than the last applied one and discard others (late or duplicated events after a reconnect). After a reconnect they read `room.metadata` and apply it by the same rule.
- **Capabilities** carry the epoch the staff panel acted on; the worker refuses a capability whose epoch is not the current one (`409 stale_epoch`, [hold-capability.md](hold-capability.md) §4).
- **Desk realtime** (`publish_to_doc` content-free pings, [notifications.md](notifications.md) §5) carries the same epoch so exact-duplicate payloads are not dropped by Frappe's after-commit de-duplication.

## 4. Size limit

Our cap is 1024 bytes; the largest possible document under the schema is about 520 bytes. LiveKit's own room-metadata limit is **UNVERIFIED** (the quotas page was not read; RESEARCH-native-reuse B-04): **S1-3** records the documented limit and adds a test that a maximal document serializes under 1024 bytes and under that limit.

## 5. Proof obligations

| Item | Owner |
|---|---|
| Writer test: every supervisor write validates against the schema, is ≤ 1024 bytes, and increments the epoch only on content change | S1-4 |
| Client test: stale and duplicate epochs ignored; state never read from participant attributes | S2-1 (fake Room) |
| Harness assertion: banner, timer and notices follow metadata only | S2-8 |
