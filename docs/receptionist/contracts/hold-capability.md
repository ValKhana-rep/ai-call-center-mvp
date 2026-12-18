# Staff call-action capability (contract `acc-receptionist/1`)

Claims schema: [hold-capability.claims.schema.json](hold-capability.claims.schema.json). Sources: SYNTHESIS §3 "Hold binding: Sol option (b)", R2-SYNTHESIS §1 item 6, RESEARCH-native-reuse S1-6.

Staff tokens keep `can_publish_data=False`, and the worker cannot see a Frappe session, so staff actions on a live call travel as a short-lived, one-use capability that Frappe signs and the worker verifies offline. Frappe still never talks to LiveKit.

## 1. Actions

| Action | Allowed in | Table row |
|---|---|---|
| `hold` | `transferred` | T50 (T51 when the hold window is used up) |
| `resume` | `staff_hold` | T70 |
| `return_to_ai` | `transferred`, `staff_hold` | T52, T71 |
| `hang_up` | `transferred`, `staff_hold` | T53, T72 |

`hang_up` is added to the three actions named by the Council because Hang up must be a separate, server-checked control (SYNTHESIS §3: "Hang up (with confirmation) is separate from Return to AI"); a staff page that just disconnects is a "staff left" event (T54), which returns the guest to the AI rather than ending the call. The Desk panel asks for confirmation before requesting a `hang_up` capability ([dom-contract.md](dom-contract.md)).

## 2. Issuance (Frappe)

Method `call_panel.issue_capability(ticket_id, action, epoch)` ([desk-methods.md](desk-methods.md) §2). All of these hold, checked in this order, each refusal one audited boundary error:

1. POST, through `@ai_method`, roles `Agent` / `Agent Manager`; a login session must pass Frappe's CSRF check; `@rate_limit(user_based=True, limit=30, seconds=60)`.
2. `handoff.staff_refusal(user, fresh=True)` is `None` (enabled, staff role, active HD Agent, no AI role, not `Administrator`).
3. `handoff.ticket_permitted(user, ticket_id)` (native write on the ticket).
4. The ticket's `ai_handoff_status` is `transferred` and the latest committed `handoff.complete` for it belongs to an `AI Session` that is still active.
5. That completion consumed a grant whose `staff_user` is the calling user: this grant's name is `claim_gen`, and the calling user is `identity`. Only the admitted staff member may act.
6. `action` is one of §1; `epoch` is an integer ≥ 1 (the epoch the panel last read).

Then it returns `{capability, expires_at, action}` and writes one `AI Action Log` row (`action` = the method, `reason` = `capability_issued:<action>`, names only: never the token).

## 3. Token format

- JWT signed with **HS256 only** (PyJWT, already a dependency of Frappe and livekit-api). Header `{"alg":"HS256","typ":"JWT","kid":"<key id>"}`; no other algorithm is ever accepted.
- Claims (all required): `iss="acc-frappe"`, `aud="acc-receptionist-call-action"`, `iat`, `nbf=iat`, `exp=iat+60`, `jti` (128 random bits, base64url), `kid`, `sub` (staff user), `ticket`, `session` (AI Session name), `call_key` and `room` (both the AI Session's `external_session_ref`), `identity` (= `sub`), `claim_gen` (consumed grant name), `action`, `epoch`.
- **Key:** 32 random bytes generated on the Hub (not an owner credential), stored in a file of mode 600 and mounted read-only into the worker and the Frappe containers only. Frappe reads the path from site config key `ai_call_center_call_action_key_file`; the worker from env `ACC_CALL_ACTION_KEY_FILE`. The key never enters the repo, logs, error snapshots or responses. Rotation: a new file with a new `kid`; the worker accepts the previous `kid` for at most 120 s after the switch.

## 4. Verification (worker)

Endpoint `POST /handoff/call-action` on the worker (same-origin path through the HTTPS front; origin allow-list = the Desk origin only; body `{"capability": "<jwt>"}`, at most 4096 bytes; no query string; `credentials` same-origin). Checks in order, first failure wins:

| # | Check | Refusal |
|---|---|---|
| 1 | `jwt.decode(token, key[kid], algorithms=["HS256"], audience="acc-receptionist-call-action", issuer="acc-frappe", options={"require": [all claims of §3]}, leeway=5)` | `401 invalid_capability` |
| 2 | `room` and `call_key` are this call's room; `session` is this call's AI Session | `403 capability_mismatch` |
| 3 | `identity == sub`; `identity` is the identity of the **current** admission and `claim_gen` is that admission's grant; the staff participant is connected | `403 capability_mismatch` |
| 4 | `iat` is not earlier than the call's capability revocation instant (§5) | `403 capability_mismatch` |
| 5 | `jti` not seen before for this call (stored until `exp` + 10 s) | `409 capability_replayed` |
| 6 | enqueue `cap.<action>` with `epoch` into the supervisor's serial queue | the table decides: `409 stale_epoch` (G01), `409 action_not_allowed` (C01), `409 hold_window_exhausted` (T51), `409 call_ended` (E02), else `200` |

The `jti` is recorded at step 5 **before** the action runs, so a capability is used at most once even when the action is refused. The response body is `{}` on success and `{"error": "<code>"}` otherwise ([call-token.error.schema.json](call-token.error.schema.json)).

**Epoch serialisation.** The supervisor processes one input at a time. A capability carries the epoch the staff member saw; if room metadata changed since (for example the hold limit fired), the action is refused as stale and the panel re-renders from the new metadata. Two clicks in a row cannot both apply.

## 5. Revocation

Every capability of a call is revoked, by recording the call's revocation instant (the worker's wall clock, compared with `iat` in check 4), when:

- the admission changes or ends: recovery, Return to AI, staff left, hold hard limit, `handoff.release` of the admitted grant;
- the call ends (any reason);
- a new admission starts (another staff member, or the same one after a fresh grant): the previous `claim_gen` no longer matches;
- the key is rotated past its overlap window.

Capabilities are also bounded by their own 60 s `exp` and are independent of the 5-minute join grant (SYNTHESIS §3).

## 6. Verification cases (S1-6 tests)

| # | Case | Expected |
|---|---|---|
| H1 | valid `hold` in `transferred` | 200; state `staff_hold` |
| H2 | same capability again | 409 `capability_replayed` |
| H3 | `alg: none`, `alg: HS512`, RS256 with the key as public key | 401 |
| H4 | expired by 6 s; `nbf` in the future by 6 s | 401 |
| H5 | wrong `aud` or `iss`; a missing claim | 401 |
| H6 | another call's room, session or call key | 403 |
| H7 | a different staff user's capability for the same call; a grant that is not the current admission's | 403 |
| H8 | issued before the last revocation instant | 403 |
| H9 | stale epoch | 409 `stale_epoch` |
| H10 | `resume` in `transferred` | 409 `action_not_allowed` |
| H11 | `hold` with no window left | 409 `hold_window_exhausted` |
| H12 | any action after the call ended | 409 `call_ended` |
| H13 | issuance: non-agent, AI role, Administrator, no ticket write, ticket not `transferred`, caller not the admitted staff member, missing CSRF token on a login session, rate limit | refused by Frappe (403 / 404 / 429), one audit row each |
| H14 | capability key unreadable at worker start | the worker refuses every call action (503) and logs the key **name** only |
