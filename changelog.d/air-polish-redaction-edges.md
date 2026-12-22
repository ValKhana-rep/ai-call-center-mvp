## Unreleased: redaction catches quoted file paths and digits split at punctuation

- Voice harness. A double-quoted `file://` URL whose path holds a double quote is masked to the end of the line, not only up to that quote (`redact.mjs`).
- Call transcript. An ellipsis, an en or em dash, or a straight or curly quote at the edge of a turn no longer keeps a code, card or digit run split across turns from being redacted (`transcript.py`).
- Call transcript. A code, card or digit run split across turns is now matched for all speakers and for each speaker alone before any text is masked, so masking for one view no longer leaves part of a run for another. This also closes an existing gap on `main`, where some splits around a turn of the other speaker were only partly redacted.
- Limitation: the wider join can also mask ordinary spoken numbers in neighbouring turns (for example "one two" followed by "three four are the backups"). Over-masking is the safe side.
