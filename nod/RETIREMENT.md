# Nod retirement record

**Status: retirement decided (owner, 2026-12-10); removal held.** Nod has been removed from Gate A acceptance. Nothing here is removed from the Hub yet, and no Nod code or test is deleted by this change.

## What this changes

Nothing at runtime. This file is the in-repo record of the decision, so a reader of `nod/` knows that `README.md` describes a retired procedure.

## What stays, and why

- **The native MCP gate** (`apps/ai_call_center/ai_call_center/nod_mcp.py`) stays. It is the control that closes Frappe's native MCP endpoint `/api/v2/mcp` to every caller without a Nod role. Removing it before the native MCP endpoint is closed would reopen it. Its retirement is a separate, later change.
- **Server-side policy** stays: `nod_access.py`, `nod_read_audit.py`, `api/management.py`, `api/management_read.py`, `management.py`, and the ACC trusted boundary (`boundary.py`, protected doctypes, approval workflow, audit log).
- **Roles** stay. `AI Team Supervisor` and `AI Operations Manager` are product roles used by the team queue, the MIS reports and the seed users, not only by Nod.
- **Tests and fixtures** stay until Gate A closes. They are the regression suite for the server gate, and the Gate A drivers and the Hub refresh still read the Nod test map.
- **Audit rows** (AI Action Log, `mcp_tool_refused`, the X-08 Nod read rows) are never deleted by any decommission step.

## Removal order

See the decommission plan kept with the acceptance evidence. The order, in outline:

1. Gate A GO/NO-GO recorded and the owner approves the decommission.
2. Revoke the Nod OAuth bearer tokens and clients (per-person, including the MIS token), and disable the Nod Connect MCP connections on the Hub.
3. Stop and remove the remote Nod server container on the Hub. Owner or runbook step only.
4. Only after native MCP is closed for every caller (`enable_mcp=0`, or the default-deny gate confirmed in production): remove the Nod gate, its tests and fixtures, and the Nod test map, in a follow-up PR.
5. Archive `nod/README.md` and `docs/research/nod-n8n.md` links only after the docs that cite them are updated.

Each step has a rollback in the decommission plan.
