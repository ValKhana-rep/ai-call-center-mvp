# Pending changelog entries

This folder holds changelog entries that are not yet in [CHANGELOG.md](../CHANGELOG.md).

## Rules for a normal PR

- Add one new file per PR: `changelog.d/<branch-slug>.md`. The slug is the branch name with `/`
  replaced by `-`. For example, `fix/l21-calendar-route` becomes `fix-l21-calendar-route.md`.
- The file holds the same entry the PR would have put in CHANGELOG.md: a `## Unreleased: <title>`
  heading followed by bullets.
- A normal PR never edits CHANGELOG.md. Parallel edits to that file caused the merge conflicts that
  ejected #143 and #150 from the merge queue.
- Relative links resolve from this folder, so they need `../` (for example `../docs/...`).
- `scripts/check_retired_terms.py` scans these files. Only CHANGELOG.md is exempt, so use the current
  review wording from [AGENTS.md](../AGENTS.md).

## Folding at a release or milestone

A maintainer folds the pending entries into CHANGELOG.md by hand, newest first, removes the `../`
prefix from links so they resolve from the repository root, and then deletes the folded files.
There is no generator tool and no dependency.
