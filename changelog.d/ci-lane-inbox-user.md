## Unreleased: the ACC lane gets a test-inbox person (BL-01)

- The `acc-lane` job creates `lane.inbox@example.test` on its own disposable site, holding only the `AI Test Inbox`
  role, and issues it an API key at run time. The key is masked before use and kept only in the job's mode-600
  credentials file.
- Needs the `AI Test Inbox` role from the simulated-inbox change; lands after it and before the lane test that reads
  the code from the inbox.
