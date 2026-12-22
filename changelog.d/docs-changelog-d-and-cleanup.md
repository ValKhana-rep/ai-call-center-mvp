## Unreleased: changelog.d entries and docs cleanup

- A1: `changelog.d/README.md` explains the pending-entry rule. A normal PR adds one `changelog.d/<branch-slug>.md` file and never edits CHANGELOG.md. A maintainer folds the entries in by hand at a release.
- A2: AGENTS.md (Pull requests) gains the changelog rule bullet, linking to `changelog.d/README.md`.
- A3: CHANGELOG.md gains one pointer line to `changelog.d/` at the top. The blank-line fix before the L-21 calendar route heading is skipped, because that heading is not on origin/main.
- A4: README.md describes `CHANGELOG.md` as also holding pending entries in `changelog.d/`.
- A5: AGENTS.md names the CI `root-checks` step "Markdown relative-link check" for the docs check.
- A6: `docs/receptionist/W0-SPIKE.md` says behaviour beyond 10 minutes stays unverified under this protocol. No scenario is capped above 10 minutes.
- A7: `.claude/skills/verify-acc/` (SKILL.md and features) is corrected to the current lane: the docs-only no-op path, the advisory `lane-evidence` job, readiness timing, `seed_missing:contact (N)`, first-failure handling, the simulated code entry, and `request_table`.
- A8: AGENTS.md: the `ci` gate description no longer depends on `pyproject.toml`; the timing-hints line drops the PR #129 note; the test-floors row states what `check_frappe_test_floors.py` compares (per-module counts).
