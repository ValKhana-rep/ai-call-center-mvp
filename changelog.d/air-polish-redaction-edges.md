## Unreleased: redaction catches quoted file paths and digits split at punctuation

- Voice harness. A double-quoted `file://` URL with any later double quote on the line (for example one inside the path) is masked to the line end, not only up to that quote. A literal `[PATH]` after `file://` no longer leaves the rest of the line unmasked (`redact.mjs`).
- Call transcript. An ellipsis, an en or em dash, or a straight or curly quote at the edge of a turn no longer keeps a code, card or digit run split across turns from being redacted (`transcript.py`).
- Call transcript. A code, card or digit run split across turns is now matched for all speakers and for each speaker alone before any text is masked, so masking for one view no longer leaves part of a run for another. This also closes an existing gap on `main`, where some splits around a turn of the other speaker were only partly redacted.
- Call transcript. A turn that holds part of a cross-turn match also has everything the per-turn rules mask in it masked, so no readable rest of an e-mail address, secret, token, booking reference or number is stored.
- Limitation: the wider join can also mask ordinary spoken numbers in neighbouring turns (for example "one two" followed by "three four are the backups"). Over-masking is the safe side.
