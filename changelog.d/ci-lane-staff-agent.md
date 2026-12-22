## Unreleased: the ACC lane gets a Front Desk staff agent for the handoff lane

- The `acc-lane` job creates `lane.agent@example.test` on its own disposable site: a Helpdesk agent (role `Agent`
  and an active `HD Agent` record) and a member of the `Front Desk` team. Its API key is issued at run time, masked
  before use and kept only in the job's mode-600 credentials file. The job fails with a short error if the member
  is not in place after setup.
- Needs no workflow permission, app role or deploy setting change. Lands before the handoff lane test that uses it.
