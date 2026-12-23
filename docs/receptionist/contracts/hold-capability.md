# Staff call-action capability (contract `acc-receptionist/1`)

Claims schema: [hold-capability.claims.schema.json](hold-capability.claims.schema.json). Sources: SYNTHESIS §3 "Hold binding: Sol option (b)", R2-SYNTHESIS §1 item 6, RESEARCH-native-reuse S1-6.

Staff tokens keep `can_publish_data=False`, and the worker cannot see a Frappe session, so staff actions on a live call travel as a short-lived, one-use capability that Frappe signs and the worker verifies offline. Frappe still never talks to LiveKit.

## 1. Actions

| Action | Allowed in | Table row |
|---|---|---|
| `hold` | `transferred` | T50 (T51 when the hold window is used up) |
| `resume` | `staff_hold` | T70 (also right after Hold or a rejoin, before the silence check finished: the pending check and its timer are cancelled, [floor-control.md](floor-control.md) §3) |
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
- **Key:** 32 random bytes generated on the Hub (not an owner credential), stored in a file of mode 600 and mounted read-only into the worker and the Frappe containers only.
The file is best written as base64url text (the 43 characters that `secrets.token_urlsafe(32)` writes for the 32 bytes): a raw 32-byte file is refused about 4.6 % of the time, because ASCII whitespace at either end of the key bytes is stripped (the issuer strips it too), and the stripped key is then too short. The worker needs mode 600 or 400 (no group or other access); when the worker and Frappe run as different users, each needs its own copy of the same bytes, readable by its own user. Frappe reads the path from site config key `ai_call_center_call_action_key_file`; the worker from env `ACC_CALL_ACTION_KEY_FILE`. The key never enters the repo, logs, error snapshots or responses. Rotation: a new file with a new `kid`; the worker accepts the previous `kid` for at most 120 s after the switch.

## 4. Verification (worker)

Endpoint `POST /handoff/call-action` on the worker (same-origin path through the HTTPS front; origin allow-list = the Desk origin only; body `{"capability": "<jwt>"}`, at most 4096 bytes; no query string; `credentials` same-origin). Checks in order, first failure wins:

| # | Check | Refusal |
|---|---|---|
| 1 | `jwt.decode(token, key[kid], algorithms=["HS256"], audience="acc-receptionist-call-action", issuer="acc-frappe", options={"require": [all claims of §3]}, leeway=5)` | `401 invalid_capability` |
| 2 | `room` and `call_key` are this call's room; `session` is this call's AI Session | `403 capability_mismatch` |
| 3 | `identity == sub`; `identity` is the identity of the **current** admission and `claim_gen` is that admission's grant; the staff participant is connected | `403 capability_mismatch` |
| 4 | `iat` is **later than** the call's capability revocation instant (§5); a capability issued at or before that instant is refused (fail-closed on a tie, as the built code does). A new admission in the same wall-clock second as a revocation is refused the same way, and a new press after that second works; if the clock steps back, the refusal can last longer (README limitation L-74) | `403 capability_mismatch` |
| 5 | `jti` not seen before for this call (stored until `exp` + 10 s) | `409 capability_replayed` |
| 6 | enqueue `cap.<action>` into the supervisor's serial queue **with the verified claims** (`sub`, `identity`, `claim_gen`, `iat`, `exp`, `jti`, `epoch`) | the consume-time recheck below, then the table decides: `401 invalid_capability` (G12), `403 capability_mismatch` (G09), `409 stale_epoch` (G01), `409 action_not_allowed` (C01), `409 hold_window_exhausted` (T51), `409 call_ended` (E02), else `200` |

The `jti` is recorded at step 5 **before** the action runs, so a capability is used at most once even when the action is refused. The response body is `{}` on success and `{"error": "<code>"}` otherwise ([call-token.error.schema.json](call-token.error.schema.json)).

**Consume-time recheck (Sol finding 6).** Checks 2-5 run when the request arrives; the action runs later, when the supervisor takes the input from its queue, and the admission may have changed in between (staff left, recovery, Return to AI, a new admission, a dropped connection). So the supervisor, in the same serial step that applies the action, checks again against its **current** state, in this order, and the first failure wins:

0. **Expiry:** the worker's clock is before the queued `exp` plus the same 5 s leeway as check 1. A capability that expired while queued is refused like an expired one at check 1: row G12, `401 invalid_capability` (Sol round 2, finding 5; vector V26).
1. **Admission:** the queued `identity` is the identity of the current admission and `claim_gen` is its grant.
2. **Connection:** a participant with that identity is connected now (not in the staff grace).
3. **Revocation:** `iat` is later than the call's current revocation instant (§5), which may have moved while the input was queued; `iat` at or before it is refused.
4. **Epoch:** the queued `epoch` equals the current epoch (row G01, `409 stale_epoch`).
5. **Replay:** the `jti` record of check 5 is still bound to this queued input and not yet consumed; consuming it marks it consumed in the same step. (Check 5 already records the `jti` before the input is queued, so this can only fail through a worker defect; the input is then dropped with `409 capability_replayed`.)

After the end, E02 (`409 call_ended`) answers every capability first: G12, G09 and G01 apply only before the end. Before the end, a failure of 0 is row G12, evaluated first; a failure of 1-3 is row G09 (`403 capability_mismatch`, audit `capability.refused`), evaluated before G01. Vector V23 (revoke while queued) covers a queued Hold consumed while the staff connection is lost and a queued Return to AI consumed after the staff member left.

**Epoch serialisation.** The supervisor processes one input at a time. A capability carries the epoch the staff member saw; if room metadata changed since (for example the hold limit fired), the action is refused as stale and the panel re-renders from the new metadata. Two clicks in a row cannot both apply.

## 5. Revocation

Every capability of a call is revoked, by recording the call's revocation instant (the worker's wall clock, compared with `iat` in check 4 and again at consume time, §4), when:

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
| H8 | issued at or before the last revocation instant | 403 |
| H9 | stale epoch | 409 `stale_epoch` |
| H10 | `resume` in `transferred` | 409 `action_not_allowed` |
| H11 | `hold` with no window left | 409 `hold_window_exhausted` |
| H12 | any action after the call ended | 409 `call_ended` |
| H13 | issuance: non-agent, AI role, Administrator, no ticket write, ticket not `transferred`, caller not the admitted staff member, missing CSRF token on a login session, rate limit | refused by Frappe (403 / 404 / 429), one audit row each |
| H14 | capability key unreadable at worker start | the worker refuses every call action (503) and logs the key **name** only |
| H15 | revoke while queued: a capability passes checks 1-5, then the admission is revoked (staff left, recovery, Return to AI) before the supervisor consumes it | 403 `capability_mismatch` (G09); the action does not run (V23) |
| H16 | a capability passes checks 1-5, then the staff connection drops (staff grace) before it is consumed | 403 `capability_mismatch` (G09), even though the epoch check would also refuse it (V23) |
| H17 | `resume` right after `hold`, before the hold silence check finished | 200; the pending check and its `floor_verify` timer are cancelled, a late result is ignored (T70, G10, V21, V22) |
| H18 | a capability that passes checks 1-5 but whose `exp` + 5 s passes before the supervisor consumes it | 401 `invalid_capability` (G12); the action does not run (V26) |
| H19 | `iat` equal to the revocation instant (same second) | 403 `capability_mismatch` at check 4 and at consume time |

## 7. Worker implementation (S1-4c PR D)

Amendments made when the worker route was built. They narrow the design above; they do not weaken a check.

- **Jti store.** Each call has its own in-memory store (`MemoryJtiStore`), recorded on arrival (check 5) and consumed in the queued step (step 5). It is not SQLite: no SQLite ledger is used for this store (the S1-3 guest ledger exists only with `GUEST_LEDGER_PATH`, and the Desk handoff can run without it). A process restart ends every call, so a token issued before a restart has no registered call to act on and is refused (`403 capability_mismatch`, or `401` when it is also expired). Section 4 names no store; this is the store.
- **One worker process.** The route serves only from the process that holds the handoff port (the port is bound exclusively, and the executor is the thread executor), so every call is in that process. A process that is not the one that built the route answers `503 unavailable`. A second worker cannot bind the port and does not start.
- **Origin.** `ACC_CALL_ACTION_ORIGIN` is one exact origin, the Desk's. It has no default. Missing or invalid, every POST gets `503 unavailable` (other methods get `405 method_not_allowed`), never "allow all". An origin that is only on `HANDOFF_STAFF_ORIGINS` (the website) is `403 origin_refused`. A malformed origin (for example an unclosed IPv6 bracket) is a configuration error: for `HANDOFF_STAFF_ORIGINS` it names the staff list's own message, and for `ACC_CALL_ACTION_ORIGIN` it means no origin (`503`). The route sends no CORS header.
- **Key.** `ACC_CALL_ACTION_KEY_FILE` is read once at worker start. Write it as base64url text, and give it mode 600 or 400 (a group or other bit refuses the key). The key is refused, and the route answers `503`, when the file is unreadable, shorter than 32 bytes after normalising, or equal (constant-time comparison) to the admission key (`ACC_CALL_ADMISSION_KEY`) or the LiveKit secret. The log names the variable and the reason only. A missing or unusable key never stops the worker or a call.
- **Revocation instant** (section 5, refined). The instant is a wall-clock second. It is recorded when the admission ends: a transition that leaves `transferred` or `staff_hold` for any other state, the end of the call, or a different staff member admitted. Hold and resume keep the same admission, so they record nothing. A grant change within the same staff member is refused by the claim binding (`claim_gen`), not by the instant.
- **Key rotation: the overlap is not built.** Section 3 asks the worker to accept the previous `kid` for 120 s after a rotation. The worker accepts only `kid` `hold-1` and reads one key at start, so a rotation needs a worker restart, which ends every call. This is a documented limitation (README, limitation xi), not a silent gap.
- **Replies.** The body is exactly `{}` or `{"error": "<code>"}`. Codes come from the enum of `call-token.error.schema.json`. An arrival refusal changes nothing in the call. A consume-time refusal changes state only through the state table (G12, G09, G01, E02).
- **Timeout.** The listener waits at most 5 s (`CALL_ACTION_TIMEOUT`) for the call's answer. The route and the call share one claim with an absolute deadline. A 503 from the wait limit means **not applied**: if the wait ends before the call's step has started, the route takes the claim, answers `503 unavailable`, and the step, when it runs, applies nothing and leaves the epoch unchanged. The token's `jti` is already used, so the same token then gets `409 capability_replayed`; a new press needs a new token. A `200` means the action was applied, whatever the timing: the answer is handed over at the commit (the state transition with its `worker.reply`), before the effects run. `200` does not mean everything is done. The effects follow under the call's lock, and the Desk follows the room metadata. An effect that fails or hangs after the commit does not change the answer. For Return to AI and Hang up, a staff leave that arrives during the effects queues behind the lock and changes nothing. There is no firm bound on the time a step takes before its commit: `unpublish_track` has no limit of its own, LiveKit API calls take up to 10 s per attempt, and `ledger.settle` waits up to 2 s and then SQLite. That is why the claim exists; the 5 s is not a bound. A 503 from another cause says nothing about the wait limit. A step cancelled or failed before its commit was not applied. A step that had started and then did not answer within `CLAIM_SETTLE_LIMIT` (2 s; the call's loop stopped after the claim) may or may not have applied: the route answers 503 and logs one error without details, and the Desk reads the room metadata before pressing again. A call whose loop had already closed before the claim is not applied. Shutdown (`aclose`) cancels the owned step: no step runs after `aclose` returns, and an answer already given stays `200`.
- **Body.** A declared body (`Content-Length`) above `CALL_ACTION_BODY_MAX` (4 KB) is refused with `413 body_too_large` before any read. A chunked body has no declared length: it stays bounded by the shared limit and `READ_TIMEOUT`.

