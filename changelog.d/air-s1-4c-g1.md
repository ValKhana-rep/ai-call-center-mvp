## Unreleased: caller's name and callback number from unverified callers, server part (S1-4c G1)

- Adds `ticket.set_callback_details` (AI Trusted Runtime only, bound session, keyed). It saves a caller's name and
  callback number on a requested callback of a session that was never verified. Refused: another session's ticket,
  a session verified at any time, a ticket that is not a requested callback or is resolved, and any second save.
- Three `HD Ticket` fields (`acc_callback_name`, `acc_callback_number`, `acc_callback_details_at`) at permission
  level 9, the level of `contact` and `raised_by`. Read-only, not in list view, global search or print.
- The raw values exist only in those fields. The operation payload carries peppered HMAC digests, and results and
  audit diffs carry booleans.
- A daily job empties the values 30 days after saving, or 7 days after the ticket is resolved, whichever is first.
  It writes one count-only audit row per run that clears a ticket.
- Contract: `docs/receptionist/contracts/desk-methods.md` section 4a and the `docs/12` method tables.
