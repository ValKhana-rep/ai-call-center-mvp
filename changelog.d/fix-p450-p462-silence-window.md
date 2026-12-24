## Unreleased: the staff silence check no longer ends healthy calls (P-450, P-462)

- The 2 s silence check counts from the start of the check, so one unanswered LiveKit request no
  longer uses it up. The advisory mute has one limit of 0.5 s.
- While neither a revoke nor a removal of the staff member was answered, a muted microphone is not
  silent.
- A tool still open when staff join no longer ends the call: its interrupted speech makes no sound.
- With LiveKit not answering, the caller may hear the staff member for up to 5 s after Hold and 7 s
  after Return to AI before the call ends.
