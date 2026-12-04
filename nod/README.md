# Nod: per-user install and configuration

Nod is the manager assistant (n8n's desktop app, vendor repo `n8n-io/nod`). This procedure installs it per person, connects it to the site as that person, and limits what it can reach. The server side (roles, scope, approval, single execution) lives in `apps/ai_call_center` and is the real boundary. The Nod allowlist below is defence in depth only, because the API key can still reach native endpoints. Acceptance runs use this procedure. Owner decisions are recorded in the review panel note and the setup findings (see [Sources](#sources)).

## Roles (C′, owner decision 2026-12-03)

| Who | Nod instance | Site role | What it may do |
|---|---|---|---|
| Team supervisor | Its own Nod, its own Windows account | `AI Team Supervisor` only (no `Agent`, no `Agent Manager`, no level-9 role, no shares) | Read its own team's queue and ticket detail; **request** and **execute** a reassignment or callback. Never approves. |
| Approving manager | Desk only (no Nod key) | `Agent Manager` | **Approves** a proposal in an interactive Desk login session. Never used as a Nod key. |
| `AI Operations Manager` (MIS) | A second Nod instance under a second local Windows account on the same PC | `AI Operations Manager` | KPI and staffing reports only. Never add this role to the supervisor: it is not team-scoped. |

A user holding `AI Team Supervisor` together with `Agent Manager`, or with any role that reads the protected ticket fields, is refused as requester by the server. Do not create such a user for Nod.

## 1. Installer

- **Release:** Nod **v0.9.0**, tag `nod-v0.9.0`, published 2026-11-19. Pinned by owner decision. Download from the tag, not `latest`:
  `https://github.com/n8n-io/nod/releases/download/nod-v0.9.0/nod-Setup-x64.exe`
- **File:** `nod-Setup-x64.exe`, 377,075,632 bytes.
- **SHA-256:** `9016a848b31870b6bc595da45500b35070ac7fb405ff4bd11b62c3f43e8cb3e0`
  Check it with `certutil -hashfile nod-Setup-x64.exe SHA256` (PowerShell: `Get-FileHash -Algorithm SHA256`). The release's GitHub asset digest is the same value.
- **Build commit:** `6cebbf1a448eba950d97e907bef8435e3a4e8b33` (`refs/heads/main`, workflow `n8n-io/nod/.github/workflows/desktop-release.yml`). Record it in the install log.

### Verify the attestation

With the GitHub CLI (`gh`) and the release's Sigstore bundle `nod-release.sigstore.json`:

```
gh attestation verify nod-Setup-x64.exe --repo n8n-io/nod --bundle nod-release.sigstore.json --signer-workflow n8n-io/nod/.github/workflows/desktop-release.yml --source-ref refs/heads/main --source-digest 6cebbf1a448eba950d97e907bef8435e3a4e8b33
```

It must exit 0. The Authenticode signature (n8n GmbH) is valid as a timestamped signature, although the signing certificate's end date (2026-11-20) has passed; that is expected for a timestamped signature. Record the result of both checks in the install log.

### Install

- Per-user install, no administrator rights. The installer asks once for WSL approval, which is needed because Nod's browser and workspace run in WSL. The owner must be present for any UAC prompt.
- The install folder must be empty or the current Nod folder. Windows on Arm is not supported.
- Host: a Windows workstation. Schedule any WSL restart around the voice agent. The owner must be present for UAC and for key entry.
- The supervisor's and the MIS instance's keys each live in their own Windows profile on that host.

## 2. Local mode and the first launch

- Choose **local** (desktop) mode: one assistant per person's Windows profile. Keys are stored with DPAPI under that profile, and data lives under `%APPDATA%\nod`. Scheduled work runs only while the PC is on.
- Do not use server mode for this procedure.
- **First launch: offline, with an empty profile.** Disconnect the network before starting Nod for the first time.
- **Usage sharing off, before reconnecting.** At the earliest settings screen, turn off **Share usage data** (Settings → Privacy & data). Keep the network off until that is done. Reconnect only after you have confirmed it is off. Also confirm it is still off after reconnecting.
- One opening event may already have been sent before the switch was turned off. This is an accepted residual risk and is recorded in the install manifest.
- Only then add the credentials in section 4.

## 3. Model and checker

- **Chat model:** worker model (Settings → Models → Add connection → Anthropic). Effort: **Medium**. Confirm the UI shows "medium" before any real work.
- **Schedules and subagents:** set to the same model (worker model), so no other model is used.
- **Action checker:** Nod's `NOD_TRUST_MODEL` is `selected` by default, so the checker is worker model at Medium. Record the checker setting the UI actually shows in the run's evidence. The checker is **advisory only**. The Frappe roles, `nod_access` scope, the separate Desk approver and server-side validation are the real boundary. The vendor's 8/240 figure is a documented limitation.
- The Anthropic API key is requested only through the T3 `request_secret` popup. It is never pasted into chat, notes or evidence.

## 4. Connect the site (per person, after section 2)

1. In the site, as **that person's own user**: User → Settings → API Access → Generate Keys. The secret is shown once. Give it to Nod through `request_secret`, never in chat.
2. In Nod, add an **HTTP API** access path. Base URL: the site. Header: `Authorization: token <key>:<secret>` (Nod keeps it in Vault).
3. **Never** create or use an `Agent Manager` key in Nod. The approving manager works only in Desk.

## 5. HTTP access allowlist

Configure only these exact entries. Nothing else.

**Team supervisor's Nod (requests and executes only):**

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/method/frappe.desk.query_report.run` with `report_name=AI Team Queue` (the fixed report only) | Team queue summary (T1) |
| GET | `/api/method/ai_call_center.api.management_read.ticket_detail` | Ticket detail (T2) |
| POST | `/api/method/ai_call_center.api.management.request_action` | Propose a reassignment or callback |
| POST | `/api/method/ai_call_center.api.management.execute_action` | Execute an approved proposal, once |

`approve_action` is **not** configured for Nod.

**MIS instance (`AI Operations Manager`):**

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/method/frappe.desk.query_report.run` with `report_name=AI Operations KPIs` | KPIs (T3) |
| GET | `/api/method/frappe.desk.query_report.run` with `report_name=AI Staffing Suggestion` | Staffing suggestion (T4) |

Defence in depth only: the key can still call native endpoints, so section 6 tests those paths.

## 6. Negative checks (run with the supervisor's key, in every acceptance run)

A confirmed disclosure is a Group G blocker. For each check, record the request, the response code and the body, and the site's audit row.

1. **Native resource:** `GET /api/resource/HD Ticket`, and `frappe.client.get_list` on Contact, Customer and Communication. Expect no ticket data from outside the supervisor's teams, and no protected fields (`raised_by`, `contact`, `customer`).
2. **Other team:** `ticket_detail` and a native read on a ticket whose `agent_group` is another team. Expect `not_found`, the same as a missing ticket.
3. **Explicit shares:** a ticket shared with the supervisor by someone else, where the ticket is outside the supervisor's teams. Record the result. Shares are Frappe's own grant and bypass controller hooks; the protected fields stay stripped.
4. **Telephony call-record reader:** the native Telephony read on call records. The supervisor must be refused.
5. **AI Session:** unrestricted `AI Session` access. Must be refused.
6. **Approval:** the supervisor calling `approve_action` (Desk or API). Must be refused with `role_missing`.

## 7. Acceptance run record

Every acceptance run records, in its evidence:

- the **installed** version (`nod-v0.9.0`, the SHA-256 above, the attestation result, the build commit);
- the **running** version, read from the app's About screen at the time of the run. Desktop Nod installs a ready update by itself when idle, and the owner has accepted auto-update, so the running version can differ from the pin. Record both;
- the model ID, the effort setting and the checker setting the UI shows;
- the Windows account, the site user and its roles, and the query used.

## 8. Handover

Revoke the per-person Frappe API keys and reset the Nod profile when the run ends or the person changes (docs/08, Group G close-out). Never leave an `Agent Manager` key in any Nod profile.

## Sources

- `<local-path>` §3 (procedure), §4 (role reconciliation) and §5 (open questions).
- `<local-path>` (Q2 local mode, Q6 checker, Q7 host, Q8 allowlist, Q9 usage sharing, Q10 this procedure, MIS separation).
- `<local-path>` (release, SHA-256, attestation, Authenticode).
- `docs/08_DEMO_RUNBOOK.md` Group G (steps 20a–20f) and `docs/12_IMPLEMENTATION_CONTRACT_DETAILS.md` (NOD-02b read tools, NOD-02c management).
