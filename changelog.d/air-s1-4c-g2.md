## Unreleased: caller's name and callback number, worker modules (S1-4c G2, part 1)

- The modules with which an unverified caller can leave a name and phone number on their callback ticket
  (`callback_*.py`): shape checks, the collection and its fixed lines, the part of the call that is not kept, the mask
  for a held value, the keyed save. Nothing uses them in a call yet; the wiring follows in part 2.
- Limitations: L-90, L-94 and L-95 in `agent/README.md`.
- Worker logs no longer hold what was said or what was passed to a tool, for any call: the SDK's `lk.pii.*` extras are
  dropped. The tool name, the call id and the message stay.
