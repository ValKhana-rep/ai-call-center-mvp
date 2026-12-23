## Unreleased: the voice harness checks where the test inbox login goes

- A live run of AH-02, AH-03, AH-04 or AH-07 now needs `ACC_DESK_URL` to be an https origin listed in
  `ACC_ALLOWED_ORIGINS`, and refuses before it reads the test inbox login. Before, the address was
  checked only for scenarios with staff steps, so these four could send that login to any address.
- The refusal names the variable and never its value (P-400).
