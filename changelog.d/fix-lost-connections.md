## Unreleased: a lost connection is never ignored, and a caller's hang-up is recorded

- A lost connection is never ignored: only a deliberate hang-up ends the call at once; every other
  disconnect reason, unknown ones and `DUPLICATE_IDENTITY` included, starts the reconnect grace for
  the caller and for staff (contract row G04 removed).
- A caller's hang-up or lost connection is now recorded as one. Outcome `abandoned`: the caller left
  before anything was finished, also after a plain question. These calls show up in the reports for
  the first time (they were stored as `unknown`); old rows are not changed.
