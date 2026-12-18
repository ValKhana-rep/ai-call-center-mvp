# Hub HTTPS through Tailscale Serve (D-01, W1)

> **Status: runbook only. Nothing here has been run.** The owner runs every step below with sudo and the Tailscale admin console. Agents do not run these steps. This change adds an HTTPS listener for the ACC paths on a separate port. It does not touch the T3 Code listener on 443, and it does not expose anything to the public internet.

## 0. What this changes and what it does not

- **Adds:** tailnet-only HTTPS handlers on one separate port (`ACC_HTTPS_PORT`) for the Preview Desk, the connected Azure Haven path, and same-origin proxy paths to the voice worker's loopback endpoints (handoff, hold, call-token).
- **Does not:** change the T3 Code HTTPS handler on 443; use Funnel; add port forwarding or public DNS; close the plain-HTTP tailnet ports (they stay until acceptance).
- **Tailnet-wide settings:** MagicDNS and HTTPS certificates apply to every device on the tailnet, not just this change.

Commands below read values from an env file **outside the repository** (see `hub-https.env.example`). Load it with `set -a; . "$ENV_FILE"; set +a` in the shell you run from. Never paste env values, certificate contents or `site_config.json` into a chat, issue or commit.

```bash
export ENV_FILE="$HOME/acc-hub-https/hub-https.env"      # chmod 600, outside the repo
export SNAP_DIR="$HOME/acc-hub-https/snapshot"          # chmod 700, outside the repo
mkdir -p -m 700 "$SNAP_DIR"
set -a; . "$ENV_FILE"; set +a
```

The snapshot files hold live configuration, and `site_config.json` holds secrets. Keep `$SNAP_DIR` out of git and out of any shared folder.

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

## 2. Choose a neutral machine name **before** certificates are issued

Certificates for tailnet names come from a public certificate authority. **Certificate Transparency logs publish the machine name and the tailnet suffix.** Anyone can read those logs.

- In the Tailscale admin console, rename the Hub machine to a **neutral, non-identifying name** (no personal name, no project or client name, no role words such as "receptionist" or "guest").
- Acknowledge that the machine name and tailnet suffix will be public in CT logs. This cannot be undone.
- Set `HUB_TAILNET_NAME` and `ACC_HTTPS_ORIGIN` in the env file to the new name. Any live setting that embeds the old name (for example `host_name`) is covered by the snapshot in step 1 and is handled in step 5.

## 3. Enable MagicDNS and HTTPS in the admin console

1. Enable **MagicDNS** (tailnet-wide).
2. Enable **HTTPS certificates** (tailnet-wide).
3. Check the tailnet access policy (ACL). The HTTPS listener must be reachable only by the intended Preview users and devices. Confirm there is **no Funnel grant** for this machine and no rule that exposes it outside the tailnet.
4. Record the owner acknowledgements in the change record: CT-log disclosure accepted, and the ACL scope.

## 4. Add the Serve handlers on the ACC port only

Each command adds one handler on `ACC_HTTPS_PORT`. **Never use `reset`.** Run each line and then check the status.

```bash
# Preview Desk at the root of the ACC port
tailscale serve --bg --https="$ACC_HTTPS_PORT" --set-path / "$PREVIEW_DESK_TARGET"

# Connected Azure Haven path (the path is set in the env file)
tailscale serve --bg --https="$ACC_HTTPS_PORT" --set-path "$AZURE_HAVEN_PATH" "$AZURE_HAVEN_TARGET"

# Same-origin proxy paths to the voice worker's loopback endpoints (no direct worker exposure)
tailscale serve --bg --https="$ACC_HTTPS_PORT" --set-path "$WORKER_HANDOFF_PATH" "$WORKER_HANDOFF_TARGET"
tailscale serve --bg --https="$ACC_HTTPS_PORT" --set-path "$WORKER_HOLD_PATH" "$WORKER_HOLD_TARGET"
tailscale serve --bg --https="$ACC_HTTPS_PORT" --set-path "$WORKER_TOKEN_PATH" "$WORKER_TOKEN_TARGET"

tailscale serve status --json > "$SNAP_DIR/serve-after.json"
```

- Every `*_TARGET` must be a loopback or Hub-internal address from the env file. None may be a public address. The worker targets must bind to loopback only (checked by `check.sh`).
- Do not add a root `/` handler to the 443 port, and do not run any command that names port 443.
- Funnel must stay off. `tailscale funnel status` must not show an active funnel.

## 5. Live-only Hub settings

The following are live-only on the Hub and are not in the repository: `site_config` `host_name`, the nginx `/socket.io` Host header, `webserver_host`, and `socketio_port`. They are changed only if the change record says so. Each change:

1. Record the old value from the snapshot in step 1.
2. Make the change and restart only the services that read it (`backend`, `websocket`, `frontend`, as in `deploy/create-site.sh`).
3. Re-run the after-check (step 6) and keep the diff against the snapshot.

**Open:** the W1 change set does not decide these values. The owner decides them in the change record.

**Client IP header (required before the after-check):** Frappe's auth code trusts the **first** `X-Forwarded-For` value. So every nginx `location` that proxies to Frappe must overwrite the header with the connecting address, and must not append to it:
- Required: `proxy_set_header X-Forwarded-For $remote_addr;`
- Forbidden: `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`. It keeps any value the client sent in front, so a client can forge the first entry.

Check it against the snapshot, read-only:
1. Dump the live frontend config and lock it down: `"${FRAPPE_COMPOSE[@]}" exec -T frontend cat /etc/nginx/conf.d/default.conf > "$SNAP_DIR/nginx-live.conf"` then `chmod 600 "$SNAP_DIR/nginx-live.conf"`.
2. Diff it against `nginx-default.before.conf` from step 1. If the live file still appends (`$proxy_add_x_forwarded_for`), change the line to the required form, record the old line from the snapshot, restart `frontend` only, and dump again.
3. Set `NGINX_LIVE_CONF_FILE` in the env file to the dump. `check.sh` then requires the overwrite line and no append line. This is a static necessary condition; the probe in section 6.2 is the runtime proof.

**Identity headers and client IP (open before the path is shared beyond acceptance):** Serve forwards tailnet identity headers, which are personal data. nginx must strip them before Frappe and must not log them. Per-client limits need trusted `real_ip` from the Serve hop only. Header names are **unverified**, and this runbook does not apply these settings. They are reviewed separately.

## 6. After-check

1. Add the serve-before file to the env file as `SERVE_BEFORE_JSON`, then run:
   ```bash
   bash deploy/hub-https/check.sh --phase after --env "$ENV_FILE" --out "$SNAP_DIR/check-after.json"
   ```
   The report covers listeners, service HTTP status, the certificate (days remaining and name only), Funnel off, the 443 handler matching the before snapshot (a missing `SERVE_BEFORE_JSON` fails), the same-origin paths, the socket.io handshake over HTTPS, the nginx `X-Forwarded-For` overwrite (from `NGINX_LIVE_CONF_FILE`), and the secure-context browser check (`secure-context.mjs`, which needs `npm install` in `deploy/hub-https/` first). In the before phase the origin-dependent checks report `skipped` because the ACC origin is not up yet.
2. Run the three owner-only probes and record each result in the env file as `pass` or `fail`, then re-run step 6.1:
   - **Off-tailnet:** from a device outside the tailnet, the ACC HTTPS origin must fail to connect.
   - **Unauthorised tailnet device:** from a tailnet device not in the ACL, the origin must be refused.
   - **Spoofed forwarding:** from a tailnet device that is allowed, send a request to a Frappe path that needs a session (so an unauthenticated response is expected) with a forged header, and check that the header is not trusted:
     ```bash
     curl -sS -o /dev/null -w '%{http_code}\n' -H "X-Forwarded-For: <forged-address>" "$ACC_HTTPS_ORIGIN/<session-required-path>"
     ```
     Use a forged address that is not this device's address and record it in the change record. The probe passes only if the status is the same as an unforged request, no session or identity is granted by the forged header, and the frontend access log for that request shows the connecting address and not the forged value.
   These are `OFF_TAILNET_RESULT`, `UNAUTH_TAILNET_RESULT` and `SPOOF_FORWARD_RESULT`.
3. Compare the reports:
   ```bash
   diff "$SNAP_DIR/check-before.json" "$SNAP_DIR/check-after.json"
   ```
   Expected differences: `phase`, `generated_at`, the new ACC handler count, and the browser check. Any change to the 443 handler, any new public listener, or any worker port on a non-loopback address is a failure. Roll back.
4. Plain-HTTP ports are **not** closed by this runbook. They stay until acceptance.

## 7. ROLLBACK

**Never run `tailscale serve reset`.** It removes every Serve handler on the machine, including T3 Code's HTTPS 443 route. Roll back only the handlers this runbook added.

1. Remove only the handlers this runbook added, one path at a time, then the port:
   ```bash
   tailscale serve --https="$ACC_HTTPS_PORT" --set-path / off
   tailscale serve --https="$ACC_HTTPS_PORT" --set-path "$AZURE_HAVEN_PATH" off
   tailscale serve --https="$ACC_HTTPS_PORT" --set-path "$WORKER_HANDOFF_PATH" off
   tailscale serve --https="$ACC_HTTPS_PORT" --set-path "$WORKER_HOLD_PATH" off
   tailscale serve --https="$ACC_HTTPS_PORT" --set-path "$WORKER_TOKEN_PATH" off
   tailscale serve --https="$ACC_HTTPS_PORT" off
   ```
   Then `tailscale serve status --json` must equal `serve-before.json` for every key except the removed ACC port.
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
   The ACC listener must be gone, and the 443 handler and plain-HTTP ports must match the before report.

Rollback is complete when the rollback report matches the before report, and the T3 Code 443 handler is unchanged.

## 8. Files in this directory

| File | Purpose |
| --- | --- |
| `RUNBOOK.md` | This document (owner-run). |
| `check.sh` | Read-only checks, `--phase before\|after`. Writes one JSON report. |
| `secure-context.mjs` | Headless Chromium check: `isSecureContext` and microphone `getUserMedia`. Prints booleans only. |
| `hub-https.env.example` | Placeholder-only env template. The real file lives outside the repository. |
| `package.json`, `test/` | Node tests for argument handling and `check.sh`. Run `node --test deploy/hub-https/test/hub-https.test.mjs` (no network). |
