## Unreleased: recovery never unpublishes a newer session; seed text is not a guest turn

- A recovery session that starts late no longer unpublishes the AI audio while a newer session is
  adopted or a newer start is pending in a recovery state. When the newer session was already closed
  (staff took the call, or it ended), the late one is still unpublished.
- Limitation: overlapping recovery starts are unverified on live LiveKit.
- The recovery seed no longer records the first session's chat preamble as a Guest turn.
- The emergency instructions now say that the escalate summary names the emergency in the caller's
  own words.
