## Unreleased: caller's name and callback number, in the call (S1-4c G2, part 2)

- After a requested callback ticket is saved for a caller who is not verified, the AI may ask for a name and a
  phone number and save them on that ticket. The part of the call in which they are said is not kept in the
  transcript or in what a recovered AI session gets. An emergency, a transfer, a hold, staff joining, a
  verification and the end of the call stop it at once.
- A save needs the caller's own words after the read-back. Limitation L-96 in `agent/README.md`: only the model
  judges whether those words were a yes.
- Worker logs hold no transcripts and no tool arguments, for any call. For each tool call one line gives the
  tool, its result status and code, the duration and the call reference.
