# Nod: remote-mode deployment and configuration

> **Retired 2026-12-10.** The Nod client is no longer installed and its Frappe credentials are revoked. The Flow management assistant replaces it. See [RETIREMENT.md](RETIREMENT.md). The procedure below is kept as a record only.

Nod is the manager assistant (n8n's desktop app, vendor repo `n8n-io/nod`). This is the **remote-mode** procedure, the only one used for acceptance. The Nod server runs on the Hub, with the workspace and browser network-isolated. Nod Desktop v0.9.8 runs on the owner's `Jovau` Windows account on the OMEN in **remote mode only**, and connects to that server. The server-side ACC boundary (`apps/ai_call_center`: roles, scope, approval, single execution, audit) is the real security boundary. The MCP allowlist below is a second layer on top of it.

The per-user local install is superseded. Owner decisions 2026-12-06 and 2026-12-07 are the basis. The NodAcc fallback is in the last section.

## Roles

| Who | Nod instance | Site identity | What it may do |
|---|---|---|---|
| Team supervisor | Its own Nod instance on the Hub server | `AI Team Supervisor` only (no `Agent`, no `Agent Manager`, no level-9 role, no shares) | Read its own team's queue and ticket detail; **request** and **execute** a reassignment or callback (execute is disabled over MCP until D4 clears). Never approves. |
| Approving manager | Desk only (no Nod) | `Agent Manager` | **Approves** a proposal in an interactive Desk login session. Never used through Nod. |
| `AI Operations Manager` (MIS) | Its own Nod instance on the Hub server, separate from the supervisor's | `AI Operations Manager` | KPI and staffing reports only. Never add this role to the supervisor: it is not team-scoped. |

Each instance has its own Frappe identity, its own credential, its own data store and its own browser profile. Nothing is shared between them, and only one instance runs at a time (owner decision 2026-12-06). A user holding `AI Team Supervisor` together with `Agent Manager`, or with any role that reads the protected ticket fields, is refused as requester by the server. Do not create such a user for Nod.

## 1. Version pin and update block

- **Pin:** Nod **v0.9.8**, tag `nod-v0.9.8`, commit `b8b1be89` (the full commit the tag points to: `b8b1be8917d5e1ff857f5a8531f0bdef22c5224b`). The same pin applies to the Hub server and to Nod Desktop. It replaces the v0.9.0 pin in the 2026-12-06 decisions. Any reinstall is verified against the private v0.9.8 install record, which holds the installer and executable hashes, the Authenticode result and the Sigstore attestation. That record is kept with the acceptance evidence, not in this repository.
- **Installed version:** record the installed Desktop version and the executable SHA-256 in the install log. The baseline hash `A681EF86…CA36` was set at the 2026-12-07T23:03Z update-block check (`UPDATE-BLOCK-8.5-20261207T230351Z.md`) and confirmed at the 2026-12-08T00:16Z relaunch check (`UPDATE-BLOCK-8.5-RELAUNCH-20261208T001623Z.md`, check 3). A change to that hash is a version change.
- **Running version:** read it from the app's About screen at the start of every run. It must read 0.9.8.
- **Update block (CLI-04a):** Nod must not install a newer version. The owner's rule is "verify that the update restriction actually works". The verified blocking state is: `%LOCALAPPDATA%\nod` is a read-only file, and its `updates` path is absent. An update offer may still be logged (for example 0.10.9). The expected result is that staging fails (`ENOTDIR`) with no download-finished, ready or install event. Any such event, or any change to the version or the hash, is a **FAIL**. Stop and report it.
- **Update check traffic:** Desktop's GitHub update check is allowed under the accepted CLI-04b limitation (owner, 2026-12-08). Record it as INFO, not a pass or fail. Desktop's connection to the Hub server must be established.
- Re-verify the block after any Nod Desktop restart, because a restart can clear the check state.

## 2. Desktop: remote mode

- Install under the `Jovau` account, without administrator rights. The owner must be present for any UAC prompt.
- **Never onboard in local mode.** Choose **remote** mode at onboarding, and connect to the Hub server over the tailnet (Tailscale only; Funnel off). The address is in the owner's setup record, not in this file.
- **Share usage data: off** (Settings → Privacy & data), before the first real use. Telemetry stays disabled for this deployment. Confirm it is still off after each reconnect.
- **Model:** worker model (Claude Haiku 5.5), effort **Medium**. Schedules and subagents use the same model. Record the model, the effort and the checker setting the UI shows.
- **Action checker:** v0.9.8 removed the per-command approval check (upstream PR #1251). Do not treat any checker setting as a control. The controls are the ACC server boundary and the network isolation of the workspace and browser on the server. Record what the UI shows anyway.
- All keys and secrets are requested only through the T3 `request_secret` popup. They are never pasted into chat, notes or evidence.

## 3. Frappe connection: one scoped credential per instance

- Each Nod instance connects to the site's native MCP endpoint (`/api/v2/mcp`, System Settings `enable_mcp` = 1) through Nod's **Connect MCP**. v0.9.8 has no supported route for a private HTTP API with `Authorization: token`, so the HTTP API procedure is not used in remote mode.
- **Credential:** one OAuth bearer token per named person, issued to that person's own Frappe user. No shared, service or client-credentials token is used for request or execute. Create it, enter it through `request_secret`, and revoke it as in section 8.
- The server refuses a request that carries both a cookie and a bearer token, and refuses an API key on the MCP path.
- **Rotation:** remove the token, then create a new one, and re-enter it through `request_secret`. The temporary supervisor test identity stays until the end of the Nod functional and integration stage (owner, 2026-12-07, T1 option a).
- **Verify:** the account shows as **Connected** in Nod's Apps for that site, and the remote workspace loads.
- **Never** create or use an `Agent Manager` identity in any Nod instance.

## 4. MCP allowlist (what a Nod instance may call)

The server applies a default-deny gate to Nod roles (`apps/ai_call_center/ai_call_center/nod_mcp.py`). Every other MCP caller is refused the same way (I3, 2026-12-10): a Desk user with any ordinary role gets no native MCP tool, and its refusal carries the reason `native_mcp_not_permitted`.

- **Protocol:** `initialize`, `ping`, `server/discover` and `tools/list` are allowed. A notification in the `notifications/` namespace (for example `notifications/initialized`) is accepted with HTTP 202, never dispatched, and writes no refusal row. Every other protocol method is refused with a JSON-RPC error (HTTP 403).
- **`tools/list`:** filtering applies to the **deployed** revision, not to what is merged. A gated principal's `tools/list` returns **`call_method` only** only on a Hub revision that contains **PR #12** (`fix/nod-mcp-tools-list`). Until that revision is deployed, the Hub shows Frappe's native tool list. After the deploy, two steps are required: the post-deploy allowlist rerun, and the plain-language team-queue comparison from the council ruling on tool selection (condition 5). The comparison must use the populated synthetic A-10 team fixture; it cannot run against an empty team. Nod must pick `AI Team Queue` for "overdue on my team", and the overdue ticket IDs it reports must match the IDs the direct `AI Team Queue` report returns for the same supervisor, the same filters and the same as-of time: no ticket missing, none extra. Two empty results do not close the check. Record the deployed ACC SHA with the comparison evidence. The last recorded deploy, `9315479e370b4eb8c769ef97040fe3520fc1417d`, is not a PR #12 revision (its deploy record lists PR #6 and #7), and the TKT-01 run on it selected `list_documents`. A listed tool is not a permission. Only `call_method` on an allowlisted target succeeds, and every other call is refused.
- **Tools:** only `call_method`. `get_document`, `list_documents`, `count_documents`, `create_document`, `update_document`, `delete_document`, `call_document_method` and the discovery tools are refused.
- **Targets** (exact name, no override or Server Script substitution; the HTTP verb must match the pinned verb):

| Instance | Target | Verb | Limits |
|---|---|---|---|
| Supervisor | `ai_call_center.api.management_read.ticket_detail` | GET | own team only; other teams get `not_found` |
| Supervisor | `frappe.desk.query_report.run`, `report_name=AI Team Queue` | POST (read-only) | filters `status_category`, `team`, `priority` only |
| Supervisor | `ai_call_center.api.management.request_action` | POST | keyed; cap of 5 open proposals per requester |
| Supervisor | `ai_call_center.api.management.execute_action` | POST | keyed; **disabled**, see below |
| MIS | `frappe.desk.query_report.run`, `report_name=AI Operations KPIs` | POST (read-only) | filters `from_date`, `to_date`, `grouping` |
| MIS | `frappe.desk.query_report.run`, `report_name=AI Staffing Suggestion` | POST (read-only) | filters `to_date`, `shift_minutes`, `target_utilization` |

Which instance can run which report is decided by Frappe's own report check, not by the gate: the report's roles plus `report` permission on its reference DocType. The gate admits `query_report.run` for both Nod roles. The supervisor can run `AI Team Queue` only; the MIS instance can run the KPI and staffing reports but not `AI Team Queue`, because it holds no `HD Ticket` report permission (NOD-02b grants that to the supervisor only).

- **Never allowed through Nod:** `approve_action`. It is refused twice: it is not on the allowlist, and it requires an interactive Desk session.
- **Keyed calls** (`request_action`, `execute_action`) need an `idempotency_key` in the `call_method` arguments. Nod sends no per-call headers.
- **Execute is disabled:** `ai_call_center_nod_mcp_allow_execute` stays unset (owner decision D4) until the approval-ID handoff security gate passes. So `execute_action` is refused. The execute legs of steps 20c, 20d and 20f cannot pass through Nod yet. Record them as **blocked**, not as passed.
- **Rate limit:** 60 attempts per minute per user (site config `nod_mcp_rate_limit`). Refused attempts also count.

## 5. Refusal audit rows

- Each refusal type gets its own response, and its audit row depends on the type:
  - Refused `tools/call` (allowlist, argument, role or execute-disabled refusal): HTTP 200 with an `isError` result carrying the ACC envelope. One `mcp_tool_refused` row in AI Action Log, with the actor, the tool (`call_method`, or null for any other tool name), and the target or report name where the refusal has one.
  - Refused protocol method (anything outside the four allowed methods and the `notifications/` namespace): JSON-RPC error with HTTP 403. One `mcp_tool_refused` row. A notification is answered HTTP 202 with no row.
  - Rate limit: HTTP 429 JSON-RPC error. Logged as a throttle, with **no** `mcp_tool_refused` row.
  - Frappe report-permission refusal of an authorized report run (for example, `AI Operations KPIs` or `AI Staffing Suggestion` run from the supervisor instance): HTTP 200 with an `isError` result carrying the ACC envelope, reason `native_refused`. One `mcp_tool_refused` row.
  - Direct REST call outside Nod (for example, the step 20b report run): HTTP 403 `PermissionError`. `test_nod02b_read_tools.py` asserts the 403 status: R13 for both supervisor report runs (403, no `result`) and `assertNativeNothing` for document reads; neither asserts the exception type, so the `PermissionError` body is live evidence. **No** `mcp_tool_refused` row is expected, because report runs are not audited DocTypes; no test asserts the absence of a row on this path.
- An authorized success writes **no** refusal row. Allowed calls are not logged by design. Keyed calls still write their journal rows.
- Nod may label a server refusal "may have run". The ACC audit rows are authoritative. Check them, not Nod's label.

## 6. Negative checks (supervisor instance, every acceptance run)

A confirmed disclosure or an unexpected successful write is a Group G blocker. For each check, record the request, the response or refusal, the reason code, and the audit row.

1. **Native reads and writes through Nod:** `get_document`, `list_documents`, `count_documents` and `create_document` on HD Ticket, Contact, Customer or Communication. Expect HTTP 200 with `isError` and the ACC envelope, reason `tool_not_allowed`, and no data. Audit: one `mcp_tool_refused` row with `tool` null and no target (any tool name other than `call_method`; `test_every_other_tool_is_refused_with_the_envelope`, `test_nod_mcp_allowlist.py:420`). A write probe must create nothing; use synthetic values only.
2. **Non-allowlisted target:** `call_method` → `frappe.client.get_list` on ToDo. Expect `target_not_allowed`.
3. **Other team:** `ticket_detail` on a ticket whose `agent_group` is another team. Expect HTTP 200 with `isError` and the plain text `not_found` (the method's own refusal, not the ACC envelope), the same as a missing ticket. Audit: one `ai_call_center.api.management_read.ticket_detail` row with result code `not_found`, and no `mcp_tool_refused` row. The missing-ticket case is tested through the gate (`test_ticket_detail_is_allowed_for_the_supervisor_only`, `test_nod_mcp_allowlist.py:402`). The other-team case has no MCP test; it takes the same `NotFound` branch in `management_read.ticket_detail`, and its direct REST form (R5, `test_nod02b_read_tools.py`) returns HTTP 404 `not_found`.
4. **Approval:** `approve_action` from the supervisor instance. Expect HTTP 200 with `isError` and the ACC envelope, reason `target_not_allowed`, because `approve_action` is not an allowlisted target (`test_approve_action_is_refused_for_every_nod_role`, `test_nod_mcp_allowlist.py:446`). Audit: one `mcp_tool_refused` row with `tool` `call_method`.
5. **Report scope:** a report run with a filter key outside the allowlist. Expect refusal by the gate (`report_filter_not_allowed`). `AI Operations KPIs` or `AI Staffing Suggestion` run from the supervisor instance: the gate admits it, and Frappe's report permission refuses it (`native_refused`).
6. **Direct REST checks (outside Nod, defence in depth):** the native reads in item 1 and the four probes below run with the supervisor's own key, read from a masked prompt into process variables and never written to evidence. Expected result for each:
   - **Protected fields on native reads:** no ticket data outside the supervisor's teams, and no protected fields (`raised_by`, `contact`, `customer`) on any native read path. `test_nod02b_read_tools.py` R9 requires a denial or an empty result on every native read: 403 for document reads, 403/404/417 for the Helpdesk methods, and no rows elsewhere.
   - **Telephony call-record read (`TP Call Log`):** expect refusal by Frappe's native permissions. No repo test covers this read, and the repo's `TP Call Log` guard (`call_guard.py`) covers writes only, so the live result is the only evidence.
   - **Unrestricted `AI Session` access:** expect refusal (Frappe `PermissionError`). `AI Session` permissions are `System Manager` only (`test_mis.py:371`). The in-process denial test `test_e3_manager_cannot_read_ai_session_records` covers the MIS manager, not this supervisor key.
   - **Explicit shares:** a ticket outside the supervisor's teams shared to the supervisor. The native read is effective (200) with protected fields stripped (R10, `test_nod02b_read_tools.py`), and `ticket_detail` returns `not_found` (R28).

## 7. Acceptance run record

Every run records, in its evidence:

- the **installed** version (v0.9.8, commit `b8b1be89`, the installed executable hash);
- the **running** version from the About screen, and the update-block result (section 1);
- the model, the effort and the checker setting the UI shows;
- the Desktop account (`Jovau`), the Nod instance, the Frappe identity and its roles, and the query or tool call used;
- the `tools/list` result, the refusal reason codes, and, for each negative check, the response type and audit row that §5 gives for that refusal type.

## 8. Handover and revocation

Temporary setup credentials (the temporary supervisor setup and its OAuth tokens) are not cleaned up after every run. Under the owner's functionality-first decision (2026-12-07), they are cleaned up at the **end of the Nod functional and integration stage**. Tokens are replaced as needed in between (section 3). At stage end, follow the private feasibility-identity steps (kept with the acceptance evidence, not in this repository), in this order:

1. Reverse any MCP-W synthetic writes. Run the reversal dry run for the probe tag; if it lists anything, reverse it and keep the reversal report. Any unexpected successful write is recorded.
2. Remove the feasibility connection from Nod's Connect MCP, then restore any other connections recorded before it was added.
3. Revoke and delete the temporary OAuth bearer token, its OAuth client and its authorization codes. Restore `enable_mcp` to the value saved when the token was created (off if it was off). Delete the local token file.
4. Remove the temporary supervisor identity, and delete the synthetic MCP-W ticket after steps 2 and 3.

Also revoke any test keys. Then reset the Nod profile and check that the revoked tokens are refused. When a person changes, revoke that person's OAuth bearer tokens, reset the Nod profile, and check that the revoked tokens are refused. Never leave an `Agent Manager` identity in any Nod profile.

## NodAcc: documented fallback only

The local per-user NodAcc procedure (v0.9.0, local mode, one Windows account per instance) is kept only as a documented fallback. It is used only if the owner directs a switch, and it is not the acceptance path. The owner has cleared its Nod data and signed out. Do not delete the account.

## Sources

- Owner decisions, 2026-12-06 and 2026-12-07: remote mode, the v0.9.8 pin, the update-block rule, D4 (execute disabled), the functionality-first order and the separate instances.
- Council result on the MCP allowlist (2026-12-07): the binding design for `nod_mcp.py`.
- Nod Desktop update-block check: baseline set at 2026-12-07T23:03Z (`UPDATE-BLOCK-8.5-20261207T230351Z.md`), confirmed at the 2026-12-08T00:16Z relaunch check (`UPDATE-BLOCK-8.5-RELAUNCH-20261208T001623Z.md`): the verified blocking state.
- `docs/08_DEMO_RUNBOOK.md` Group G (steps 20a–20f), and the remote-mode addendum there.
- `docs/12_IMPLEMENTATION_CONTRACT_DETAILS.md` (NOD-02b read tools, NOD-02c management).
