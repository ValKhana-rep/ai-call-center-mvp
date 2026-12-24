## Unreleased: a failed Gemini reconnect is tried again (P-441)

- **Fix.** After a go-away or a dropped socket, one failed reconnect ended the call as `provider_error`, and a connect with no answer had no limit. A passing fault now gets up to three tries within 9 s, each of at most 4 s; a refusal still ends at once.
- **Limits.** `agent/README.md`, Stated limitations: up to 9 s of silence, a cut sentence is not repeated.
- **Tests.** `agent/tests/test_gemini_reconnect.py`. Three test files now replace `receptionist.voice.ReconnectingRealtimeModel` where they replaced `google.realtime.RealtimeModel`.
