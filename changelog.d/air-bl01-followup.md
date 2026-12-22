## Unreleased: verification codes read out as a list are masked; BL-01 doc fixes

- The server's transcript redaction now masks an issued verification code spoken with commas
  ("4, 8, 1, 5, 1, 6", "481, 516"). Only the hash-checked code step accepts commas; prices such as
  "1,200" and other digit lists are unchanged.
- Docs: the demo runbook, agent README and transcript contract say that a person holding
  `AI Test Inbox` reads the code in Desk, the worker holds only typed codes, and the server matches
  issued codes by hash.
