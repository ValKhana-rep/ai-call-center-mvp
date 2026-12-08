# n8n workflows (AUTO-02 chunk e)

Exported workflow JSON for the self-hosted n8n in [`../deploy/compose/compose.n8n.yaml`](../deploy/compose/compose.n8n.yaml). Contract: [document 12 §4.1](../docs/12_IMPLEMENTATION_CONTRACT_DETAILS.md). product host activation steps: [deploy/README.md §7](../deploy/README.md#7-n8n-activation-on-the-hub-auto-02-chunk-e).

The files contain **no secrets and no credential values**: nodes reference two credentials by name only, created on the host. Both are exported with `"active": false`.

| File | Purpose |
|---|---|
| [`workflows/ai-call-center-event-router.json`](workflows/ai-call-center-event-router.json) | `POST /webhook/ai-call-center/events`: header and ±300 s timestamp gate → raw body text → HMAC-SHA256 (Crypto node, `crypto` credential) → one Code node comparing with `crypto.timingSafeEqual` → **401** on any failure, before any side effect → **400** unless the body has an `event_type`, `schema_version` 1, no `outcome` key, and an `event_id` equal to `X-AI-Event-ID` → **202** `{"accepted": true, "execution_id": …}` → execution record → dedupe by `event_id` → Switch over the 12 `AI Event Delivery` event types (fallback → `permanent_failure` / `unknown_event_type`) → escalation, follow-up, callback and appointment events write one row to a *simulated notification* Data Table (`followup.requested` only with `metadata.consent === true`, else `permanent_failure` / `consent_missing`); other types are acknowledged only → signed callback to `automation.delivery_callback`. |
| [`workflows/ai-call-center-error-callback.json`](workflows/ai-call-center-error-callback.json) | Error Trigger → look up the failed execution in `ai_call_center_executions` → signed `retryable_failure` callback (`error_code` `n8n.execution_error`). Nothing is sent when the execution was never recorded (it failed before the 202; Frappe then sees a non-2xx answer or a lost response and handles it per §4.1). |

Nothing in these workflows sends e-mail, SMS, WhatsApp, chat or any other message, and nothing writes to Frappe except the callback. The callback body is built once as a string, signed over exactly that string (`"v1.callback." + timestamp + "." + body`; inbound events are verified over `"v1.event." + timestamp + "." + body`, so a captured callback cannot be replayed into the webhook) and sent as the raw request body, with redirects disabled, a 10 s timeout and at most 3 tries.

## Host objects referenced by name

| Kind | Name | Holds |
|---|---|---|
| Credential (`crypto`, field `hmacSecret`) | `AI Call Center signing secret` | the same value as Frappe's `AI Automation Settings.signing_secret` |
| Credential (`Header Auth` / `httpHeaderAuth`) | `AI Call Center ai-automation API key` | header `Authorization`, value `token <api_key>:<api_secret>` of `ai-automation@example.test` |
| Data Table | `ai_call_center_executions` | columns `execution_id`, `event_id`, `attempt_id` |
| Data Table | `ai_call_center_processed_events` | columns `event_id`, `event_type`, `outcome`, `error_code`, `execution_id` |
| Data Table | `ai_call_center_simulated_notifications` | columns `event_id`, `event_type`, `entity_type`, `entity_id`, `execution_id`, `channel` |

## What is proven offline, and what is not

`tests/test_n8n_contract.py` (run by `uv run pytest`) checks the exported JSON and the Compose file statically: no secrets or inline credentials, webhook options, gate order before the 202, the Switch against the DocType, allowed node types, the consent branch, the callback request shape, compose pins, loopback port, external network, required encryption key, plus mutated copies that must be rejected. **These tests do not import or run the workflows in n8n.** Whether n8n 2.48.4 accepts every node and parameter below, and the end-to-end behaviour (E2E-13, E2E-23, E2E-36), is proven only on the product host.

## To verify on the product host

Written from n8n documentation and node source knowledge, not from a running 2.48.4 instance:

1. Import of both files succeeds with these `typeVersion`s: Webhook 2, If 2.2, Extract from File 1, Crypto 2, Code 2, Set 3.4, Respond to Webhook 1.1, Data Table 1, Switch 3.2, HTTP Request 4.2, Error Trigger 1.
2. The Crypto node (typeVersion 2) takes its HMAC key from a credential of type `crypto`, field `hmacSecret`. n8n-nodes-base 2.48.4 declares this in `dist/nodes/Crypto/v2/CryptoV2.node.js` (`credentials: [{ name: 'crypto' }]`) and `dist/credentials/Crypto.credentials.js` (`name = 'crypto'`, property `hmacSecret`); v1 declares no credential. Still to confirm on the host import.
3. Webhook `options.rawBody: true` on an `application/json` request yields binary property `data`, and Extract from File `operation: text` returns the exact UTF-8 body in `rawBody` (byte-for-byte equal to what Frappe signed, including non-ASCII payloads).
4. The Code node may `require('crypto')` with `NODE_FUNCTION_ALLOW_BUILTIN=crypto` under 2.48.4's task runner.
5. Data Table node parameter names: `resource: row`, `operation: insert|get`, `dataTableId` by name (`mode: name`), `columns.mappingMode: defineBelow`, `filters.conditions[].keyName/condition/keyValue`; `alwaysOutputData` makes a miss produce one empty item.
6. Switch v3.2 `options.fallbackOutput: extra` places the fallback at output index 12 (after the 12 rules).
7. HTTP Request `contentType: raw` sends `body` unchanged, and `options.redirect.redirect.followRedirects: false` disables redirects.
8. Respond to Webhook `options.responseCode` gives 202/401, and its output continues the workflow after the 202.
9. Importing preserves the workflow ids `aiccEventRouter1` / `aiccErrorCallbk1`, so the router's `settings.errorWorkflow` resolves; otherwise set it in the UI.
10. `GET /healthz` answers 200 (Compose healthcheck), and `http://frontend:8080` (frappe_docker v4.2.0 `frontend`) serves the site named by `FRAPPE_SITE_NAME_HEADER`.

## Residual (documented, not fixed here)

- `X-AI-Attempt-ID` and `X-AI-Event-ID` are not covered by the signature (Frappe's §4.1 scheme signs the body only). The router refuses (400) a body whose `event_id` differs from `X-AI-Event-ID` and uses `event_id` from the signed body; a replay with a changed attempt header can only produce a callback that Frappe refuses (`attempt_not_active`), and dedupe by `event_id` prevents a second simulated notification.
- A byte-identical replay within ±300 s is accepted again by the webhook (no nonce store, as in chunk d); dedupe by `event_id` prevents a second simulated notification, and the replay's callback names a new execution, which Frappe refuses once the attempt already has one (`execution_mismatch`, or `stale_transition` after a terminal state).
