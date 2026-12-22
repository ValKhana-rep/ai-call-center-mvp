# Caller verification

Status: **partly driven**. The lane drives only the verified path, inside the AH-04 booking.

## What the lane drives

- The caller gives the seeded contact's email during the call. The receptionist calls
  `verify_customer` with that email as `contact_ref`, which starts the challenge.
- The harness simulates trusted code delivery and keypad submission, exercising token read and
  completion together. `verify.entered` asserts the final result: the trusted runtime enters `verified`.
- The lane then goes on to find, propose and book. See `spa-booking.md`.

## Not driven by the lane yet

- Wrong or unknown email, and a contact with no match.
- A caller who is verified but then asks for a different contact.
- Token reading and completion as separate assertions (`read_verification_token`,
  `complete_verification`). The harness exercises both together, and only the final `verify.entered`
  result is asserted.

Ideas for future assertions (not in the code today): an unknown email is refused; the verified state
is reached only through the trusted runtime; a second verification in the same call does not change
the first contact.
