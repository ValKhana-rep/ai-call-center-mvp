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
- **Charged only when verified:** a request is charged against the global and per-client limits only after its admission verifies (§4, step 2). A malformed, unsigned or forged request is refused first (`400` or `403`) and never consumes a shared bucket, so a flood of invalid requests cannot starve a valid caller.
- **Maximum call duration:** 900 s in production, or the scenario cap carried by the admission (`max_call_s`, 60-600) for a campaign call. Enforced by the supervisor (`timer.max_call`, [call-state.md](call-state.md)), never by the client.

## 4. Mint sequence (atomic)

1. Check method, query, content type, size, origin, client address, JSON schema.
2. Verify the admission when required (§5): signature (constant-time comparison), claims and campaign, with no ledger access. A failure is `403 admission_invalid` and charges no rate limit. A verified request is then charged against the rate limits (§3), and refused with `429` when over them.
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

**Reservation amount (A-1): a conservative worst case, reserved before the first billable activity.** The amount is fixed at mint, in step 3, before any token exists, so nothing billable (Gemini audio or text, re-billed context, Wren chat for the run, any TTS) can start without it. Rates are the paid rates captured in W0 §7 (PRICING-2026-12-18) for `gemini-3.8-live`; with `m = max_call_s / 60` (the scenario cap, or 15 in production):

| Term | Formula | Covers |
|---|---|---|
| Audio | `m` × (US$0.005 in + US$0.018 out) = `m` × US$0.023 | caller audio in and model audio out for the whole cap, as if the model spoke the whole time |
| Re-billed context | `max_model_turns` × `context_trigger_tokens` × US$3.00 per 1M | prior context re-processed on every turn, all of it priced at the audio input rate (the highest input rate, also applied to text) |
| Text output | `max_model_turns` × 500 tokens × US$4.50 per 1M | tool calls and any text the model emits |
| Wren chat | `wren_reserve_per_run` (campaign admissions only) | the run's Wren chat before the call, from the sidecar's per-request token cap × the script's chat turns × the published rate (S2-7 sets it; default US$0.02) |
| Fallback TTS | 0 unless a separate TTS provider is configured, then lines × per-line cost | the fallback line path; the `generate_reply` fallback is Gemini audio, already in Audio |

| Setting (worker, bounds-checked) | Initial value | Rule |
|---|---|---|
| `max_model_turns` | `min(40, ceil(4 × m))` | model responses started across **all** model sessions of the call, interrupted ones included |
| `context_trigger_tokens` | 10000 | Gemini context-window compression **on** (sliding window) with this trigger, so retained context per turn stays at or below it |

For a 10-minute cap: 0.23 + 1.20 + 0.09 + 0.02 = **US$1.54**. The pre-rendered line assets (S1-5) are a separate one-time ledger line, reserved before they are generated and settled to the measured cost.

**Enforced at run time (S2-7 Sol r12).** The worker's `CallSpendGuard` (`agent/src/receptionist/spend.py`) meters every usage event, costs it at the conservative rates (input and unaccounted input at US$3.00 per 1M audio, text at US$0.75; output at US$12.00 audio, US$4.50 text; reasoning derived from the usage total at US$12.00) and sums it. It stops the call through the state machine's input `spend.stop` (S1-4c F1; `ctx.shutdown` is only the backstop) with the first of these stop reasons, checked in order: `context-breach` (a prompt above `CALL_CONTEXT_CAP_TOKENS`), `spend-ceiling` (summed cost plus two worst-case turns at the cap reaches `CALL_SPEND_CEILING_USD`), `max-turns` (generations reach `CALL_MAX_MODEL_TURNS`), `usage-missing` (a Gemini generation, tool-only included, with no matching realtime usage event within `CALL_USAGE_WATCHDOG_S`, or a third generation that starts while two are still unmetered; a generation is armed on the realtime model's `generation_created` event, never on a speech handle, so an interrupted `generate_reply` or a `say` arms nothing; a `speech_created` only binds a realtime session the guard missed and arms it solely when the speech is server-initiated (`user_initiated=False`), because a `generate_reply` speech is announced before the model is asked and its own `generation_created` arms it once; `stop()` and every timer are inert after `close()`; each outstanding generation has its own watchdog, and the cut reserves `max(2, outstanding + 1)` turns) and `max-duration` (`CALL_MAX_SECONDS`). Once attached, the guard logs one budget line per call: `call budget: room=<room> guard=on ceiling_usd=… reserve_usd=… context_trigger_tokens=… context_cap_tokens=… max_output_tokens=… model_context_tokens=… max_turns=… max_call_s=…`. The harness requires that line, with matching values, for the room within 20 s of the agent joining, and ends the call otherwise. **End of call.** The worker closes the AgentSession first (`await session.aclose()`, so no generation can start after the guard is closed), then calls `close()` before the final usage line: the timers are cancelled, no stop line can follow, and each generation still without usage is charged at the full-window worst case (`turn(CALL_MODEL_CONTEXT_TOKENS)`) into `guard_cum_usd`. The final `call usage:` line carries `unmetered_generations=<n>` (the count so charged) and `unarmed_usage=<n>` (usage events with no generation open). The ceiling is set in the worker environment, never by dispatch metadata, and is announced in that line. Provider side: the plugin is given the context-window compression (trigger `CALL_CONTEXT_TRIGGER_TOKENS`, sliding window at half of it) and `max_output_tokens`. Campaign side, the breach allowance `A` is two turns at the full model input window (`CALL_MODEL_CONTEXT_TOKENS`, 131,072 for gemini-3.8-live), and admission requires `est + R < 6.50` and `est + R + A <= 7.50`, where `R = C + shared`.

**Reconciled, not set, by round-1 AH-01.** The settings above are fixed before the first counted call. The campaign is gated by a canary: until round-1 AH-01 (or its authorized re-run) has recorded `canary.passed`, every other reservation is refused. It passes only when the call finished with no stop rule and no spend stop, its measured cost is recorded, its maximum prompt is at most `contextCapTokens`, and its generations are at most `maxModelTurns`. A failed canary halts the campaign (`canary-failed`) until the owner accepts it with `--accept-canary` after Council review. If any measured value exceeds its assumption, stop and report, and raise the setting through the Council before the next call. A lower measured value never lowers the reservation during the campaign.

A reservation that the remainder cannot cover is refused with `budget_exhausted`: stop and report, never skip a scenario.

| Reservation state | Entered when | Next |
|---|---|---|
| `reserved` | step 3 of the mint | `dispatched` (job accepted), `expired` |
| `dispatched` | `on_request` accepts the job: reservation exists, is `reserved`, its room equals the job's room; the job is claimed in the same transaction | `active`, `settled` |
| `active` | `call.connected` | `settled` |
| `settled` | `ledger.settle` at call end with the call's **one usage aggregate** (below) | terminal |
| `expired` | no job claimed the reservation within token TTL + 60 s (room never created or guest never joined); the amount is released, the dispatch counter is **not** incremented | terminal |
| `ambiguous` | on worker start, any reservation found in `reserved` (within its TTL window), `dispatched` or `active` without settlement | `settled` by reconciliation |

**Usage aggregation (A-2).** A logical call may run several model sessions (the first, and one per post-transfer recovery). When a session closes (`ai.session_close`), the worker reads its finalized usage (audio seconds in and out, text and cached tokens in and out, model) and appends it to the call's usage list; a later session never replaces an earlier entry. After the **last** session is closed, in the `ended` entry, the worker computes **one** aggregate (the sum over the list, plus `model_sessions` = the list length), writes it once to the worker log as `usage.aggregate` (counts and dollars only), and settles the reservation with it in one `ledger.settle`; the harness usage log mirrors the same aggregate. No per-session settle exists. Under the Option B fallback the long-lived process keeps the list. Test (W8a, S1-4): an initial session and a recovery session with fake usage produce one aggregate equal to their sum, both contribute, `model_sessions = 2`, one settle.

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
| R11 | campaign admission for a scenario whose conservative reservation (all five terms) exceeds the remainder, although its audio term alone fits | `503 budget_exhausted`; no reservation |
| R12 | fake usage reaches `max_model_turns`, or the reservation minus one worst-case turn | the guard's stop is the supervisor input `spend.stop` (row C16, or T06 while connecting); the call ends `max_duration` with no goodbye line; settled cost ≤ reserved |

S1-3 implements R1-R12 as deterministic tests with a fake LiveKit job source (R12 together with S1-4).

## 7. Proof obligations

| Item | Owner |
|---|---|
| R1-R12 and every row of §1 and §2 as CI tests | S1-3 (R12 with S1-4) |
| The reservation formula and settings of §6, compression on with the trigger in every model session config, the per-turn meter | S1-3, S1-5 |
| One usage aggregate across all model sessions, both sessions contributing (W8a) | S1-4, S1-5 |
| Compression keeps re-billed context at or below `context_trigger_tokens` on `gemini-3.8-live`; the per-turn re-billing assumption | UNVERIFIED: S1-5 (fake), reconciled on round-1 AH-01 |
| Mint, reserve, dispatch claim and settle survive a crash at every step without double-spending (failure injection) | S1-3 |
| Harness ledger mirrors the worker ledger and refuses to start a call the worker would refuse | S2-7 |
| Trustworthy per-client address from Serve (else global-only limit) | S1-11 |
| Both secure origins (website connected copy and Desk) on the HTTPS port | S1-11, S2-11 |
