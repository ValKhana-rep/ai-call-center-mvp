# Caller verification

Status: **partly driven**. The lane only starts the challenge, inside the AH-04 call.

## What the lane drives

- The caller gives the seeded contact's email during the call. The receptionist calls
  `verify_customer` with that email as `contact_ref`, which starts the challenge.
- The lane does not enter the code. It is only in the simulated test inbox (BL-01), which serves a person
  holding `AI Test Inbox` and refuses Administrator and the AI principals; no identity the lane holds can
  read it, and no method returns a code to the caller's browser. `verify.entered` is recorded as `not_run`
  (`verification code read needs a test-inbox identity, parked by the owner`).
- The lane then only looks up slots. See `spa-booking.md`.

## Not driven by the lane yet

- Wrong or unknown email, and a contact with no match.
- A caller who is verified but then asks for a different contact.
- Reading the inbox, entering the code and reaching `verified` (parked by the owner).

Ideas for future assertions (not in the code today): an unknown email is refused; the verified state
is reached only through the trusted runtime; a second verification in the same call does not change
the first contact.
