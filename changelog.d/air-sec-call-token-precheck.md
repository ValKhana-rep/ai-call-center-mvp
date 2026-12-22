## Unreleased: Call-token and handoff precheck

- Call-token and handoff requests are validated before rate buckets are charged: a malformed or unsigned guest call-token request no longer consumes the global or per-client limit, and a handoff token of the wrong shape is refused before the router window.
