## Unreleased: caller's name and callback number from unverified callers, server part (S1-4c G1)

- Adds `ticket.set_callback_details` (AI Trusted Runtime only, bound session, keyed). It saves a caller's name and
  callback number on a requested callback of a session that was never verified. One save per ticket, ever: any later
  save is refused, including the same values under a new key. Refused: another session's ticket, a session verified at
  any time, a ticket that is not a requested callback or is resolved.
- Three `HD Ticket` fields (`acc_callback_name`, `acc_callback_number`, `acc_callback_details_at`) at permission
  level 8. This deviates from the spec's level 9 (owner-approved on the coordinator's word): level 9 is read by the
  customer roles through the existing level-7 copy, while level 8 is read and written only by System Manager, Agent and
  Agent Manager. No DocPerm, role or nod_access grant changed. The fields are read-only, not in list view, global
  search or print.
- Staff with level 8 write still cannot change the values: `ticket_guard` refuses every change outside the method, for
  every user, by save and by `frappe.client.set_value`. Deleting a ticket empties the values before Frappe writes its
  Deleted Document copy. A split copy is refused while the AI fields are set.
- The raw values exist only in those fields. The operation payload carries peppered HMAC digests, and results and audit
  diffs carry booleans.
- A daily job empties the values 30 days after saving, or 7 days after the ticket is resolved, whichever is first. It
  writes one count-only audit row per run that clears a ticket.
- Contract: `docs/receptionist/contracts/desk-methods.md` section 4a and the `docs/12` method tables.
