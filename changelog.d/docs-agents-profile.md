## Unreleased: AGENTS.md project profile and Sol gate wording

- AGENTS.md now has a `## Project profile` table with every project value filled in, as
  the repository onboarding rules require. Its rows are read by the shared review and merge rules.
- The external-model rule now matches the Sol gate in the shared review rules: external models give
  feedback and never replace the Opus review; a security file or sensitive area waits for the
  coordinator's `SOL CLEAR` on the exact head, and a clearance never carries over to a new head.
- Memory limit on Main updated to 3 working agents (2 after an out-of-memory kill) and 2 pre-PR checks.
- Pre-PR checks: nothing runs on the owner's laptop, one-line scripts included; a needed exception is
  asked first with the exact command.
