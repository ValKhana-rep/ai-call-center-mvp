## Unreleased: transcript notice, refused jobs end, start-up origin check

- The greeting tells the caller that the call is written down as a transcript kept for about 30 days.
- A job refused for want of a guest reservation is now shut down (P-348).
- An origin with an empty port (`https://desk:`) is refused: `HANDOFF_STAFF_ORIGINS` and
  `ACC_CALL_ALLOWED_ORIGINS` stop the start, `ACC_CALL_ACTION_ORIGIN` turns its route off (P-333c).
- The recovery session's seed masks the website chat as the transcript does, keeping its fence
  lines (P-386).
- Tests only: P-425, P-471, P-136.
- Docs: Gemini session resumption and compression as they are, P-339, P-340, L-89, and the condition
  on real callers in [security and privacy](../docs/04_SECURITY_AND_PRIVACY.md).
