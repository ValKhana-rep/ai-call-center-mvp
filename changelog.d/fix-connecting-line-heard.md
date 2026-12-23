## Unreleased: the caller hears "I am connecting you" before the hold

- When the caller asks for a person, the connecting line is now the voice model's own answer to the
  escalation, and the hold starts when that line has played. Before, the line was requested while
  the escalation was still running: the two waited for each other for 5 seconds, and the caller was
  put on hold without a word.
- The line that nobody can join right now is given the same way. It still promises a callback only
  when the callback record is saved.
- With no answer from the model the hold starts after 6 seconds at the latest.
