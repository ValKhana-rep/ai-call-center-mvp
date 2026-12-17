# Nod retirement record

**Status: retirement executed (owner, 2026-12-10); code removal not decided.** On 2026-12-10 the Nod server stack was removed from the Hub and all four Nod Frappe credentials were revoked. The Flow management assistant replaces it. Nod code and tests remain in the repository; removing them is a separate owner decision. Which later steps are done is recorded in the decommission plan, not in this summary.

The governing procedure is the decommission plan `D-NOD-DECOMMISSION-PLAN.md`, kept with the Frappe-upgrade acceptance evidence (the `frappe-upgrade` evidence folder, outside the repo). This file is the in-repo summary. **Where the two differ, the plan governs**, and the step numbers below are the plan's. Each plan step carries its own rollback.

## Entry preconditions (owner decision 17, 2026-12-10)

The whole procedure below starts only when **all three** hold: (1) **Flow has passed replacement acceptance**; (2) **security verification** is complete; (3) the **owner has approved cutover**. A Gate A GO does not satisfy any of them. Until then nothing on the Hub changes, and this plan is not executed.

Merging this document had no runtime effect. These preconditions are kept as the historical cutover criteria: the owner retired Nod on 2026-12-10 (status above).

## Current posture (read this first)

Until PR #42 is **merged and deployed**, Frappe's native MCP endpoint `/api/v2/mcp` is **open to every Desk user who holds no Nod record role**. `nod_mcp.gate()` returns early for such callers (`nod_mcp.py`, the early return on `NOD_RECORD_ROLES`). That early return describes the deployed Hub until the #42 code is deployed. On `main` the default-deny gate is merged (#42, `5f5c5a3`), so authenticated MCP callers who hold no Nod record role are refused there, or get Frappe's 404 when `enable_mcp = 0`. Guest requests are left to Frappe's own handling. Even after #42, eligible role holders can still use MCP while `enable_mcp` is `1`.

So this file does **not** claim native MCP is closed. External MCP access is closed only by step 6 below, on a deployed revision that contains #42, and only after the Flow verification described there.

**Dependency on #42.** Step 6 requires PR #42 merged **and deployed**, including the fix that makes the gate defer to Frappe's own 404 when `enable_mcp = 0` (#42 fix round 1, `765a8a8`). Without it an authenticated Desk user gets a JSON-RPC 403 instead of the 404. Check this on the deployed revision, not on `main`.

## What this changes

Nothing at runtime. It records the decision so a reader of `nod/` knows that `README.md` describes a retired procedure. **A pointer from `nod/README.md` to this file is now due**, since #42 has merged (#42 edited `nod/README.md`). It is a follow-up docs change, not part of this PR, which leaves that file unchanged. Until it lands, this file is the only place the retirement is recorded.

## What stays, and why

- **The native MCP gate** (`apps/ai_call_center/ai_call_center/nod_mcp.py`) stays until native MCP is closed site-wide **and that closure is verified** (step 6). It is the control in place while MCP is enabled. Removing it earlier would reopen the endpoint. Its removal is a separate, later PR (step 7), after `enable_mcp = 0` is verified.
- **Server-side policy and shared role set** stay: `nod_access.py`, `nod_read_audit.py`, `api/management.py`, `api/management_read.py`, `management.py`, and the ACC trusted boundary (`boundary.py`, protected doctypes, approval workflow, audit log). `NOD_RECORD_ROLES` is shared policy: the AI Team Queue report, `api/management_read.py` and the record policy in `nod_access.py` depend on it. It is **not** removed. At step 7 it is kept, or renamed together with every caller and its tests.
- **Roles** stay. `AI Team Supervisor` and `AI Operations Manager` are product roles used by the team queue, the MIS reports and the seed users, not only by Nod.
- **Tests and fixtures** stay until the entry preconditions are met and step 7 is approved: they are the regression suite for the server gate. (The unused Nod test map, `NOD_TEST_MAP`, was removed from `deploy/refresh/fixtures.py` on 2026-12-17, manifest schema 5; no repo code read it.)
- **Audit rows** are never deleted (see Audit preservation).

## Other Nod dependencies (inventory)

- **Hub Nod server v0.9.8** (remote mode) and its **two instances**: the supervisor instance (SUP-A) and the MIS instance (`mis.mgr`). Runbook details live outside the repo.
- **NodAcc fallback** (local per-user v0.9.0 install, described at the end of `nod/README.md`). Its procedure is archived with `nod/README.md`; the owner decides whether to keep an archived note.
- **Refresh fixtures and postcheck:** `deploy/refresh/fixtures.py` (`SUP_A`, `ensure_sup_a`) and `deploy/refresh/postcheck.py` (`SUP_A` and its supervisor-role check, around `:310`). The postcheck and SUP-A fixture change ships at step 5 (identity transition), before the SUP-A role is removed, so the postcheck does not fail in between; the remaining Nod fixtures go at step 7.
- **Acceptance scripts:** `scripts/acceptance/acc_frappe_boundary.py` (native-MCP probe), `acc_collect.py`, `acc_voice_records.py`. The probe is **kept until closure is verified**, and after gate removal.
- **`boundary.py` call sites** of `nod_mcp` (the gate, `shape_tools_list` and the refusal framing). Gate removal changes these together.
- **Docs:** archiving `nod/README.md` belongs to step 8 of the execution order and stays under the execution hold until step 8 is reached. The #42 merge alone does not clear it, even though #42 edited that file. It is a later docs step, not part of this PR. `docs/research/nod-n8n.md` **stays as research**, pending a separate owner decision. Docs that cite Nod are reworded in one later docs PR.

## Hub actions: owner or runbook only

**Every Hub action below is "Owner or runbook step only; an agent must not run it".** This covers credential and OAuth-client changes, Connect MCP changes, the container, users and roles, site settings, verification probes and rollback. Each has an owner approval point in the plan (A–F). Credentials are owner-only; new ones go through the T3 `request_secret` popup. No token value, key or password goes into chat, notes, PRs or evidence.

## Removal order (plan numbering)

**Execution order is 0, 1, 2, 3, 4, 6, 5, 7, 8.** The numbers are the plan's, and step 6 (close MCP) runs before step 5 (identities).

0. Repo only: this PR, held. No Hub contact.
1. **Approval A.** The three entry preconditions are recorded; the owner approves the plan and the merge of this PR.
2. **Stop new Nod use.** Stop the supervisor and MIS Nod instances on the Hub. Start no new authorization for the affected clients; the server-side block is applied in step 3.
3. **Credential retirement** (approval B). Details below.
4. **Remove the Nod server** (approval C). Disconnect Connect MCP on the Hub, then stop and remove the v0.9.8 container. Keep the image and install record outside the repo.
5. **Deactivate identities** (approval D), **only after step 6 closure is verified for product-role holders**: SUP-A `enabled = 0` and its `AI Team Supervisor` assignment removed; `mis.mgr` stays active for Desk reports unless the owner decides otherwise. **Users are deactivated, never deleted.** The retirement-aware postcheck and fixture change ships and is deployed at this step (see "Step 5 coordination").
6. **Close external native MCP access** (approval E): `enable_mcp = 0`, set with the gate still in place, after the verification below. PR #42 merged and deployed, including the 404-deferral fix.
7. **Remove the Nod gate, code and tests** in a follow-up PR (approval F), only after step 6 is verified.
8. Docs and evidence PR.

### Step 6 prerequisite: the decision-10 verification (R8)

Frappe's native AI capabilities are **not** disabled automatically (owner decision 10). The verification is the read-only study `R8-ENABLE-MCP-IMPACT.md`, kept with the evidence folder. It found that `enable_mcp` gates only the `/api/v2/mcp` route handler (`frappe/mcp/__init__.py:10-12`), that **Flow, n8n and the voice worker do not use `/api/v2/mcp`**, and that **Nod is the only MCP client**. So the plan has **one end state: `enable_mcp = 0`**. Nothing in the plan keeps MCP enabled after Nod is retired.

Two limits. R8 left **Insights unverified** (its source was not in the local tree), so **Insights must be rechecked at execution time**, and the result recorded in the evidence before step 6. And R8 is a static study: if the execution-time recheck finds any other MCP consumer, step 6 stops and the owner decides. That would be a new decision, not a branch of this plan.

### Order that matters: close first, then change roles, then remove the gate

The safe order, which the execution order above implements:

1. Set `enable_mcp = 0` on the deployed revision, **gate still in place**. The gate cannot be the reason for removing itself.
2. Verify closure (probe matrix below) before any role change.
3. Only then: role changes and identity deactivation (step 5).
4. Only then: gate removal (step 7).
5. **Verify closure again after step 5 and after step 7.**

#### Probe matrix (OWNER/RUNBOOK; record responses and row counts only)

Run the four methods, `GET`, `initialize`, `tools/list` and `tools/call`, separately for each authentication path below. Read back the `enable_mcp` setting (it must read `0`) before and after each run.

**Before gate removal** (steps 6 and 5; #42 deployed). The gate defers to Frappe's 404 only for callers without a Nod record role (`nod_mcp.gate()` on #42, `nod_mcp.py:463-468`), so a product-role holder reaches the gate's own credential checks first. A bearer that Frappe itself rejects never reaches the gate (see the revoked-bearer row). Record the **observed** response for every path. The expectations below are what #42 on `main` (`5f5c5a3`) should produce, to be confirmed on the deployed revision:

| Path | Expected before gate removal |
|---|---|
| Anonymous (no credentials) | 404 from Frappe (it checks `enable_mcp` before authentication, `frappe/mcp/__init__.py:10-12`), nothing dispatched, no gate row. If a transport 401 is observed instead, record it; nothing is dispatched either way. |
| Ordinary Desk session (no product role) | 404, nothing dispatched, no `mcp_tool_refused` row. |
| Product-role Desk session (cookie; `AI Team Supervisor` or `AI Operations Manager`) | **Refused by the gate** as a non-OAuth credential (`credential_not_oauth`): a JSON-RPC 403, or the `isError` envelope for `tools/call`, with one `mcp_tool_refused` row. Nothing dispatched. This is **not** a 404, and it is not a failure. |
| Product-role OAuth bearer, **revoked**, presented alone (always available after step 3) | **Refused by Frappe before the MCP handler.** `validate_bearer_token` fails (`frappe/oauth.py:236-253`), the session stays Guest and `validate_auth` raises `AuthenticationError` (`frappe/auth.py:634-650`). The Nod gate returns for Guest (`nod_mcp.py:458-460`), so there is **no gate row and no `mcp_tool_refused` row**: the evidence is the response code, not an audit row. Nothing dispatched. This is **not** a 404, and it is the same before and after gate removal. |
| Product-role OAuth bearer, **live** (only if the owner supplies a live, owner-controlled test bearer for a product-role holder; a new test credential needs owner approval, goes through `request_secret`, and is revoked afterwards) | `GET`: refused by the gate with an **audited 405** (`method_not_allowed`, `nod_mcp.py:531`), one `mcp_tool_refused` row. `POST` `initialize` and `tools/list`, which the gate admits: Frappe's 404, nothing dispatched, no row. `POST` `tools/call`: the gate's own call checks (`_authorize_call`) run first, so record whether it is refused with a row or reaches the 404. |

The mixed expectation is deliberate. An operator who sees a gate refusal for a product-role holder must **not** "fix" it by removing or bypassing the gate early; that is the inversion this section forbids.

**After gate removal** (step 7, and the re-check): every request that **reaches the handler** returns Frappe's 404, nothing dispatched, no gate row. That covers an ordinary or product-role Desk session and a live bearer, including `GET`, which no longer gets the gate's 405. Requests that never reach the handler keep their own answers: a revoked bearer alone is still a framework authentication refusal (not a 404), and an anonymous request is the 404 or transport 401 recorded before. The 404 is a per-path expectation, not a universal one.

A code-level, all-caller disabled-mode short circuit in the gate would make the pre-removal answer uniform. It is an **optional follow-up**, not part of this PR, and nothing here requires it.

**Follow-up for the acceptance script (not written here).** The current probe in `acc_frappe_boundary.py` performs only a Desk `GET`. It needs separate `initialize`, `tools/list` and `tools/call` probes, a mode per authentication path above, and a post-removal run. Keep the existing probe through all of this.

### Step 3 detail: credentials

Name and retire, **per user across every OAuth client** (see "Why this is a per-user stop" below):

- the **MIS 60-day access token** (C3), whatever time it has left;
- its **refresh grants** (the active bearer rows that carry them) and any **outstanding OAuth Authorization Codes**;
- the SUP-A bearer tokens and codes;
- the **feasibility API key and secret** (C5), cleared through the SEC-02d path;
- the **local desktop token file** (C6), deleted, and the Connect MCP entries in Nod Desktop (C7).

Procedure:

1. **Inventory first, across every OAuth client, and record the client configuration.** For each affected Nod principal user (SUP-A and `mis.mgr`), list every OAuth client that holds an Active bearer or refresh token or a Valid authorization code for them (counts only, by client and by user). **Prerequisite: if any client other than the retiring Nod clients holds grants for these users, stop and get an owner decision before revoking anything.** **Also list every OAuth client that can authorize either affected user, whether or not it holds grants today:** any client whose `allowed_roles` includes a role the user holds (a role list saved empty becomes `Desk User`, `oauth_client.py:62-64`, so treat it as that role; the check is `oauth_client.py:66-69`, reached from `frappe/oauth.py:17-25`). **If any non-Nod client is on that list, stop and get an owner decision before step 3**, even if its grant count is 0. Flow runs in process and does not use OAuth, so none is expected. Record each retiring client's `allowed_roles`, `redirect_uris` and `default_redirect_uri` (the original value) before changing anything (see the rollback record below). The per-user helper `staff_sessions.revoke_user_sessions` (`staff_sessions.py:125`) also clears Desk sessions and the API key for that user. Do not use it for a user who stays active (`mis.mgr`) until the inventory shows that is acceptable; revoke the bearer rows and codes directly for that user instead.
2. **Block new authorizations, and verify.** On each retiring client, set `allowed_roles` to a role nobody holds. `default_redirect_uri` is mandatory on the pinned `OAuth Client` (`oauth_client.json:89-92`, `reqd: 1`), so it **cannot be cleared**: after recording the original, replace it with the non-resolving, unregistered placeholder `https://invalid.invalid/`. Clear `redirect_uris`, which is optional (see the OAuth client section). **The authorization block rests on `allowed_roles`; the redirect change is defence in depth only.** Verify that a new authorization request by **each affected user** is refused. Nothing is revoked yet, so the refusal cannot come from an already-revoked grant. This blocks the authorization endpoint only; the token endpoint is stopped by steps 3 to 5.
3. **First sweep (per user, all clients).** Set every Active bearer token (access and refresh) of the affected users, **under any OAuth client**, to `Revoked`, and every Valid authorization code of those users to `Invalid`. New codes can no longer be created on the retiring clients, so after this sweep nothing new can pass validation at the token endpoint for these users.
4. **Drain in-flight work.** An exchange or refresh that passed validation before step 3 can still save and commit a bearer row (known race, `docs/12_IMPLEMENTATION_CONTRACT_DETAILS.md`, S1, around `:446`; Frappe persists the row in `save_bearer_token`, `frappe/oauth.py:196`). Wait for in-flight requests to finish (the longest request timeout, plus the web workers' queue). The Nod instances are already stopped (step 2 of the removal order).
5. **Second sweep, repeated until a re-inventory shows zero.** Revoke and invalidate again, then re-inventory, until the count of Active bearer tokens and Valid codes **for each affected user, across all OAuth clients,** is 0. This catches any row committed by a request that was already past validation. A zero count taken before the drain does not count, and a zero count for the retiring clients alone does not count.
6. **Refusal checks.** Verify that each of these is refused, using requests that would have succeeded before the sweep (before step 2 for the new authorization): a **revoked bearer** presented alone (a Frappe authentication refusal; **no Nod gate row is expected**, see the probe matrix), a **refresh with a revoked refresh token**, an **exchange of an invalidated code**, and a **new authorization** by an affected user. If step 1 found a refresh token held by an affected user under **any other client** (possible only after an owner decision to include it), also present that refresh token after the sweep and confirm it is refused. Record response codes and the per-user zero counts from step 5, never token values.

### OAuth client: restrict, do not delete

Bearer tokens and authorization codes link to their OAuth client, and revocation keeps those links, so a normal client delete can fail and would destroy referenced records. The pinned Frappe `OAuth Client` has **no enabled/disabled field**, and `scopes` is required, so "disable" and "clear scopes" are not available. The control is an OWNER/RUNBOOK change: block the authorization endpoint with the client settings (`allowed_roles` is the control; the `default_redirect_uri` placeholder and cleared `redirect_uris` are defence in depth), then empty the token endpoint **per user** with revocation, a drain and a second sweep across all clients. It is marked **confirm on the Hub revision at execution time**.

**What the pinned Frappe does** (source read at `49789a1`):

- `allowed_roles` gates **only the authorization endpoint**. `validate_client_id` (`frappe/oauth.py:17-25`) calls `user_has_allowed_role()` (`frappe/integrations/doctype/oauth_client/oauth_client.py:66-69`), which tests the roles of the **session user**. oauthlib reaches it through `validate_authorization_request` (`frappe/integrations/oauth2.py:74`, `:118`), where the session user is the resource owner. The token endpoint (`get_token`, `oauth2.py:168-173`) runs as Guest, and its code and refresh grants use `authenticate_client`, `validate_code` and `validate_refresh_token`, none of which calls `validate_client_id`.
- `authenticate_client` (`frappe/oauth.py:93-118`) loads the client and returns `True` **without comparing the client secret**. Rotating the secret blocks nothing.
- `confirm_redirect_uri` (`frappe/oauth.py:170-179`) **falls back to `default_redirect_uri`** when `redirect_uris` is empty, and the authorization endpoint uses `get_default_redirect_uri` (`:42-46`) when the request carries no `redirect_uri`. `default_redirect_uri` is **mandatory** (`oauth_client.json:89-92`, `reqd: 1`), so it is replaced with the unregistered placeholder `https://invalid.invalid/` (original recorded), not cleared, and `redirect_uris` is cleared. This is **defence in depth only**: `validate_client_id` (`:17-25`) fails on `allowed_roles` before any redirect check.
- The token endpoint decides from row status alone: `validate_code` (`:129-167`) needs a `Valid` authorization code **for the requesting client**, and `validate_refresh_token` (`:281-308`) needs an `Active` bearer row with that refresh token and **never compares the row's client with the requesting client**. `authenticate_client` takes the client from the request's `client_id`, or from the token row when none is sent, and `save_bearer_token` (`:196-225`) saves the new bearer row under that resolved client.

**Why this is a per-user stop, and a reversible deny on authorization and token issuance.** Because refresh validation is not bound to a client, a refresh token held under any client can mint a new bearer row under whichever client the request resolves to. A per-client zero count therefore does not prove that issuance stopped. The stop is established **per user**: with authorization blocked on the retiring clients and no Valid code or Active bearer/refresh row left for the affected Nod principal users under **any** OAuth client, the token endpoint has nothing to issue from for them. The guarantee is exactly this: the procedure revokes **all existing grants** of the affected users and blocks authorization on the **Nod clients**. A later, deliberate authorization through an owner-approved non-Nod client is outside this retirement. The block is reversible: restoring the recorded client settings reopens authorization, and nothing else is lost. The revoked rows are not restored, and fresh credentials need owner approval.

**Secret rotation is tidying only, not a control.** Rotate the client secret after the checks pass if the owner wants it, but nothing in this procedure depends on it. **Administrator** holds every role, so an Administrator session passes the `allowed_roles` check. That is owner-only access and non-blocking; the authorization-refusal check in step 2 is for the affected users.

**Record the prior configuration first** (`allowed_roles`, `redirect_uris`, the original `default_redirect_uri`, and a note that a secret existed; no secret values), together with the export of the affected client rows (token values excluded). **Rollback:** a revoked token cannot be restored. Restore `allowed_roles`, `redirect_uris` and `default_redirect_uri` from the record (the recorded `default_redirect_uri` replaces the placeholder) **before** issuing anything fresh, then set a new client secret (the old one is not restored), then issue fresh credentials through `request_secret`, then reconnect the container. A fresh credential needs owner approval, and `enable_mcp = 1` may be re-enabled **only with owner approval, with the gate restored and verified first**. A step 7 revert does not reopen anything: `enable_mcp` stays `0`, and the client restriction stays until the owner restores it.

### Step 5 coordination

The refresh postcheck currently asserts that SUP-A holds `AI Team Supervisor` whenever the user exists, even if it is disabled (`deploy/refresh/postcheck.py`, around `:310`), and `ensure_sup_a` in `deploy/refresh/fixtures.py` provisions that role. Removing SUP-A's role at step 5 would otherwise fail the next refresh. So the **retirement-aware postcheck and fixture change ship, and are deployed to the Hub, at step 5, before the role is removed**, in a reviewed follow-up PR with the matching test updates (`tests/test_deploy_postcheck_supervisors.py`, `tests/test_deploy_fixtures_manifest.py`, not weakened). The shared policy and its tests stay; only the SUP-A Nod-identity assertions become retirement-aware. This is not part of the gate-removal PR.

### Step 7 coordination

Gate removal changes together: the `boundary.py` call sites of `nod_mcp`, the remaining Nod fixtures and the Nod tests. The postcheck and SUP-A fixture change is **already done at step 5**. `NOD_RECORD_ROLES` and the tests for the team queue, management reads and record policy are kept (or renamed with their callers).

## Audit preservation

- `AI Action Log` rows of every type, `mcp_tool_refused` rows and the X-08 Nod read rows are **never deleted**, at any step or during rollback.
- Before each step, affected rows are **exported** (read-only) to the evidence folder, with no token or key values.
- OAuth Bearer Token, **OAuth Authorization Code** and OAuth Client rows are **revoked, invalidated or restricted, not deleted**, while any audit row or record refers to them.
- Users are **deactivated, never deleted**. Role definitions and existing records are kept. What step 5 removes is the approved user's role assignment (SUP-A's `AI Team Supervisor`), after the record is exported. SUP-A is preserved as an existing user: **no `HD Agent` is created or deleted for it**.
