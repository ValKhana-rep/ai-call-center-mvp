## Unreleased: the verification code can no longer reach the caller's browser (BL-01)

- Removed the caller-channel method `receptionist.verification.deliver`, the worker's code read
  (`simulated_delivery`) and `verification.read_verification_token`. The code is read only in the simulated test
  inbox by a person holding `AI Test Inbox`, and typed by the caller.
- Transcript redaction now learns only the codes the caller typed; a code read aloud and never typed is left to
  the generic digit rules.
