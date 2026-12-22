## Unreleased: AGENTS.md project profile and Sol gate wording

- AGENTS.md now has a `## Project profile` table with every project value filled in, as
  the repository onboarding rules require. Its rows are read by the shared review and merge rules.
- The external-model rule now matches the Sol gate in the shared review rules: external models give
  feedback and never replace the Opus review; a security file or sensitive area waits for the
  coordinator's `SOL CLEAR` on the exact head, and a clearance never carries over to a new head.
- Merged work covered by a recorded deployment window gets its Preview and Demo evidence in that window.
- Memory limit on Main updated to 3 working agents (2 after an out-of-memory kill) and 2 pre-PR checks;
  pre-PR steps g and h (agent) are listed.
- Nothing runs on the owner's laptop by default; an exception is approved once per project and
  recorded in the project profile.
