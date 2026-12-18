# Hub HTTPS through Tailscale Serve (D-01, W1)

> **Status: runbook only. Nothing here has been run.** The owner runs every step below with sudo and the Tailscale admin console. Agents do not run these steps. This change adds an HTTPS listener for the ACC paths on a separate port. It does not touch the T3 Code listener on 443, and it does not expose anything to the public internet.

## 0. What this changes and what it does not

- **Adds:** tailnet-only HTTPS handlers on one separate port (`ACC_HTTPS_PORT`) for the Preview Desk, the connected Azure Haven path, and same-origin proxy paths to the voice worker's loopback endpoints (handoff, hold, call-token).
- **Does not:** change the T3 Code HTTPS handler on 443; use Funnel; add port forwarding or public DNS; close the plain-HTTP tailnet ports (they stay until acceptance); rename the machine.
- **Tailnet-wide settings:** MagicDNS and HTTPS certificates apply to every device on the tailnet, not just this change.

Config values come from an env file **outside the repository** (see `hub-https.env.example`). The env file is **never sourced**. Each value is read one key at a time with the same data-only parser that `check.sh` uses. Run these commands from the repository root:

```bash
export ENV_FILE="$HOME/acc-hub-https/hub-https.env"      # chmod 600, outside the repo
export SNAP_DIR="$HOME/acc-hub-https/snapshot"          # outside the repo
umask 077
mkdir -p -m 700 "$SNAP_DIR"
[ "$(stat -c %a "$SNAP_DIR")" = 700 ] || echo "STOP: snapshot directory is not mode 700"
envget() { bash deploy/hub-https/check.sh --env "$ENV_FILE" --print-key "$1"; }
for k in HUB_TAILNET_NAME ACC_HTTPS_PORT ACC_HTTPS_ORIGIN SITE_NAME \
         PREVIEW_DESK_TARGET AZURE_HAVEN_PATH AZURE_HAVEN_TARGET \
         WORKER_HANDOFF_PATH WORKER_HANDOFF_TARGET WORKER_HOLD_PATH WORKER_HOLD_TARGET \
         WORKER_TOKEN_PATH WORKER_TOKEN_TARGET; do
  printf -v "$k" '%s' "$(envget "$k")"
done
```

The snapshot files hold live configuration, and `site_config.json` holds secrets. Keep `$SNAP_DIR` out of git and out of any shared folder. Never paste env values, certificate contents or `site_config.json` into a chat, issue or commit.

## 1. Before-snapshot (no change yet)

1. Run the read-only check and keep the report:
   ```bash
   bash deploy/hub-https/check.sh --phase before --env "$ENV_FILE" --out "$SNAP_DIR/check-before.json"
   ```
2. Save the Serve config. This is the baseline for the 443 handler and for rollback:
   ```bash
   tailscale serve status --json > "$SNAP_DIR/serve-before.json"
   tailscale funnel status > "$SNAP_DIR/funnel-before.txt" || true
   ```
3. Snapshot the live-only Hub settings. These are the `site_config` keys (`host_name`, `webserver_host`, `socketio_port`, and the rest of the file) and the nginx config the frontend container loads:
   ```bash
   "${FRAPPE_COMPOSE[@]}" exec -T backend cat "sites/${SITE_NAME}/site_config.json" > "$SNAP_DIR/site_config.before.json"
   "${FRAPPE_COMPOSE[@]}" exec -T backend cat sites/common_site_config.json > "$SNAP_DIR/common_site_config.before.json"
   "${FRAPPE_COMPOSE[@]}" exec -T frontend cat /etc/nginx/conf.d/default.conf > "$SNAP_DIR/nginx-default.before.conf"
   chmod 600 "$SNAP_DIR"/*
   ```
   `FRAPPE_COMPOSE` is the array defined in `deploy/README.md` §3. Confirm the nginx path first with `"${FRAPPE_COMPOSE[@]}" exec -T frontend ls /etc/nginx/conf.d`. Only the path may differ. Do not print these files.

Stop here if the before-report shows failures you did not expect.

## 2. Prerequisite: the Hub already has a neutral hostname

**Before any certificate is issued, the Hub machine must already carry a neutral, non-identifying MagicDNS name** (no personal name, no project or client name, no role words such as "receptionist" or "guest"). Set `HUB_TAILNET_NAME` and `ACC_HTTPS_ORIGIN` to that existing name.

**A rename is not part of this runbook.** Renaming the machine changes the MagicDNS hostname that T3 Code clients use, so it is **a separate owner-coordinated T3 migration and out of scope here.** If the name needs to change, stop and open that migration first.

Certificates for tailnet names come from a public certificate authority, and **Certificate Transparency logs publish the machine name and the tailnet suffix.** Anyone can read those logs. Record the owner's acknowledgement of that disclosure in the change record. It cannot be undone.

`check.sh` enforces the name: the `acc_plan` check requires `ACC_HTTPS_ORIGIN` to equal `https://HUB_TAILNET_NAME:ACC_HTTPS_PORT` exactly, and the 443 comparison uses full Serve keys, so a handler under a different hostname fails.

## 3. Enable MagicDNS and HTTPS in the admin console

1. Enable **MagicDNS** (tailnet-wide).
2. Enable **HTTPS certificates** (tailnet-wide).
3. Check the tailnet access policy (ACL). The HTTPS listener must be reachable only by the intended Preview users and devices. Confirm there is **no Funnel grant** for this machine and no rule that exposes it outside the tailnet.
4. Record the owner acknowledgements in the change record: CT-log disclosure accepted, and the ACL scope.

## 3a. Header prerequisites (required before any ACC path is used)

Frappe's auth code trusts the **first** `X-Forwarded-For` value, and Serve forwards tailnet identity headers, which are personal data. None of the four items below is optional. Record the outcome of each in the change record. Record header **names** and yes/no results only, never header values.

**(a) Capture the installed Serve version's forwarded headers.** Use a synthetic request to a header-echo test:
1. Start a header-echo listener bound to loopback on a free port. It returns, as plain text, the request header **names** and the request path it received, and never the values.
2. Add a temporary Serve mount at a scratch path on `ACC_HTTPS_PORT` that points to that listener, and record the scratch path in `$SNAP_DIR/acc-mounts-added.txt` as section 4 does.
3. From an allowed tailnet device, send one request to the scratch path with a synthetic header, for example `X-Acc-Probe: synthetic-<random>`.
4. Read the echo. It shows which `Tailscale-User-*` names Serve forwarded, and whether the mount prefix was removed from the path it received. Mount-prefix stripping decides how `SAME_ORIGIN_PATHS` and the worker targets must be written.
5. Remove the scratch mount with the section 7 off command, then stop the listener.

**(b) Review the EFFECTIVE nginx config for every proxying location.** Dump it and lock it down:
```bash
"${FRAPPE_COMPOSE[@]}" exec -T frontend nginx -T > "$SNAP_DIR/nginx-effective.conf" 2>/dev/null
chmod 600 "$SNAP_DIR/nginx-effective.conf"
```
Every `location` that contains `proxy_pass` must set **its own** `proxy_set_header X-Forwarded-For $remote_addr;`. nginx replaces, and does not merge, inherited `proxy_set_header` values when a location sets its own, so a location that inherits the header is a failure.

**(c) Strip the identity headers before Frappe, and keep them out of logs.** Every proxying location must also contain:
```nginx
proxy_set_header Tailscale-User-Login "";
proxy_set_header Tailscale-User-Name "";
proxy_set_header Tailscale-User-Profile-Pic "";
```
No `log_format` or `access_log` may reference `$http_tailscale_*`. Set `NGINX_LIVE_CONF_FILE` to the dump so `check.sh` (section 6) checks every proxy location and the log format.

**(d) Rate-limit statement.** The owner confirms, from the worker code, that the worker **applies its global rate cap whenever trusted per-client attribution is unavailable** (no trusted `X-Forwarded-For` from the Serve hop). Record the confirmation in the change record. Per-client limits use trusted `real_ip` from the Serve hop only.

## 4. Add the Serve handlers on the ACC port only

**Before any mutation**, check that the plan is valid and the ACC port is free:

```bash
bash deploy/hub-https/check.sh --phase before --env "$ENV_FILE" --out "$SNAP_DIR/check-before.json"
```

Stop unless the before-report shows `acc_plan` ok (port numeric, between 1 and 65535, not 443, origin equal to `https://HUB_TAILNET_NAME:ACC_HTTPS_PORT`; mount paths valid, distinct and normalized; targets loopback), `acc_https_listening` false, and `acc_serve_handlers` ok with `acc_port_handlers` 0.

Each command adds one handler on `ACC_HTTPS_PORT`. **Never use `reset`, and never run a port-wide `off`.** Each path is recorded only after Serve accepts it, so rollback can remove exactly those mounts:

```bash
: > "$SNAP_DIR/acc-mounts-added.txt"
add_mount() { # add_mount <path> <target>: records the path only after Serve accepted the handler
  tailscale serve --bg --https="$ACC_HTTPS_PORT" --set-path "$1" "$2" && printf '%s\n' "$1" >> "$SNAP_DIR/acc-mounts-added.txt"
}

# Preview Desk at the root of the ACC port
add_mount / "$PREVIEW_DESK_TARGET"
# Connected Azure Haven path
add_mount "$AZURE_HAVEN_PATH" "$AZURE_HAVEN_TARGET"
# Same-origin proxy paths to the voice worker's loopback endpoints (no direct worker exposure)
add_mount "$WORKER_HANDOFF_PATH" "$WORKER_HANDOFF_TARGET"
add_mount "$WORKER_HOLD_PATH" "$WORKER_HOLD_TARGET"
add_mount "$WORKER_TOKEN_PATH" "$WORKER_TOKEN_TARGET"

tailscale serve status --json > "$SNAP_DIR/serve-after.json"
```

- If any `add_mount` fails, stop and use section 7 for the mounts recorded so far.
- Every `*_TARGET` must be a loopback address from the env file (`http://127.0.0.1:PORT`). None may be a public address. The worker targets must bind to loopback only (checked by `check.sh`).
- Do not add a root `/` handler to the 443 port, and do not run any command that names port 443.
- Funnel must stay off. `tailscale funnel status` must not show an active funnel.

## 5. Live-only Hub settings

The following are live-only on the Hub and are not in the repository: `site_config` `host_name`, the nginx `/socket.io` Host header, `webserver_host`, and `socketio_port`. They are changed only if the change record says so. Each change:

1. Record the old value from the snapshot in step 1.
2. Make the change and restart only the services that read it (`backend`, `websocket`, `frontend`, as in `deploy/create-site.sh`).
3. Re-run the after-check (step 6) and keep the diff against the snapshot.

**Open:** the W1 change set does not decide these values. The owner decides them in the change record.

**Client IP and identity headers (required, section 3a):** the live config must satisfy 3a(b) and 3a(c) before the after-check. Read-only:
1. Dump the live frontend config and lock it down (`nginx-live.conf`, as in 3a(b)).
2. Diff it against `nginx-default.before.conf` from step 1. If any proxying location still appends (`$proxy_add_x_forwarded_for`) or lacks the identity-header strips, change those lines to the required form, record the old lines from the snapshot, restart `frontend` only, and dump again.
3. Set `NGINX_LIVE_CONF_FILE` in the env file to the dump. `check.sh` checks **every** `proxy_pass` location for the overwrite line, the three strips, and the absence of any append line, and checks the log format for identity headers. This is a static necessary condition; the probe in section 6.2 is the runtime proof.

## 6. After-check

1. Add the serve-before file to the env file as `SERVE_BEFORE_JSON`, then run:
   ```bash
   bash deploy/hub-https/check.sh --phase after --env "$ENV_FILE" --out "$SNAP_DIR/check-after.json"
   ```
   The report covers: listeners; the ACC plan; Serve status (a status that cannot be read or parsed fails the Serve, Funnel, 443 and ACC checks); Funnel off; the 443 handler matching the before snapshot by full key, hostname included (a missing `SERVE_BEFORE_JSON` fails); the ACC mount map equal to the env (exact path-to-target comparison, no extra mounts); the certificate (days remaining and name only); service HTTP status (code only, ordinal keys); the same-origin paths (each must return its configured status exactly; redirects, 401 and 403 never pass); the socket.io handshake over HTTPS; the nginx checks in 3a(b) and 3a(c); and the secure-context browser check.
2. **Secure-context check, both URLs.** `check.sh` runs `secure-context.mjs` for `SECURE_CONTEXT_DESK_URL` (the Preview Desk) and for `SECURE_CONTEXT_WEBSITE_URL` (the connected website copy). Each run opens the full URL, path included. It requires `npm install` in `deploy/hub-https/` first.
3. Run the three owner-only probes and record each result in the env file as `pass` or `fail`, then re-run step 6.1:
   - **Off-tailnet:** from a device outside the tailnet, the ACC HTTPS origin must fail to connect.
   - **Unauthorised tailnet device:** from a tailnet device not in the ACL, the origin must be refused.
   - **Spoofed forwarding:** from a tailnet device that is allowed, send a request to a Frappe path that needs a session (so an unauthenticated response is expected) with a forged header, and check that the header is not trusted:
     ```bash
     curl -sS -o /dev/null -w '%{http_code}\n' -H "X-Forwarded-For: <forged-address>" "$ACC_HTTPS_ORIGIN/<session-required-path>"
     ```
     Use a forged address that is not this device's address and record it in the change record. The probe passes only if the status is the same as an unforged request, no session or identity is granted by the forged header, and the frontend access log for that request shows the connecting address and not the forged value.
   These are `OFF_TAILNET_RESULT`, `UNAUTH_TAILNET_RESULT` and `SPOOF_FORWARD_RESULT`.
4. Compare the reports:
   ```bash
   diff "$SNAP_DIR/check-before.json" "$SNAP_DIR/check-after.json"
   ```
   Expected differences: `phase`, `generated_at`, the ACC handler count and mount match, and the browser check. Any change to the 443 handler, any new public listener, or any worker port on a non-loopback address is a failure. Roll back.

**Acceptance lines.** The change is accepted only when all of these hold, recorded in the change record:
- **Both secure-context URLs pass** (`secure_context_browser` ok, with `desk` and `website` each `isSecureContext` and `getUserMedia` true).
- **The public build is inert:** the public website build served at `SECURE_CONTEXT_WEBSITE_URL` contains no voice hooks. The owner greps the served assets for each hook identifier listed in the change record, and every count is 0.
- **The retained plain-HTTP ports expose no worker entry point:** from a tailnet device, each plain-HTTP port answers none of the worker mount paths with a worker response. Each request returns a connection refusal, a 404, or the plain-HTTP frontend's own page. The owner records the result per port and per worker path, not the URLs.
- Plain-HTTP ports are **not** closed by this runbook. They stay until acceptance.

## 7. ROLLBACK

**Never run `tailscale serve reset`, and never run a port-wide `off`** (a `--https=PORT off` without `--set-path` removes every handler on that port). Remove only the mounts this runbook recorded in `$SNAP_DIR/acc-mounts-added.txt`, each with its own `--set-path` off command:

```bash
while IFS= read -r p; do
  tailscale serve --https="$ACC_HTTPS_PORT" --set-path "$p" off
done < "$SNAP_DIR/acc-mounts-added.txt"
```

If the recorded list is missing or incomplete, stop. Do not guess. Compare `tailscale serve status --json` with `serve-before.json` and remove only ACC-port paths that are absent from the before snapshot, one `--set-path` off at a time. Then:

1. `tailscale serve status --json` must equal `serve-before.json`. The ACC port was unused in the before snapshot, so the whole file must match.
2. Restore the live-only Hub settings from the snapshot, then restart the services that read them:
   ```bash
   "${FRAPPE_COMPOSE[@]}" cp "$SNAP_DIR/site_config.before.json" "backend:/home/frappe/frappe-bench/sites/${SITE_NAME}/site_config.json"
   "${FRAPPE_COMPOSE[@]}" cp "$SNAP_DIR/common_site_config.before.json" backend:/home/frappe/frappe-bench/sites/common_site_config.json
   "${FRAPPE_COMPOSE[@]}" cp "$SNAP_DIR/nginx-default.before.conf" frontend:/etc/nginx/conf.d/default.conf
   "${FRAPPE_COMPOSE[@]}" restart backend websocket frontend
   ```
   Confirm the container paths with the `ls` in step 1 before copying. If the snapshot and the current file are identical, skip the copy.
3. Re-run the read-only check and compare with the before report:
   ```bash
   bash deploy/hub-https/check.sh --phase before --env "$ENV_FILE" --out "$SNAP_DIR/check-rollback.json"
   diff "$SNAP_DIR/check-before.json" "$SNAP_DIR/check-rollback.json"
   ```
   The ACC listener must be gone, the ACC port must have no Serve handler, and the 443 handler and plain-HTTP ports must match the before report.

Rollback is complete when the rollback report matches the before report, and the T3 Code 443 handler is unchanged.

## 8. Files in this directory

| File | Purpose |
| --- | --- |
| `RUNBOOK.md` | This document (owner-run). |
| `check.sh` | Read-only checks, `--phase before\|after`. Writes one JSON report. `--print-key NAME` prints one config value. |
| `secure-context.mjs` | Headless Chromium check for one full URL: `isSecureContext` and microphone `getUserMedia`. Prints booleans only. |
| `hub-https.env.example` | Placeholder-only env template. The real file lives outside the repository. |
| `package.json`, `test/` | Node tests for argument handling and `check.sh`. Run `node --test deploy/hub-https/test/hub-https.test.mjs` (no network). |
