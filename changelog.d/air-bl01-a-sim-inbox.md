## Unreleased: simulated verification inbox (BL-01)

- New role `AI Test Inbox`, for people only: an AI principal cannot be given it, and the role cannot be renamed or merged.
- New method `verification.list_test_messages` and Desk page `ai-test-inbox` show pending simulated verification
  messages (masked contact hint, challenge, code, expiry). Each code is read once from the existing outbox; no code is
  stored in the database.
- A login-as session (Administrator impersonating a tester) is refused with 403 before anything is read, so no code is taken in that session.
- The existing trusted-runtime read stays until its follow-up removal in the same release (the three changes land
  together); the two share one outbox entry, so only one of them receives a code.
