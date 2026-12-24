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
| `chat_context` | Long Text, `print_hide = 1` | **1** | the fenced Wren chat block ([chat-context.md](chat-context.md) §4) |
| `segments` | Long Text (JSON), `print_hide = 1` | **1** | ordered segments (§3) |

DocType settings: `default_print_format = "AI Call Transcript Metadata"` (a standard Print Format shipped by the app, module `AI Call Center`, `standard = Yes`, Print Format Builder layout listing only the permlevel 0 fields of the table above, no Jinja `html`), `track_changes = 0` (no `Version` rows), `track_views = 0`, `allow_import = 0`, `allow_rename = 0`, `in_create = 1`, `read_only = 1`, `max_attachments = 0`, no web view, no portal, no global-search fields, no title field shown in links, `search_fields` empty.

**DocPerm** (permlevel 0 and 1): `Agent Manager` read; `Agent` read; `System Manager` read (owner ruling O7, 2026-12-18). Nothing else for any role: no create, write, delete, report, export, print, e-mail, share, import, submit. Body fields at permlevel 1 are dropped natively from list, report, filter, sort, group-by and print for anyone without level 1 (`database/query.py:1096-1122`, `www/printview.py:816`). For a level-1 reader, `print_hide` and the `before_print` guard keep the body out of print (§2 "Print").

## 2. Access: one deny-first predicate

`transcript_access(user, doc, ptype)` is used by the `has_permission` hook, and the matching `permission_query_conditions` (PQC) is used for every list, report, link search, autocomplete and count. **Deny rules run before any allow rule**, except rule 0:

0. User `Administrator` → allow `read` (owner ruling O7). Frappe returns `True` for `Administrator` before any permission hook runs, so this rule records the native outcome; rules 1-3 cannot narrow it (see "Known residuals" below).
1. `ptype` is not `read` → deny. This blocks every check that reaches the hook with another `ptype` (e-mail through `communication/email.py:99`, share, report, write). On Frappe 16.65.0 it does **not** block print or `System Manager` export, because neither asks the hook for that `ptype`: `validate_print_permission` passes on `read` alone, so any reader can open printview (`www/printview.py:612-618`), and `can_export` returns `True` for `System Manager` unconditionally (`permissions.py:663-665`). See "Print" and "Known residuals" below.
2. User is `Guest`, disabled, a Website User or holds an HD Customer portal identity → deny.
3. User holds **any** of `AI Receptionist`, `AI Automation`, `AI Trusted Runtime` (`boundary.AI_ROLES`), `Flow User`, or a management principal role used by Flow (`AI Team Supervisor`, `AI Operations Manager`; the former "Nod" roles) → deny, **even when the user also holds `Agent`, `Agent Manager` or `System Manager`** (mixed-role users). The retired `ACC Flow Pilot` string is not a role on any site (Council C3); S3-4 removes it from code after its check for callers and bindings, and this rule does not depend on it.
4. Allow `System Manager` (owner ruling O7).
5. Allow `Agent Manager` (active HD Agent).
6. Allow `Agent` only when `helpdesk.utils.is_agent(user)` and `frappe.has_permission("HD Ticket", "write", doc.ticket, user)`; a transcript with no ticket is never readable by an `Agent`.
7. Otherwise deny.

PQC: `1=0` for every user except `Administrator`, an allowed `System Manager` and an allowed `Agent Manager` (all rows). Agents never list transcripts; they open one from the pointer, where rule 6 applies.

**Explicit readers (owner ruling O7, 2026-12-18; the owner overrode the Council's unanimous recommendation).** `System Manager` and `Administrator` **may** read transcript content. Every other role stays deny-first. Readers: `Administrator`, `System Manager`, `Agent Manager` (active HD Agent), `Agent` with write on the transcript's ticket. A `System Manager` gets `read`. E-mail and share stay denied (rule 1, `validate_share`); print renders no transcript content ("Print" below); export is a native residual ("Known residuals" below). A `System Manager` who also holds an AI, Flow or management role is denied by rule 3. Preflight P-17 lists the `System Manager` holders, which must equal the owner's list.

**Print: the body is unprintable by design.** Any reader can open `/printview` for a transcript, because print passes on `read` (`www/printview.py:612-618`). Two layers keep the body out of every rendered print and PDF:

- `chat_context` and `segments` carry `print_hide = 1` and permlevel 1, so the standard print layout drops them for every user (`is_visible`, `www/printview.py:811-819`).
- **ACC guard (native hook, no fork):** the controller defines `before_print(self, settings=None)`, which empties `chat_context` and `segments` on the in-memory document (never saved). Frappe calls it before any template renders (`www/printview.py:260`, and `run_before_print` at `:635-640` for the print-format generator), the same pattern as `desk/doctype/note/note.py:41`. It also covers a custom print format, whose layout resets `print_hide` to 0 (`www/printview.py:749`), and a Jinja format that reads `doc.segments` directly.
- **Default format:** the DocType's default print format is the metadata-only `AI Call Transcript Metadata` (§1), so `/printview` and `download_pdf` without a `format` render no body field even before the guard runs.

A printed transcript shows only the permlevel 0 metadata of §1 (keys, times, counts).

**Known residuals.**

- **`System Manager` export (native).** `can_export` returns `True` for any user holding `System Manager` (`permissions.py:663-665`), and the export runs the list query, where rule 4 and the PQC allow all rows and the user has level-1 read. A `System Manager` can therefore export the body fields through Report view export (`desk/reportview.py:558`), Data Export and the Data Import template exporter. The `has_permission` hook is never asked for `export` and the PQC hook receives no `ptype`, so no ACC guard exists through native hooks without forking. Accepted: the owner allowed `System Manager` to read transcripts (O7), and export copies only what that role can already read. P-17 keeps the holder list equal to the owner's list.
- **Custom Jinja print format that loads a second copy (native, Sol finding 3).** A Jinja print format can call `frappe.get_doc("AI Call Transcript", <name>)`; in the print sandbox that is `get_doc_as_dict` (`utils/safe_exec.py:308-309, 581`), which loads the document with **no permission check** and without `before_print`, so the body of the loaded copy renders. The guard covers only the document being printed. Creating or editing a Print Format needs `System Manager` (`printing/doctype/print_format/print_format.json`, the only role with create/write), a trusted actor who may already read every transcript under O7. Such a format on the transcript DocType still needs `read` on the printed transcript, so a non-reader gets nothing; it can leak a transcript to a reader who may not read that one (an `Agent` with write on another ticket), and a format on another DocType (for example `HD Ticket`) can leak to anyone who prints that DocType. Accepted as a native residual: closing it would need a fork of the print sandbox. P-17 keeps the `System Manager` holder list equal to the owner's list; canary test T2c records the behaviour.
- **`Administrator`.** It bypasses permission hooks in Frappe, so it can also export a transcript (print still renders no body, by the guard above); it is not a staff or agent login and is excluded from every product path (docs/12 §1.10).
- Direct SQL, `frappe.get_all`, `frappe.db.get_value` and Insights raw SQL bypass hooks: no ACC code path reads this DocType except the retention job and the S1-8 tests.

**Sharing and assignment.** A `DocShare` row overrides the deny on both paths natively: on the document path `false_if_not_shared` re-grants after the controller hook denied (`permissions.py:179-211`), and on the query path a shared name is added to the permission query with OR (`database/query.py` `get_permission_conditions`, "shared documents trump all other restrictions"). So **zero transcript DocShares is an enforced prerequisite** (Sol finding 4):

- **Migrate-time audit:** an `after_migrate` hook counts `DocShare` rows with `share_doctype = "AI Call Transcript"` (`everyone` rows included) and **fails the migrate** (raises, naming the count only) if there is any. It never deletes a share: a found row is a security incident for a person to investigate, and the site does not finish the migrate until the row is removed by hand. Preflight P-17 runs the same count.
- **Write guards:** the controller's `validate_share` throws for every share (DocShare's `validate` calls it, `docshare.py:39`), and an ACC `doc_events` `DocShare` `before_insert` hook refuses any row whose `share_doctype` is `AI Call Transcript`, so a share added with `ignore_permissions` or one that skips the controller is refused too. No Share DocPerm.
- `assign_to` is never used on transcripts.

A share written by direct SQL bypasses both guards (as every SQL write does); the migrate audit and P-17 catch it.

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

The callback name and number window (S1-4c G2) is stored as one `guest` segment with the text `[callback details not kept]`: the server accepts only the marker texts above.

`t_ms` is milliseconds from `call.connected` (`ChatMessage.created_at` minus the call start). The buffer lives in the supervisor and is re-attached to every model session of the call (RESEARCH-native-reuse S1-5).

## 4. Write: `calls.store_transcript`

Trusted runtime only, `runtime_only`, bound session, keyed (`transcript-<call_key>`), one per call (a second under another key is `policy_refused` `transcript_already_stored`). Called in the `ended` entry order, **before** `end_session`: the worker's finalization barrier keeps the AI Session open until this write is confirmed or has exhausted its retries (10 minutes after the end), because an ended session's credential is refused ([call-state.md](call-state.md) §4 "Finalization"). Not called for a call that never connected (no `call.connected`). Request: `call_key`, `started_at`, `ended_at`, `chat_context` (string, at most 20480 bytes, or empty), `segments` (at most 2000 items), `redaction_counts` (worker counts). Body cap 320 KiB; unknown fields 400.

Server steps in one transaction: validate; **re-redact every text with the full rule set (§5); the server is authoritative**; escape nothing into HTML (the text is stored as plain text and rendered only with `textContent` or Frappe's escaped read-only field); cap the stored body (`chat_context` + `segments`) at 256 KiB by dropping the oldest `guest`/`ai` segments and setting `truncated`; insert; write the two content-free pointer comments ([call-logs.md](call-logs.md) §4); one `AI Action Log` row with names and counts only. Error snapshots and logs never contain a transcript body (the method's failure path logs the transcript name and sizes only).

## 5. Redaction classes

Applied in this order by the worker and again by the server. Each match becomes `[redacted:<kind>]`.

| Order | Kind | Rule | Status |
|---|---|---|---|
| 1 | `code` | verification codes of this call. The worker holds in memory only the codes the caller typed (never sent in the transcript payload; a typed code reaches Frappe only through `complete_verification`). The server masks every code issued in the session by matching 6-unit digit or digit-word windows (spaces, dots, dashes, parentheses and, in this step only, commas between units) against the stored salted, peppered `code_hash` | S1-8 (worker), S1-8/BL-01 (server) |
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
| T1 | DocType JSON matches §1 (fields, permlevels, `print_hide` on both body fields, DocPerms, `track_changes = 0`); the controller defines `before_print` (§2 "Print"). |
| T2 | The predicate denies every role in rule 3 alone **and combined** with `Agent` + ticket write, `Agent Manager` or `System Manager`, and `Agent` without ticket write; allows `Administrator`, `System Manager`, `Agent Manager` and `Agent` with write. Same result on every entry point of §2. |
| T2b | **Explicit readers (O7):** `System Manager` and `Administrator` read the body fields (permlevel 1) through form load, `frappe.client.get` and the REST v1 and v2 resource routes, and list all rows; `System Manager` e-mail and share are refused. **Print:** for both roles, `/printview` and `download_pdf` of a transcript render no transcript content, with the standard format and with a custom format whose layout includes both body fields (a canary string in the fixture body is absent from the HTML and the PDF text). **Export:** the test records the native residual (`System Manager` export of the body succeeds), so a Frappe change that closes it is noticed. The test names both roles, so removing either reader fails it. |
| T2c | **Second-copy canary (native residual, §2):** a custom Jinja Print Format on `AI Call Transcript` whose template calls `frappe.get_doc("AI Call Transcript", <other transcript>)` and prints a field of it: a non-reader (rule-3 role; `Agent` without ticket write) requesting `/printview` and `download_pdf` gets a permission refusal and the canary string of the fixture body is absent. The test also records the residual: for a reader of the printed transcript the canary of the *other* transcript is present, so a Frappe change that closes it is noticed. The default print format of the DocType is `AI Call Transcript Metadata` and renders no body field. |
| T3 | `validate_share` throws and the `DocShare` `before_insert` guard refuses a share with `ignore_permissions`; no Share DocPerm. With a transcript `DocShare` row inserted by SQL (bypassing both guards) for a denied reader: the migrate audit **fails** and deletes nothing, and P-17 fails; the test also asserts the native outcome that makes the audit a prerequisite, on the document path (`frappe.has_permission`, `frappe.client.get`) and on the query path (`get_list`, report view), so the denied reader stays denied only because a site with that row cannot finish a migrate or pass preflight. |
| T3b | **Finalization:** `store_transcript` called while the AI Session is still open succeeds; a transient failure (503, then success) during the `ended` finalization is retried with the same key and stored once, and `end_session` runs only afterwards ([call-state.md](call-state.md) §4 "Finalization"). A call that never connected stores no transcript. |
| T4 | Server re-redaction catches every class of §5 from a raw-text request; the worker's exact-code rule is tested in the agent suite. |
| T5 | Body never in `Error Log`, logs, `AI Action Log`, `Version`, `Deleted Document`, events or notifications (canary scan). |
| T6 | Retention deletes permanently; counts-only audit; patch cleans old copies. |
| T7 | Insights, Flow, MCP, Webhook/n8n checks run as tests, not assumptions (R2 §2 S1-8). |
| T8 | Portal visibility of the pointer comments on the call logs (they are on TP and CRM call logs only, never on the ticket or Contact). |
