## Unreleased: redaction catches quoted file paths and digits split at punctuation

- Voice harness. A double-quoted `file://` URL whose path holds a double quote is masked to the end of the line, not only up to that quote (`redact.mjs`).
- Call transcript. An ellipsis, an en or em dash, or a straight or curly quote at the edge of a turn no longer keeps a code, card or digit run split across turns from being redacted (`transcript.py`).
