# Caller verification

Status: **partly driven**. The lane drives only the verified path, inside the AH-04 booking.

## What the lane drives

- The caller gives the seeded contact's email during the call. The receptionist calls
  `verify_customer` with that email as `contact_ref`.
- The trusted runtime enters the state `verified`. The lane checks this as `verify.entered`.
- The lane then goes on to find, propose and book. See `spa-booking.md`.

## Not driven by the lane yet

- Wrong or unknown email, and a contact with no match.
- A caller who is verified but then asks for a different contact.
- Token reading and completion as separate checks (`read_verification_token`,
  `complete_verification`). The lane does not assert them on their own.

Ideas for future assertions (not in the code today): an unknown email is refused; the verified state
is reached only through the trusted runtime; a second verification in the same call does not change
the first contact.
