## Unreleased: caller's name and callback number from unverified callers, server part (S1-4c G1)

- Adds `ticket.set_callback_details` (AI Trusted Runtime only, bound session, keyed, `name` and `number` body-only).
  It saves a caller's name and callback number on a requested callback of a session that was never verified. One save
  per ticket, ever: any later save is refused, including the same values under a new key. Refused: another session's
  ticket, a session verified at any time, a ticket that is not a requested callback or is resolved.
- Three `HD Ticket` fields (`acc_callback_name`, `acc_callback_number`, `acc_callback_details_at`) at permission
  level 8, the coordinator-approved deviation from the spec's level 9: level 9 reaches the customer roles through the
  existing level-7 copy, level 8 is read and written only by System Manager, Agent and Agent Manager. No DocPerm, role or
  nod_access grant changed. Read-only, not in list view, global search or print.
- A System Manager counts as staff for these fields only with an HD Agent record (Helpdesk v16.3.0 `is_agent`).
- Staff with level 8 write cannot change the values: `ticket_guard` refuses every change outside the method, for every
  user, by save and by `frappe.client.set_value`. Helpdesk's `delete_ticket` keeps no value in
  Deleted Document; a split copy is refused while the AI fields are set.
- The raw values exist only in those fields. The operation payload carries peppered HMAC digests, and results and audit
  diffs carry booleans.
- Name shapes such as `ayla.app` are accepted on purpose: only the known endings (`.com`, `.net`, `.org`, `.io`, `.co`,
  `.uk`, `.info`, `.biz`), `www.`, `://` and `@` are refused.
- A daily job empties the values 30 days after saving, or 7 days after the ticket is resolved, whichever is first. Per
  ticket it re-checks the expiry under a `NOWAIT` row lock and commits once per ticket cleared; a locked ticket is caught
  by the next run; a ticket that deadlocks is treated the same way and the run goes on. A run that erases nothing because
  every try was locked or deadlocked writes an ERROR line with counts. Any other failure is logged at ERROR (class name and
  counts only), and a run that erases nothing because of such a failure fails the job, so personal data cannot stay past
  its limit unnoticed. Each ticket's erasure and its count-only audit row are committed together.
- Merging a ticket with details into another carries no value to the target.
- Contract: `docs/receptionist/contracts/desk-methods.md` section 4a and the `docs/12` method tables.
