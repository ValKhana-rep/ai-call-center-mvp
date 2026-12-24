## Unreleased: the agent CI job runs its tests in four parts at the same time

- `scripts/ci_agent_checks.py` divides the agent's test files into four parts, balanced by time,
  and runs them side by side. The run is red unless every part passes and their reports hold
  exactly the number of tests that was collected for every file.
- A failing lint, format or type check still fails the job, but no longer keeps the tests from
  running. CI only: the worker is unchanged.
