## Unreleased: S1-4c PR A: a committed warm transfer is activated in Frappe and cleared at the end

- When the AI commits a warm transfer, the worker activates it with `calls.set_call_live` after the
  room metadata of that epoch is written. Desk then shows Join and the waiting ping. An activation
  that is not confirmed within 2 s is not sent: the call goes on and recovers as before.
- The activation is retried with the same key and never blocks the call. At finalization the worker
  clears each activation it made, with its own key. A refused or failed step is audited by name only.
- The escalation number is the server's `n` from the trusted `ticket.escalate` result, never the
  worker's own count or the model's text.
- Handoff stays off by default; no deploy setting changes.
