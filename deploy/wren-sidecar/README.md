# Demo Wren sidecar (S1-13)

Small Node 24 service that answers the connected website's Wren chat from the published facts file, through the Anthropic API with a US$1.00 per UTC day cap. Synthetic data only. It has no Frappe access and keeps no chat history.

- Routes: `POST /azure-haven/api/wren`, `GET /healthz`, `GET /usage` (port 8787 inside the container).
- Dependency: the official `@anthropic-ai/sdk`, pinned exactly in `package.json` and locked in `package-lock.json`.
- Configuration is read from container environment variables; see `src/config.mjs` for names and ranges. Only variable names appear in errors.
- Ledger: `wren-spend.json` in the state directory. It locks and fails closed when unreadable; the owner unlock procedure is in the deploy notes. Each file write includes the open reservation (`reservedMicroUsd`). On restart an open reservation counts as spent for the saved day, so a call cut short by a restart still counts. A file from before that field existed loads with 0 reserved.
- Order of checks on `POST /azure-haven/api/wren`: origin, content type, body size, JSON parse, in-flight limit, ledger lock, daily limit, then the per-minute rate slot, then the spend reservation. Only a request that passes all of them before the rate step takes a rate slot; refused junk never does.
- Origin check (`403 origin_refused`, no slot taken): a request whose `Sec-Fetch-Site` is present and not `same-origin` is refused. An `Origin` header is refused unless it is listed in `WREN_ALLOWED_ORIGINS` or the browser sent `Sec-Fetch-Site: same-origin`. `WREN_ALLOWED_ORIGINS` is an optional comma-separated list of exact origins (`https://host[:port]`); `null` is not accepted. Requests with neither header are allowed. This is a browser guard, not authentication: the sidecar still relies on the rate and daily limits and the ingress.

Tests run with Node only (no network beyond 127.0.0.1 stubs):

```sh
npm ci --ignore-scripts
npm test
```

Operations, the Demo key, the knowledge file and the ingress snippet are documented in [`../README.md`](../README.md), section 13.
