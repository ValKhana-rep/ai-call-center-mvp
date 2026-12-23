## Unreleased: test floors cover agent test modules

- The pull-request test floor check now also covers the agent's test modules (`agent/tests` and
  `agent/lane`, files named `test_*.py`). A removed, renamed, moved or deleted agent test fails
  unless a commit in the PR carries a `Test-removal: <module>: <reason>` trailer for that module,
  the same rule as the Frappe tests.
- Agent tests are counted with a definition pattern that also matches module-level
  `async def test_...`. The Frappe planner's regex and the shard planner are unchanged. Helper
  modules such as `conftest.py` are not counted.
- The check still runs on `pull_request` only, in the existing "Test floors" step. No workflow file
  or dependency changed.
- AGENTS.md: the Enforced-rules test-floors row now names the agent modules.
