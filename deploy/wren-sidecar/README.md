# Demo Wren sidecar (S1-13)

Small Node 24 service that answers the connected website's Wren chat from the published facts file, through the Anthropic API with a US$1.00 per UTC day cap. Synthetic data only. It has no Frappe access and keeps no chat history.

- Routes: `POST /azure-haven/api/wren`, `GET /healthz`, `GET /usage` (port 8787 inside the container).
- Dependency: the official `@anthropic-ai/sdk`, pinned exactly in `package.json` and locked in `package-lock.json`.
- Configuration is read from container environment variables; see `src/config.mjs` for names and ranges. Only variable names appear in errors.
- Ledger: `wren-spend.json` in the state directory. It locks and fails closed when unreadable; the owner unlock procedure is in the deploy notes.

Tests run with Node only (no network beyond 127.0.0.1 stubs):

```sh
npm ci --ignore-scripts
npm test
```

Operations, the Demo key, the knowledge file and the ingress snippet are documented in [`../README.md`](../README.md), section 12.
