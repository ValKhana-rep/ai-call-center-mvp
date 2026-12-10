# Nod retirement record

**Status: retirement decided (owner, 2026-12-10); removal held.** Nod has been removed from Gate A acceptance, but **Gate A GO alone does not retire it**. Nothing here is removed from the Hub yet, and no Nod code or test is deleted by this change.

The governing procedure is the decommission plan `D-NOD-DECOMMISSION-PLAN.md`, kept with the Frappe-upgrade acceptance evidence (the `frappe-upgrade` evidence folder, outside the repo). This file is the in-repo summary. **Where the two differ, the plan governs**, and the step numbers below are the plan's. Each plan step carries its own rollback.

## Entry preconditions (owner decision 17, 2026-12-10)

The whole procedure below starts only when **all three** hold: (1) **Flow has passed replacement acceptance**; (2) **security verification** is complete; (3) the **owner has approved cutover**. A Gate A GO does not satisfy any of them. Until then nothing on the Hub changes, and this PR is not merged.

## Current posture (read this first)

Until PR #42 is **merged and deployed**, Frappe's native MCP endpoint `/api/v2/mcp` is **open to every Desk user who holds no Nod record role**. `nod_mcp.gate()` returns early for such callers (`nod_mcp.py`, the early return on `NOD_RECORD_ROLES`); today the gate only restricts holders of a Nod record role. Default-deny for every non-Nod caller arrives with #42. Even after #42, eligible role holders can still use MCP while `enable_mcp` is `1`.

So this file does **not** claim native MCP is closed. External MCP access is closed only by step 6 below, on a deployed revision that contains #42, and only after the Flow verification described there.

**Dependency on #42.** Step 6 requires PR #42 merged **and deployed**, including the fix that makes the gate defer to Frappe's own 404 when `enable_mcp = 0` (#42 fix round 1, `765a8a8`). Without it an authenticated Desk user gets a JSON-RPC 403 instead of the 404. Check this on the deployed revision, not on `main`.

## What this changes

Nothing at runtime. It records the decision so a reader of `nod/` knows that `README.md` describes a retired procedure.

## What stays, and why

- **The native MCP gate** (`apps/ai_call_center/ai_call_center/nod_mcp.py`) stays until native MCP is closed site-wide **and that closure is verified** (step 6). It is the control in place while MCP is enabled. Removing it earlier would reopen the endpoint. Its removal is a separate, later PR (step 7).
- **Server-side policy and shared role set** stay: `nod_access.py`, `nod_read_audit.py`, `api/management.py`, `api/management_read.py`, `management.py`, and the ACC trusted boundary (`boundary.py`, protected doctypes, approval workflow, audit log). `NOD_RECORD_ROLES` is shared policy: the AI Team Queue report, `api/management_read.py` and the record policy in `nod_access.py` depend on it. It is **not** removed. At step 7 it is kept, or renamed together with every caller and its tests.
- **Roles** stay. `AI Team Supervisor` and `AI Operations Manager` are product roles used by the team queue, the MIS reports and the seed users, not only by Nod.
- **Tests and fixtures** stay until the entry preconditions are met and step 7 is approved: they are the regression suite for the server gate, and the Hub refresh reads the Nod test map (`NOD_TEST_MAP`, `deploy/refresh/fixtures.py`).
- **Audit rows** are never deleted (see Audit preservation).

## Other Nod dependencies (inventory)

- **Hub Nod server v0.9.8** (remote mode) and its **two instances**: the supervisor instance (SUP-A) and the MIS instance (`mis.mgr`). Runbook details live outside the repo.
- **NodAcc fallback** (local per-user v0.9.0 install, described at the end of `nod/README.md`). Its procedure is archived with `nod/README.md`; the owner decides whether to keep an archived note.
- **Refresh fixtures and postcheck:** `deploy/refresh/fixtures.py` (`SUP_A`, `NOD_TEST_MAP`, `ensure_sup_a`) and `deploy/refresh/postcheck.py` (`SUP_A` and its supervisor-role check, around `:310`). Their retirement must be coordinated with the SUP-A role change and gate removal so the postcheck does not fail in between.
- **Acceptance scripts:** `scripts/acceptance/acc_frappe_boundary.py` (native-MCP probe), `acc_collect.py`, `acc_voice_records.py`. The probe is **kept until closure is verified**, and after gate removal.
- **`boundary.py` call sites** of `nod_mcp` (the gate, `shape_tools_list` and the refusal framing). Gate removal changes these together.
- **Docs:** `nod/README.md` is archived after #42 merges (#42 edits it). `docs/research/nod-n8n.md` **stays as research**, pending a separate owner decision. Docs that cite Nod are reworded in one later docs PR.

## Hub actions: owner or runbook only

**Every Hub action below is "Owner or runbook step only; an agent must not run it".** This covers credential and OAuth-client changes, Connect MCP changes, the container, users and roles, site settings, verification probes and rollback. Each has an owner approval point in the plan (A–F). Credentials are owner-only; new ones go through the T3 `request_secret` popup. No token value, key or password goes into chat, notes, PRs or evidence.

## Removal order (plan numbering)

0. Repo only: this PR, held. No Hub contact.
1. **Approval A.** The three entry preconditions are recorded; the owner approves the plan and the merge of this PR.
2. **Stop new Nod use.** Stop the supervisor and MIS Nod instances. Issue no new tokens and allow no new code exchanges for the affected clients.
3. **Credential retirement** (approval B). Details below.
4. **Remove the Nod server** (approval C). Disconnect Connect MCP on the Hub, then stop and remove the v0.9.8 container. Keep the image and install record outside the repo.
5. **Deactivate identities** (approval D), **only after step 6 closure is verified for product-role holders** (see below): SUP-A `enabled = 0`; `mis.mgr` stays active for Desk reports unless the owner decides otherwise. **Users are deactivated, never deleted.**
6. **Close unnecessary external MCP access** (approval E), after the Flow verification below. PR #42 merged and deployed, including the 404-deferral fix.
7. **Remove the Nod code** in a follow-up PR (approval F), only after step 6 is verified. Whether the gate itself goes depends on the step 6 end state.
8. Docs and evidence PR.

### Step 6 prerequisite: verify Flow and integrations (owner decision 10)

Frappe's native AI capabilities are **not** disabled automatically. Before `enable_mcp = 0` is a step, verify whether it affects **Flow** or any required integration (n8n, Flow's own tools). Record the result in the evidence. Only unnecessary *external* MCP access is then disabled. Two end states:

- **End state 1:** nothing needs MCP. `enable_mcp = 0`, set with the gate still in place; the gate is removed in step 7.
- **End state 2:** Flow or an integration needs MCP. `enable_mcp` stays `1`, the **PR #42 default-deny gate is kept permanently**, and the Nod role holders are removed. Step 7 then removes only Nod-specific allowlist code, not the gate. The probes below apply to this end state (callers without an allowed role are refused by the gate, not answered 404).

### Order that matters: close first, then change roles, then remove the gate

The plan lists identity changes as step 5 and closure as step 6. The safe order is:

1. Choose the end state after the Flow verification. End state 1: set `enable_mcp = 0` on the deployed revision, **gate still in place**; the gate cannot be the reason for removing itself. End state 2: keep `enable_mcp = 1` and the gate permanently.
2. Verify closure with **separate probes** for `GET`, `initialize`, `tools/list` and `tools/call`, each expecting, in end state 1, 404 with no `mcp_tool_refused` row (in end state 2, a gate refusal for callers without an allowed role), and each run as a Desk user **and as a product-role holder** (`AI Team Supervisor` or `AI Operations Manager`).
3. Only then: role changes and identity deactivation.
4. Only then (end state 1): gate removal (step 7).
5. **Verify closure again after step 7**, with the same four probes.

**Follow-up for the acceptance script (not written here).** The current probe in `acc_frappe_boundary.py` performs only a Desk `GET`. It needs separate `initialize`, `tools/list` and `tools/call` probes, a mode that runs them as a product-role holder, and a post-removal run. Keep the existing probe through all of this.

### Step 3 detail: credentials

Name and retire, per user and client:

- the **MIS 60-day access token** (C3), whatever time it has left;
- its **refresh grants** (the active bearer rows that carry them) and any **outstanding OAuth Authorization Codes**;
- the SUP-A bearer tokens and codes;
- the **feasibility API key and secret** (C5), cleared through the SEC-02d path;
- the **local OMEN token file** (C6), deleted, and the Connect MCP entries in Nod Desktop (C7).

Procedure:

1. **Inventory first.** List grants by OAuth client and by user (counts only). The per-user helper `staff_sessions.revoke_user_sessions` (`staff_sessions.py:125`) also clears Desk sessions and the API key for that user. Do not use it for a user who stays active (`mis.mgr`) until the inventory shows that is acceptable; revoke the bearer rows and codes directly for that user instead.
2. **Stop new issuance and code exchanges** for the affected clients before revoking.
3. **Account for an exchange already in flight.** A refresh or code exchange that passed validation before the revocation committed can still mint a row (known race, `docs/12_IMPLEMENTATION_CONTRACT_DETAILS.md`, S1, around `:446`). Re-run the inventory after the revocation and revoke anything new.
4. **Revoke before removing anything:** every Active bearer token to `Revoked`, every Valid authorization code to `Invalid`.
5. **Verify:** a refresh with a revoked grant fails; the count of Active bearer tokens and Valid codes for these users and clients is 0. Record response codes and counts only, never token values.

### OAuth client: disable, do not delete

Bearer tokens and authorization codes link to their OAuth client, and revocation keeps those links, so a normal client delete can fail and would destroy referenced records. The supported path:

1. Leave the bearer-token and code rows as `Revoked` / `Invalid`.
2. **Disable the client, or set its scopes empty**, so it cannot issue grants. Do not delete it while any record references it.
3. **Verify** that the client can no longer issue a grant (an authorization or token request is refused).
4. Export affected client rows first (secrets and token values excluded).

**Rollback:** a revoked token cannot be restored. Re-enable or **recreate the client registration first**, then issue fresh credentials through `request_secret`, then reconnect the container. MCP may be re-enabled (`enable_mcp = 1`) **only with owner approval, with the gate restored and verified first**.

### Step 7 coordination

Gate removal changes together: the `boundary.py` call sites of `nod_mcp`; the refresh postcheck's SUP-A supervisor-role check (`postcheck.py`, around `:310`) and the SUP-A fixtures, so the postcheck never fails in the interim; and the Nod tests. `NOD_RECORD_ROLES` and the tests for the team queue, management reads and record policy are kept (or renamed with their callers).

## Audit preservation

- `AI Action Log` rows of every type, `mcp_tool_refused` rows and the X-08 Nod read rows are **never deleted**, at any step or during rollback.
- Before each step, affected rows are **exported** (read-only) to the evidence folder, with no token or key values.
- OAuth Bearer Token and OAuth Client rows are **revoked or disabled, not deleted**, while any audit row or record refers to them.
- Users are **deactivated, never deleted**; so are their roles and `HD Agent` rows.
