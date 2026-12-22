# Demo Wren sidecar (S1-13)

Small Node 24 service that answers the connected website's Wren chat from the published facts file, through the Anthropic API with a US$1.00 per UTC day cap. Synthetic data only. It has no Frappe access and keeps no chat history.

- Routes: `POST /azure-haven/api/wren`, `GET /healthz`, `GET /usage` (port 8787 inside the container).
- Dependency: the official `@anthropic-ai/sdk`, pinned exactly in `package.json` and locked in `package-lock.json`.
- Configuration is read from container environment variables; see `src/config.mjs` for names and ranges. Only variable names appear in errors.
- Ledger: `wren-spend.json` in the state directory. It locks and fails closed when unreadable; the owner unlock procedure is in the deploy notes. Each file write includes the open reservation (`reservedMicroUsd`). On restart an open reservation counts as spent for the saved day, so a call cut short by a restart still counts. A file from before that field existed loads with 0 reserved.
- Order of checks on `POST /azure-haven/api/wren`: origin, content type, body size, JSON parse, in-flight limit, ledger lock, daily limit, then the per-minute rate slot, then the spend reservation. Only a request that passes all of them before the rate step takes a rate slot; refused junk never does.
- Origin check (`403 origin_refused`, no slot taken):
  - A request whose `Sec-Fetch-Site` is present and not `same-origin` is refused.
  - Origin `null` is refused, with or without `Sec-Fetch-Site`.
  - An `Origin` is accepted when `Sec-Fetch-Site: same-origin` is sent, when it is listed in `WREN_ALLOWED_ORIGINS`, or when its host and port equal the request's `Host` header (case-insensitive). The same-host rule exists because browsers send `Sec-Fetch-Site` only to HTTPS or localhost: a Hub page on plain HTTP and a tailnet address sends an `Origin` and no `Sec-Fetch-Site`. The sidecar sees the client's `Host` only if the ingress passes it through (`proxy_set_header Host $http_host;` in the location snippet). Without that line the `Host` is `wren-demo:8787`, and every browser POST is refused.
  - `WREN_ALLOWED_ORIGINS` is an optional comma-separated list of exact origins (`https://host[:port]`); `null` is not accepted. The Demo leaves it empty.
  - Requests with neither `Origin` nor `Sec-Fetch-Site` are allowed.
  - This is a browser guard, not authentication: the sidecar still relies on the rate and daily limits and the ingress.
- Hub deploy order: update the ingress location first (it sets the `Host` header), reload nginx, then rebuild and start the new sidecar. Starting the new sidecar first refuses every browser chat POST with 403 until the ingress is updated; the website then falls back to its local answer.

Tests run with Node only (no network beyond 127.0.0.1 stubs):

```sh
npm ci --ignore-scripts
npm test
```

Operations, the Demo key, the knowledge file and the ingress snippet are documented in [`../README.md`](../README.md), section 13.
