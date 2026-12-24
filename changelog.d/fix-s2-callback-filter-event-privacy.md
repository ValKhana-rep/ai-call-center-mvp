## Unreleased: callback filters, booking Event privacy and small Desk fixes

- Access Log no longer keeps an export filter on the callback name or number; a patch masks older rows (L-68).
- A Website User reads no Event and no participant row, also not their own booking's (L-69).
- The missed-call subject for a call that ended before anyone joined says so (P-376).
- Desk call panel: the call limit warning is not late after a lost connection, and a new Join starts without the last
  call's state (P-325, P-197).
