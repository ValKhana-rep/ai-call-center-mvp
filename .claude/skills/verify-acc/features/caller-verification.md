# Caller verification

Status: **partly driven**. The lane drives only the verified path, inside the AH-04 booking.

## What the lane drives

- The caller gives the seeded contact's email during the call. The receptionist calls
  `verify_customer` with that email as `contact_ref`, which starts the challenge.
- While the code is pending, Administrator and the AI receptionist are refused by
  `verification.list_test_messages` (`inbox.admin_refused`, `inbox.ai_refused`).
- A person holding only `AI Test Inbox`, created by the job on its own site, reads the code there. The
  lane takes the message of the challenge this call started and types the code on the code entry.
  `verify.entered` asserts the final result: the trusted runtime enters `verified`. If the code cannot be
  read, the check fails. No method returns a code to the runtime or the caller's browser (BL-01).
- The lane then goes on to find, propose and book. See `spa-booking.md`.

## Not driven by the lane yet

- Wrong or unknown email, and a contact with no match.
- A caller who is verified but then asks for a different contact.

Ideas for future assertions (not in the code today): an unknown email is refused; the verified state
is reached only through the trusted runtime; a second verification in the same call does not change
the first contact.
