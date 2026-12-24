## Unreleased: Voice harness names the record a call-end wait is still missing (P-315)

- When the harness waits for the worker's call end and does not see both records, its message now names what is
  missing: the call log end (`calls.end_call_log` committed), the session end (`session.end_session` ok), or both.
  When only the session end is missing, it no longer says the call log was not seen. A wait ended by a stop rule or a
  log failure names no record. The success text, the check name and its result are unchanged.
- The harness comments and the record-check notes now call the session end record `ok`, not `committed`.
