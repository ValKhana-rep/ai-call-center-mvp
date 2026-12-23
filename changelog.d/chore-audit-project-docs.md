## Unreleased: project docs audit (lane skill, PR template, AGENTS.md)

- `.claude/skills/verify-acc/` (SKILL.md and features) describes the lane as it is now: the four scenario
  groups (AH-04 booking, staff handoff, recovery after an escalation, guard stop), the docs-only path, the
  staff principal, the call-action key file `ACC_LANE_CALL_ACTION_KEY_FILE`, and what each group still fakes.
  Three short feature files are added. Check counts point to the tuples in the code: `REQUIRED_CHECKS`,
  `STOP_CHECKS` (guard stop) and `CLEARED_CHECKS` (staff-left reset). The skill states that an evidence PASS
  needs the whole job, and that the triage order is the verdict first, then the test code.
- `.github/PULL_REQUEST_TEMPLATE.md` keeps only the headings Summary, Limitations, Validation, Self-review,
  Review and Clearances needed. The v1.1 traceability section and the document 11 and GATE-00 lines are gone.
  It asks for acceptance criteria and edge paths, and its SOL CLEAR line names a sensitive area or a security file.
- `README.md`: the D1 row and the M1′ item 3 no longer say that hosting waits for the product host or
  that M1′ is to be executed. Both now point to AGENTS.md (Preview, then Demo, on the product host). No test
  pins that text.
- AGENTS.md: the Project section drops the M1′ authorization and the sentence that waited for the product
  host. One sentence now points to the Preview, then Demo rule in the project profile. The pull request rules
  add two lines: a lane change updates the verify-acc skill in the same PR, and a queued PR has its
  `PASS <full sha> round N` comment. No gate, clearance, Full Stop or merge rule changes.
- AGENTS.md: the 400-line PR limit counts product code only; a larger PR gives its reason in one line.
