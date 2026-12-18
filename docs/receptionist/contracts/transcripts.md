# Call transcripts: `AI Call Transcript` (T2) (contract `acc-receptionist/1`)

Owner ruling O-3 (2026-12-18): a protected `AI Call Transcript` DocType, content-free pointers on the TP Call Log, the CRM Call Log and the ticket timeline, nothing on the Contact, 30-day retention, staff speech marked "not transcribed" (no paid STT). This reverses CALL-01's "no transcript" rule for AI calls (docs/12 §2.3 note). Sources: PACKET W9 and §2.6, SYNTHESIS §5 "Transcript access", R2-SYNTHESIS §1 item 16 and §3 risk 3, RESEARCH-native-reuse S1-8.

## 1. DocType

Module `AI Call Center`, controller `ProtectedDocument` (written only by the app's runtime path), listed in `boundary.PROTECTED_DOCTYPES`. Name `AICT-<session_id>`.

| Field | Type | permlevel | Content |
|---|---|---|---|
| `call_key` | Data, unique | 0 | `acc-call-<ulid>` |
| `ai_session` | Data | 0 | AI Session name |
| `ticket` | Link `HD Ticket` | 0 | the escalated or created ticket of this session, if any (CALL-01 ticket scope) |
| `tp_call_log` | Data | 0 | `AI-CALL-<session_id>` |
| `crm_call_log` | Data | 0 | `AI-CRM-CALL-<session_id>` |
| `started_at`, `ended_at` | Datetime | 0 | call connect and end |
| `segment_count`, `staff_segments` | Int | 0 | counts |
| `size_bytes` | Int | 0 | stored body size |
| `truncated` | Check | 0 | oldest segments dropped to fit the cap |
| `redaction_counts` | JSON | 0 | counts per redaction kind, no values |
| `retention_until` | Datetime | 0 | creation + 30 days |
| `chat_context` | Long Text | **1** | the fenced Wren chat block ([chat-context.md](chat-context.md) §4) |
| `segments` | Long Text (JSON) | **1** | ordered segments (§3) |

DocType settings: `track_changes = 0` (no `Version` rows), `track_views = 0`, `allow_import = 0`, `allow_rename = 0`, `in_create = 1`, `read_only = 1`, `max_attachments = 0`, no web view, no portal, no global-search fields, no title field shown in links, `search_fields` empty.

**DocPerm** (permlevel 0 and 1): `Agent Manager` read; `Agent` read; `System Manager` read (owner ruling O7, 2026-12-18). Nothing else for any role: no create, write, delete, report, export, print, e-mail, share, import, submit. Body fields at permlevel 1 are dropped natively from list, report, filter, sort, group-by and print for anyone without level 1 (`database/query.py:1096-1122`).

## 2. Access: one deny-first predicate

`transcript_access(user, doc, ptype)` is used by the `has_permission` hook, and the matching `permission_query_conditions` (PQC) is used for every list, report, link search, autocomplete and count. **Deny rules run before any allow rule**, except rule 0:

0. User `Administrator` → allow `read` (owner ruling O7). Frappe returns `True` for `Administrator` before any permission hook runs, so this rule records the native outcome; rules 1-3 cannot narrow it (see the residual below).
1. `ptype` is not `read` → deny (blocks print, export, e-mail, share, report even where a DocPerm would pass: print passes on read alone, `printview.py:612-626`).
2. User is `Guest`, disabled, a Website User or holds an HD Customer portal identity → deny.
3. User holds **any** of `AI Receptionist`, `AI Automation`, `AI Trusted Runtime` (`boundary.AI_ROLES`), `Flow User`, or a management principal role used by Flow (`AI Team Supervisor`, `AI Operations Manager`; the former "Nod" roles) → deny, **even when the user also holds `Agent`, `Agent Manager` or `System Manager`** (mixed-role users). The retired `ACC Flow Pilot` string is not a role on any site (Council C3); S3-4 removes it from code after its check for callers and bindings, and this rule does not depend on it.
4. Allow `System Manager` (owner ruling O7).
5. Allow `Agent Manager` (active HD Agent).
6. Allow `Agent` only when `helpdesk.utils.is_agent(user)` and `frappe.has_permission("HD Ticket", "write", doc.ticket, user)`; a transcript with no ticket is never readable by an `Agent`.
7. Otherwise deny.

PQC: `1=0` for every user except `Administrator`, an allowed `System Manager` and an allowed `Agent Manager` (all rows). Agents never list transcripts; they open one from the pointer, where rule 6 applies.

**Explicit readers (owner ruling O7, 2026-12-18; the owner overrode the Council's unanimous recommendation).** `System Manager` and `Administrator` **may** read transcript content. Every other role stays deny-first. Readers: `Administrator`, `System Manager`, `Agent Manager` (active HD Agent), `Agent` with write on the transcript's ticket. A `System Manager` gets `read` only: print, export, e-mail and share stay denied by rule 1, and a `System Manager` who also holds an AI, Flow or management role is denied by rule 3. Preflight P-17 lists the `System Manager` holders, which must equal the owner's list.

**Known residual.** `Administrator` bypasses permission hooks in Frappe, so it can also print and export a transcript; it is not a staff or agent login and is excluded from every product path (docs/12 §1.10). Direct SQL, `frappe.get_all`, `frappe.db.get_value` and Insights raw SQL bypass hooks: no ACC code path reads this DocType except the retention job and the S1-8 tests.

**Sharing and assignment.** The controller's `validate_share` throws for every share (DocShare calls it, `docshare.py:39`, and `permissions.py:179-211` would otherwise re-grant access after a hook denial). No Share DocPerm. `assign_to` is never used on transcripts. Before reads are enabled, S1-8 audits and deletes any existing `DocShare` rows for the DocType.

**Every entry point** (tested on the pinned versions through the real routes, SYNTHESIS §5): form load, `frappe.client.get`, `get_list`/`get_value`/`get_count`, report view, query report, export, print, `search_link`/autocomplete, global search, DocShare, `assign_to`, portal, Insights (DocType added to the blocked tables; data source listing purged as for `AI Action Log`), Flow tools and reports (not on any allowlist; Flow principals denied by rule 3), the management-role MCP gate (`nod_mcp`), n8n (no `Webhook` may be created with `webhook_doctype = "AI Call Transcript"`: a `Webhook` `validate` guard refuses it; existing dead letters checked), the REST v1 and v2 resource routes.

**Access Log.** Every allowed form read writes a Frappe `Access Log` entry (`make_access_log`; advisory only).

## 3. Content

`segments` is a JSON array, oldest first, of:

| `kind` | Fields | Source |
|---|---|---|
| `guest` | `t_ms`, `text` | the pinned guest's transcribed speech (`conversation_item_added`, role `user`) |
| `ai` | `t_ms`, `text`, `interrupted` | the receptionist's speech (`role` `assistant`) |
| `staff_segment` | `t_start_ms`, `t_end_ms`, `text` = `[staff segment not transcribed]` | the supervisor, for every `transferred`/`staff_hold` interval; nothing said in that interval is transcribed (no model session runs; no paid STT) |
| `marker` | `t_ms`, `text` | fixed markers: `[call on hold]`, `[AI recovery: <reason>]`, `[returned to AI]`, `[call ended: <reason>]` |

`t_ms` is milliseconds from `call.connected` (`ChatMessage.created_at` minus the call start). The buffer lives in the supervisor and is re-attached to every model session of the call (RESEARCH-native-reuse S1-5).

## 4. Write: `calls.store_transcript`

Trusted runtime only, `runtime_only`, bound session, keyed (`transcript-<call_key>`), one per call (a second under another key is `policy_refused` `transcript_already_stored`). Called in the `ended` entry order. Request: `call_key`, `started_at`, `ended_at`, `chat_context` (string, at most 20480 bytes, or empty), `segments` (at most 2000 items), `redaction_counts` (worker counts). Body cap 320 KiB; unknown fields 400.

Server steps in one transaction: validate; **re-redact every text with the full rule set (§5); the server is authoritative**; escape nothing into HTML (the text is stored as plain text and rendered only with `textContent` or Frappe's escaped read-only field); cap the stored body (`chat_context` + `segments`) at 256 KiB by dropping the oldest `guest`/`ai` segments and setting `truncated`; insert; write the two content-free pointer comments ([call-logs.md](call-logs.md) §4); one `AI Action Log` row with names and counts only. Error snapshots and logs never contain a transcript body (the method's failure path logs the transcript name and sizes only).

## 5. Redaction classes

Applied in this order by the worker and again by the server. Each match becomes `[redacted:<kind>]`.

| Order | Kind | Rule | Status |
|---|---|---|---|
| 1 | `code` | the exact verification codes issued in this call (the worker holds them in memory; never sent to Frappe) | new, worker only, S1-8 |
| 2 | `email` | `call_redaction` `email` rule | existing |
| 3 | `secret` | value after a credential keyword | existing |
| 4 | `token` | 12+ mixed letters and digits | existing |
| 5 | `booking` | ACC booking and confirmation references (`APMT-...`, confirmation tokens), whole token: Appointment names embed customer names | new, S1-8 |
| 6 | `card` | 13-19 digits (spaces or dashes allowed) that pass the Luhn check, before `number` | new, S1-8 (own ~15-line Luhn, no library) |
| 7 | `number` | 4+ digits with separators | existing |
| 8 | `number` | 4+ consecutive spoken digit words (`zero`...`nine`, `oh`) inside `redact()` | new, S1-8 (today only `redact_contact` handles spoken digits) |

Names cannot be redacted reliably: a documented limitation, acceptable on synthetic data (PACKET W9).

## 6. Retention and deletion

- `hooks.py` `default_log_clearing_doctypes = {"AI Call Transcript": 30}` and a static, exception-safe `AICallTranscript.clear_old_logs(days=30)` that deletes with `frappe.db.delete("AI Call Transcript", {"creation": ("<", cutoff)})`: no `Deleted Document`, no `Version`. One `AI Action Log` row per run with the count only.
- **Every** deletion is permanent: the DocType has no delete permission; `on_trash` throws for any path other than the retention job; a migration patch removes any existing `Deleted Document` rows with `deleted_doctype = "AI Call Transcript"` and `Version` rows with `ref_doctype = "AI Call Transcript"`, by DocType only. Site-wide `Deleted Document` retention is not changed (R2 item 16).
- Backups keep copies until they rotate (documented limitation).
- The pointer comments on the call logs stay and then name a deleted record.

## 7. Proof obligations (S1-8 unless stated)

| # | Obligation |
|---|---|
| T1 | DocType JSON matches §1 (fields, permlevels, DocPerms, `track_changes = 0`). |
| T2 | The predicate denies every role in rule 3 alone **and combined** with `Agent` + ticket write, `Agent Manager` or `System Manager`, and `Agent` without ticket write; allows `Administrator`, `System Manager`, `Agent Manager` and `Agent` with write. Same result on every entry point of §2. |
| T2b | **Explicit readers (O7):** `System Manager` and `Administrator` read the body fields (permlevel 1) through form load, `frappe.client.get` and the REST v1 and v2 resource routes, and list all rows; `System Manager` print, export, e-mail and share are refused. The test names both roles, so removing either reader fails it. |
| T3 | `validate_share` throws; a pre-existing DocShare grants nothing; no Share DocPerm. |
| T4 | Server re-redaction catches every class of §5 from a raw-text request; the worker's exact-code rule is tested in the agent suite. |
| T5 | Body never in `Error Log`, logs, `AI Action Log`, `Version`, `Deleted Document`, events or notifications (canary scan). |
| T6 | Retention deletes permanently; counts-only audit; patch cleans old copies. |
| T7 | Insights, Flow, MCP, Webhook/n8n checks run as tests, not assumptions (R2 §2 S1-8). |
| T8 | Portal visibility of the pointer comments on the call logs (they are on TP and CRM call logs only, never on the ticket or Contact). |
