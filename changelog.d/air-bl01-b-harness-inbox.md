## Unreleased: harness and acceptance scripts read the code from the test inbox (BL-01)

- The voice harness reads the verification code from the simulated test inbox, not from the caller's page. A
  `verify_code` step needs `ACC_DESK_URL`, `ACC_TEST_INBOX_USER` and `ACC_TEST_INBOX_PASSWORD`.
- The acceptance scripts read it with `verification.list_test_messages` and need `ACC_TEST_INBOX_KEY` and
  `ACC_TEST_INBOX_SECRET`. Both logins belong to a dedicated person account holding only `AI Test Inbox`.
