# Guest call-token endpoint (contract `acc-receptionist/1`)

Schemas: [call-token.request.schema.json](call-token.request.schema.json), [call-token.response.schema.json](call-token.response.schema.json), [call-token.error.schema.json](call-token.error.schema.json), [campaign-admission.claims.schema.json](campaign-admission.claims.schema.json), [chat-history.schema.json](chat-history.schema.json).

Sources: PACKET W3 and §2.2, SYNTHESIS §5 "Guest token", R2-SYNTHESIS §1 items 10, 14, 15 and §6 (O-B, O-C), RESEARCH-native-reuse S1-3.

## 1. Endpoint

`POST /azure-haven/api/call-token`, served by the **worker's long-lived HTTP process** (S1-2, S1-3), bound to loopback, reached same-origin through the owner-run HTTPS front (D-01). Tailnet-only and unauthenticated: it is never public. The legacy live mint paths are disabled (S2-10).

| Rule | Value |
|---|---|
| Method | `POST` only (`OPTIONS` for the CORS preflight); anything else `405 method_not_allowed` |
| Query string | refused: any `?` in the request target is `400 query_not_allowed`, before the body is read; the access log records the path only (`acc_noquery`) |
| Content type | `application/json` (charset optional, must be utf-8) or `415 unsupported_media_type` |
| Body cap | 65536 bytes, enforced while reading; over it `413 body_too_large` |
| Origin | `Origin` must equal one entry of the allow-list exactly (scheme, host, port), from worker env `ACC_CALL_ALLOWED_ORIGINS`: the connected Wren origin on the HTTPS port. A missing or other origin is `403 origin_refused`. The Desk origin is not on this list (staff use `/handoff/room-token`). |
| Credentials | the browser sends `credentials: 'omit'`; the worker ignores `Cookie` and `Authorization`, sends no `Access-Control-Allow-Credentials`, and sets `Access-Control-Allow-Origin` to the matched origin only |
| Caching | response `Cache-Control: no-store` |
| Identity headers | `Tailscale-User-*` headers are stripped and never logged or used (W0 §5) |

## 2. Request and response

**Request** (`call-token.request.schema.json`): `{"v": 1, "admission": "<jwt>", "chat": {...}, "page": "/stay"}`. `admission` is required while the admission mode is `required` (§5). `chat` is the website history snapshot ([chat-context.md](chat-context.md) §2). Any other field (for example `room_config`, `room_name`, `identity`, `agent_name`) is `400 unknown_field`; the server never takes room, identity, agent or dispatch settings from the client.

**Response** `201` (`call-token.response.schema.json`):

```json
{"server_url":"wss://<livekit-project-host>","participant_token":"<jwt>","room_name":"acc-call-<ulid>","participant_identity":"guest-<ulid>","call_key":"acc-call-<ulid>","expires_in_s":120,"max_call_s":900,"contract":"acc-receptionist/1"}
```

`server_url` and `participant_token` are the livekit-client `TokenSource` response field names, so a `TokenSourceResponse.fromJson` reader accepts the body (extra fields are ignored there). Clients still call the endpoint with a plain `fetch` (no `TokenSource.endpoint`, which caches tokens). Nothing in the request is echoed.

**Errors:** `{"error": "<code>"}` only (`call-token.error.schema.json`), never the input, a limit value, a key name or a host.

| HTTP | `error` | When |
|---|---|---|
| 400 | `invalid_request`, `unknown_field`, `query_not_allowed` | malformed JSON or schema failure (chat validation codes are logged, not returned) |
| 403 | `origin_refused` | origin not allowed |
| 403 | `admission_required`, `admission_invalid`, `admission_used` | admission missing, bad signature, expired, wrong audience or claims; its `jti` already consumed |
| 405 / 413 / 415 | `method_not_allowed`, `body_too_large`, `unsupported_media_type` | |
| 429 | `rate_limited` | with `Retry-After` (seconds) |
| 503 | `capacity` | the concurrency cap is reached |
| 503 | `budget_stop` | the stop-and-report line is reached (§6); the operator is told |
| 503 | `budget_exhausted` | the reservation cannot be covered by the remaining calls, minutes or dollars |
| 503 | `reconciliation_pending` | an ambiguous reservation exists (§6): fail closed until reconciled |
| 503 | `unavailable` | the worker cannot reach LiveKit, Frappe or its ledger |

## 3. Limits

- **Concurrency:** 1 active reservation on Preview (setting, default 1).
- **Rate:** a global limit of 6 mints per minute; a per-client limit of 3 per minute **only if** S1-11's header capture proves a trustworthy per-client address from the Serve hop. Until then all clients share the global bucket (D-01, R2 item 10). nginx overwrites `X-Forwarded-For`; the backend never trusts a client-supplied value.
- **Maximum call duration:** 900 s in production, or the scenario cap carried by the admission (`max_call_s`, 60-600) for a campaign call. Enforced by the supervisor (`timer.max_call`, [call-state.md](call-state.md)), never by the client.

## 4. Mint sequence (atomic)

1. Check method, query, content type, size, origin, JSON schema.
2. Verify the admission when required (§5).
3. In one ledger transaction (§6): refuse if an `ambiguous` reservation exists, if the stop line or a cap would be crossed, or if the concurrency cap is reached; otherwise insert a `reserved` reservation with the worst-case cost of this call and consume the admission `jti`. Commit durably (synced to disk) **before** any token exists.
4. Process the chat history into the context block ([chat-context.md](chat-context.md) §4) and store it under a new opaque `ctx` reference bound to the reservation and room. Failure here drops the context (the call still proceeds without it) and is audited.
5. Mint the guest token with the room configuration and dispatch metadata ([tokens.md](tokens.md)). Record `token_issued_at` in the reservation.
6. Return `201`.

A crash between step 3 and step 6 leaves a `reserved` reservation that is either expired (§6) or, after a restart, marked `ambiguous`.

## 5. Campaign admission (paid test path)

- A short-lived, single-use HS256 JWT ([campaign-admission.claims.schema.json](campaign-admission.claims.schema.json)) minted by the harness on the Hub for exactly one scenario run: `iss=acc-harness`, `aud=acc-call-admission`, `exp ≤ iat + 300`, `jti`, `run`, `round`, `scenario`, `kind` (`protocol`, `rerun`, `canary`), `max_call_s`.
- Verification: PyJWT with `algorithms=["HS256"]` only, `require=["iss","aud","iat","nbf","exp","jti"]`, 5 s leeway. The key is generated on the Hub (not an owner credential), mode 600, mounted only into the worker and the harness; distinct from the hold-capability key.
- **Mode:** `ACC_CALL_ADMISSION=required` is the default and the only mode during the campaign. `off` (no admission, ledger still enforced) is an owner-only setting for manual tries and is never used for counted calls.
- The reservation records `run`, `round`, `scenario`, `kind` so the harness ledger can mirror it. `kind=rerun` is accepted only while the re-run allowance (2, owner ruling O-C) is not used up.

## 6. Reservation ledger (worker authoritative)

The worker's ledger is the authority; the harness ledger mirrors it and never grants (RESEARCH-native-reuse F-14). Storage: a durable local store in the worker's state volume (SQLite in WAL mode with synchronous writes, or equivalent), one row per reservation plus campaign totals.

**Caps** (owner rulings 2026-12-18, O-B and O-C): 34 dispatches absolute (32 protocol calls plus at most 2 re-runs); 300 Gemini-active minutes; US$7.50 hard cap; stop-and-report at US$6.50. Every dispatch counts, including billed failures; recovery sessions belong to the same logical call but each provider start is counted in the measured usage.

**Reservation amount:** worst case for the call = `max_call_s / 60` Gemini-active minutes at **US$0.023 per minute** (W0 §7), plus a fixed text allowance (S1-3 sets it from the first measured canary; until then US$0.02 per call). A reservation that the remainder cannot cover is refused with `budget_exhausted`: stop and report, never skip a scenario.

| Reservation state | Entered when | Next |
|---|---|---|
| `reserved` | step 3 of the mint | `dispatched` (job accepted), `expired` |
| `dispatched` | `on_request` accepts the job: reservation exists, is `reserved`, its room equals the job's room; the job is claimed in the same transaction | `active`, `settled` |
| `active` | `call.connected` | `settled` |
| `settled` | `ledger.settle` at call end with measured Gemini-active minutes (summed `session.usage` across every model session of the call) and cost | terminal |
| `expired` | no job claimed the reservation within token TTL + 60 s (room never created or guest never joined); the amount is released, the dispatch counter is **not** incremented | terminal |
| `ambiguous` | on worker start, any reservation found in `reserved` (within its TTL window), `dispatched` or `active` without settlement | `settled` by reconciliation |

**Fail closed.** While any reservation is `ambiguous`, every mint is `503 reconciliation_pending`. Reconciliation (operator-run command, S1-3) lists the LiveKit rooms for the call keys, deletes any still-open room, reads the usage it can measure, and settles the reservation counting the **full reserved amount** when usage cannot be measured.

**`on_request` admission** (every paid entry path): parse the dispatch metadata strictly; reject with `terminate=True` when the reservation is unknown, not `reserved`, bound to another room, or already claimed. This is the duplicate-dispatch guard before a supervisor exists; once a supervisor runs, rows G05 and E04 of [call-state.md](call-state.md) reject further job requests.

| # | Admission case | Expected |
|---|---|---|
| R1 | mint, then one job request for that room | job accepted; reservation `dispatched`; dispatch count +1 |
| R2 | a second job request for the same room (LiveKit retry or duplicate) | rejected `terminate=True`; no count change |
| R3 | job request whose metadata names another room's reservation | rejected; audited `dispatch.binding_mismatch` |
| R4 | job request with malformed or oversize metadata | rejected; audited |
| R5 | guest never joins; token TTL + 60 s passes | reservation `expired`; amount released; dispatch count unchanged |
| R6 | worker restarts with a `dispatched` reservation | reservation `ambiguous`; mints refused until reconciled |
| R7 | admission replayed (same `jti`) | `403 admission_used`; no reservation |
| R8 | remaining dollars below the worst case of the next call | `503 budget_exhausted`; no reservation |
| R9 | stop line reached by settled spend | `503 budget_stop` |
| R10 | second mint while one reservation is `reserved` or later | `503 capacity` |

S1-3 implements R1-R10 as deterministic tests with a fake LiveKit job source.

## 7. Proof obligations

| Item | Owner |
|---|---|
| R1-R10 and every row of §1 and §2 as CI tests | S1-3 |
| Mint, reserve, dispatch claim and settle survive a crash at every step without double-spending (failure injection) | S1-3 |
| Harness ledger mirrors the worker ledger and refuses to start a call the worker would refuse | S2-7 |
| Trustworthy per-client address from Serve (else global-only limit) | S1-11 |
| Both secure origins (website connected copy and Desk) on the HTTPS port | S1-11, S2-11 |
