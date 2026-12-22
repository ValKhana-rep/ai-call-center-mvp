## Unreleased: push-to-main ci runs only when a pin or lock file changes

- CI: `.github/workflows/ci.yml` `push` to `main` gains a `paths:` filter with exactly `deploy/pins.json` and `agent/uv.lock`, the two files that key the pip, yarn and uv caches. Merges that change neither no longer re-run the full `ci` workflow on a SHA the `merge_group` run already tested. `pull_request` and `merge_group` triggers, jobs, the gate and its `needs` are unchanged.
- The second same-site Frappe pass and the residue check still run on every `merge_group` run, and on `push` to `main` when a pin or lock file changes.
- `tests/test_ci_workflow_gate.py` pins the two push paths and fails if `pull_request` or `merge_group` gains a path filter or is removed. `docs/10_UPSTREAM_AND_LICENSE_REGISTER.md` and `deploy/README.md` describe the new push condition.
