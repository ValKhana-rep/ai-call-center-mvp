# Hub HTTPS through Tailscale Serve (D-01, W1)

> **Status: runbook only. Nothing here has been run.** The owner runs every step below with sudo and the Tailscale admin console. Agents do not run these steps. This change adds an HTTPS listener for the ACC paths on a separate port. It does not touch the T3 Code listener on 443, and it does not expose anything to the public internet.

## 0. What this changes and what it does not

- **Adds:** tailnet-only HTTPS handlers on one separate port (`ACC_HTTPS_PORT`) for the Preview Desk, the connected Azure Haven path, and same-origin proxy paths to the voice worker's loopback endpoints (handoff, which also carries the call-action route, and call-token).
  The worker handoff mount is `WORKER_HANDOFF_PATH=/acc-worker/handoff` with the target `http://127.0.0.1:PORT/handoff`. This one mount serves `/acc-worker/handoff/room-token` and `/acc-worker/handoff/call-action`. The website's call-token mount is `WORKER_TOKEN_PATH=/azure-haven/api/call-token` with the target `http://127.0.0.1:PORT/azure-haven/api/call-token`. Serve removes the mount path and then asks the target's own path, so the worker receives the full routes it knows.
  **Do not widen the handoff mount to `/acc-worker`.** The worker serves the staff routes and the website's call-token route on one listener, so a wider mount, or a worker target without its path, would open a second way to the call-token route and to every route added later. `check.sh` refuses both, so the preflight does too. The Desk's own setting stays `/acc-worker` (`ai_call_center_worker_path`): it adds `/handoff/...` itself.
- **Does not:** change the T3 Code HTTPS handler on 443; use Funnel; add port forwarding or public DNS; close the plain-HTTP tailnet ports (they stay until acceptance); rename the machine.
- **Port 443 is pinned.** It belongs to T3 Code. `check.sh` hard-codes it, `ACC_HTTPS_PORT` may never be 443, and no command in this runbook adds, changes or removes anything on 443. Rollback removes only the ACC mounts this runbook recorded.
- **Tailnet-wide settings:** MagicDNS and HTTPS certificates apply to every device on the tailnet, not just this change.

Config values come from an env file **outside the repository** (see `hub-https.env.example`). The env file is **never sourced**. Each value is read one key at a time with the same data-only parser that `check.sh` uses, and `check.sh --print-key` validates it before printing. Run these commands from the repository root.

## 0a. Preflight (run first, before any `tailscale serve` command)

```bash
export ENV_FILE="$HOME/acc-hub-https/hub-https.env"      # chmod 600, outside the repo
export SNAP_DIR="$HOME/acc-hub-https/snapshot"          # outside the repo
umask 077
PREFLIGHT_OK=1
mkdir -p -m 700 "$SNAP_DIR"
[ "$(stat -c %a "$SNAP_DIR")" = 700 ] || { echo "STOP: snapshot directory is not mode 700"; PREFLIGHT_OK=0; }
envget() { bash deploy/hub-https/check.sh --env "$ENV_FILE" --print-key "$1"; }
for k in HUB_TAILNET_NAME ACC_HTTPS_PORT ACC_HTTPS_ORIGIN SITE_NAME \
         PREVIEW_DESK_TARGET AZURE_HAVEN_PATH AZURE_HAVEN_TARGET \
         WORKER_HANDOFF_PATH WORKER_HANDOFF_TARGET \
         WORKER_TOKEN_PATH WORKER_TOKEN_TARGET; do
  if v="$(envget "$k")"; then printf -v "$k" '%s' "$v"; else echo "STOP: $k is missing or invalid (value not shown)"; PREFLIGHT_OK=0; fi
done
ACC_JOURNAL="$SNAP_DIR/acc-mounts-added.txt"
# The journal must take real bytes BEFORE any Serve change. The probe is one newline: the rollback skips blank lines,
# so the journal stays valid. Create the journal (mode 600), append the probe, flush, and check that the file grew by
# exactly one byte. The journal is appended to, never truncated.
probe_journal() {
  local before after
  touch "$ACC_JOURNAL" && chmod 600 "$ACC_JOURNAL" || return 1
  before="$(stat -c %s "$ACC_JOURNAL")" || return 1
  printf '\n' >> "$ACC_JOURNAL" || return 1
  sync "$ACC_JOURNAL" 2>/dev/null || sync
  after="$(stat -c %s "$ACC_JOURNAL")" || return 1
  [ $((after - before)) -eq 1 ]
}
if ! probe_journal 2>/dev/null; then
  echo "STOP: the journal did not take a probe write (path not shown)"; PREFLIGHT_OK=0
fi
[ "$PREFLIGHT_OK" = 1 ] || echo "STOP: PREFLIGHT_OK is 0. Run no tailscale serve command until it is 1."
```

Each `envget` call refuses a value that fails validation (the ACC port must be numeric, in range and not 443; mount paths must be valid; targets must be loopback). The output shows only the names of failing keys, never their values. **Nothing in sections 1 to 7 may run a Serve command until `PREFLIGHT_OK` is 1.**

The snapshot files hold live configuration, and `site_config.json` holds secrets. Keep `$SNAP_DIR` out of git and out of any shared folder. Never paste env values, certificate contents or `site_config.json` into a chat, issue or commit.

Mount helpers. Load this block into the shell after preflight. Its only external command is `tailscale serve`. Each helper validates the port and the path (and the target, for an add) before it runs anything, and each refuses 443:

```bash
acc_port_ok() { # the ACC port: numeric, in range, never 443 (the T3 Code listener)
  [[ "$ACC_HTTPS_PORT" =~ ^[1-9][0-9]{0,4}$ ]] && (( 10#$ACC_HTTPS_PORT <= 65535 && 10#$ACC_HTTPS_PORT != 443 ))
}
acc_path_ok() { # "/" (Preview Desk root) or /segment[/segment]*, no trailing slash, no empty or dot segments
  [[ "$1" == "/" ]] && return 0
  [[ "$1" =~ ^/[A-Za-z0-9._~-]+(/[A-Za-z0-9._~-]+)*$ ]] || return 1
  [[ "$1/" != *"/./"* && "$1/" != *"/../"* ]]
}
acc_target_ok() { # acc_target_ok <mount path> <target>: loopback only, bare or with exactly the worker route of the mount
  local route="" origin="${2%/}"
  if [[ "$1" == */handoff ]]; then route="/handoff"
  elif [[ "$1" == */azure-haven/api/call-token || "$2" == */azure-haven/api/call-token ]]; then route="/azure-haven/api/call-token"; fi
  if [[ -n "$route" ]]; then
    [[ "$2" == *"$route" ]] || return 1
    origin="${2%"$route"}"
  fi
  [[ "$origin" =~ ^http://(127\.0\.0\.1|localhost):([1-9][0-9]{0,4})$ ]] && (( 10#${BASH_REMATCH[2]} <= 65535 ))
}
acc_mount_state() { # prints present, absent or unknown for <path> on ACC_HTTPS_PORT (any hostname); prints no status text
  # The path is passed without its leading slash: Git Bash rewrites a slash-led environment value into a Windows path.
  tailscale serve status --json 2>/dev/null | ACC_P="$ACC_HTTPS_PORT" ACC_PATH="${1#/}" node -e '
    let s = "";
    process.stdin.on("data", (d) => (s += d)).on("end", () => {
      let out = "unknown";
      try {
        const web = JSON.parse(s).Web || {};
        const want = "/" + process.env.ACC_PATH;
        const hit = Object.keys(web).some((k) => k.endsWith(":" + process.env.ACC_P) && web[k].Handlers &&
          Object.prototype.hasOwnProperty.call(web[k].Handlers, want));
        out = hit ? "present" : "absent";
      } catch (e) {}
      process.stdout.write(out);
    });'
}
acc_add_mount() { # acc_add_mount <path> <target>: validates first; records the path only after Serve accepted it
  [[ "$PREFLIGHT_OK" = 1 ]] || { echo "refused: preflight did not pass" >&2; return 1; }
  acc_port_ok || { echo "refused: ACC_HTTPS_PORT is not a valid port other than 443" >&2; return 1; }
  acc_path_ok "$1" || { echo "refused: mount path is invalid (value not shown)" >&2; return 1; }
  acc_target_ok "$1" "$2" || { echo "refused: target is not a loopback address, or its path does not fit the mount (value not shown)" >&2; return 1; }
  tailscale serve --bg --https="$ACC_HTTPS_PORT" --set-path "$1" "$2" || return 1
  # Serve accepted the mount. If the journal append fails, undo this exact mount at once; if the undo fails too, stop.
  if ! printf '%s\n' "$1" >> "$ACC_JOURNAL"; then
    echo "stop: the journal write failed after Serve accepted the mount; undoing that mount" >&2
    if tailscale serve --https="$ACC_HTTPS_PORT" --set-path "$1" off; then
      echo "undone: the mount was removed again and nothing is recorded; no further helper may run until the journal is fixed" >&2
      return 1
    fi
    echo "STOP: the undo also failed. Mount $(printf '%q' "$1") may still exist on port $(printf '%q' "$ACC_HTTPS_PORT") and is NOT in the journal. Run no further helper. Remove it by hand with: tailscale serve --https=$(printf '%q' "$ACC_HTTPS_PORT") --set-path $(printf '%q' "$1") off ; then compare with serve-before.json before continuing." >&2
    return 1
  fi
}
acc_remove_mounts() { # rolls back only the journal's paths that Serve still has on ACC_HTTPS_PORT; blank lines skipped
  [[ "$PREFLIGHT_OK" = 1 ]] || { echo "refused: preflight did not pass" >&2; return 1; }
  acc_port_ok || { echo "refused: ACC_HTTPS_PORT is not a valid port other than 443" >&2; return 1; }
  [[ -r "$ACC_JOURNAL" ]] || { echo "stop: the journal is missing; compare with serve-before.json instead" >&2; return 1; }
  local p state failed=0
  while IFS= read -r p || [[ -n "$p" ]]; do
    [[ -n "${p//[[:space:]]/}" ]] || continue
    acc_path_ok "$p" || { echo "stop: a journal line is not a valid path (value not shown)" >&2; return 1; }
    state="$(acc_mount_state "$p")"
    case "$state" in
      absent) echo "already absent: skipped" ;;
      present) tailscale serve --https="$ACC_HTTPS_PORT" --set-path "$p" off || failed=$((failed + 1)) ;;
      *) echo "stop: Serve status is unreadable; this pass removed nothing further" >&2; return 1 ;;
    esac
  done < "$ACC_JOURNAL"
  [[ "$failed" -eq 0 ]]
}
```

## 1. Before-snapshot (no change yet)

1. Freeze the baseline inputs, then run the read-only check on them and keep the report. Every later comparison uses these copies, never the owner's env file, because the change edits that file. The baseline env is the env file with `NGINX_LIVE_CONF_FILE` pointing at the pre-change nginx dump:
   One chain: each step runs only if the step before it succeeded. The capture writes the dump only when `nginx -T` exits 0 with output. If it fails, no dump, no baseline env and no report are written.
   ```bash
   bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/nginx-effective.before.conf" -- "${FRAPPE_COMPOSE[@]}" exec -T frontend nginx -T &&
     { grep -v '^NGINX_LIVE_CONF_FILE=' "$ENV_FILE"; printf 'NGINX_LIVE_CONF_FILE=%s\n' "$SNAP_DIR/nginx-effective.before.conf"; } > "$SNAP_DIR/hub-https.baseline.env" &&
     chmod 600 "$SNAP_DIR/hub-https.baseline.env" &&
     bash deploy/hub-https/check.sh --phase before --env "$SNAP_DIR/hub-https.baseline.env" --out "$SNAP_DIR/check-before.json"
   ```
   **Gate.** Continue only if the report shows: `acc_plan` ok; `listeners` ok (`socket_table_readable` true); `acc_https_listening` false; `acc_serve_handlers` ok with `acc_port_handlers` 0 and `foreground_on_acc_port` 0; `t3_443_unchanged` ok (the 443 handler exists). Stop on any other failure you did not expect. Sections 3a and later may not start until this gate passes.
2. Save the Serve config. This is the baseline for the 443 handler and for rollback:
   ```bash
   bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/serve-before.json" -- tailscale serve status --json
   bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/funnel-before.txt" -- tailscale funnel status || true
   ```
   The Serve capture is required: the later steps use it. Stop unless it prints `capture ok`. The Funnel capture is informational only (`check.sh` does not read it), so its line is separate and may fail without stopping.
3. Snapshot the live-only Hub settings and the frontend's nginx **source**. The frontend's entrypoint renders its nginx config from a template at every start, so the template is the source to snapshot and to change. The rendered file is only a result. Confirm the paths first, then snapshot:
   One chain. Every capture is written only on success (exit 0 and nonempty), so a failed read can never leave an empty snapshot for the rollback to restore.
   ```bash
   "${FRAPPE_COMPOSE[@]}" exec -T frontend ls /templates/nginx /etc/nginx/conf.d &&
     bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/site_config.before.json" -- "${FRAPPE_COMPOSE[@]}" exec -T backend cat "sites/${SITE_NAME}/site_config.json" &&
     bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/common_site_config.before.json" -- "${FRAPPE_COMPOSE[@]}" exec -T backend cat sites/common_site_config.json &&
     bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/nginx-template.before.conf" -- "${FRAPPE_COMPOSE[@]}" exec -T frontend cat /templates/nginx/frappe.conf.template &&
     bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/nginx-rendered.before.conf" -- "${FRAPPE_COMPOSE[@]}" exec -T frontend cat /etc/nginx/conf.d/frappe.conf &&
     chmod 600 "$SNAP_DIR"/*
   ```
   `FRAPPE_COMPOSE` is the array defined in `deploy/README.md` §3. Only a path may differ from these examples. Do not print these files.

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

## 3a. Header prerequisites (required before any application mount)

Frappe's auth code trusts the **first** `X-Forwarded-For` value, and Serve forwards tailnet identity headers, which are personal data. Every item below is required, in this order. Record the outcome of each in the change record. Record header **names** and yes/no results only, never header values.

**(a) Capture the installed Serve version's forwarded headers.** This uses a scratch mount that is removed again before (b) starts:
1. Record the output of `tailscale version` on the Hub. The path rules below were read in the Tailscale source of 1.80.0 and 1.106.8, which are the same there. With an older version, a newer one, or one you cannot tell, stop unless step 5 shows exactly the paths it names.
2. Start a header-echo listener bound to loopback on a free port. It returns, as plain text, the request header **names** and the request path it received, and never the values. Set `ECHO_TARGET=http://127.0.0.1:PORT` to its address.
3. Add two scratch mounts on the ACC port, one with a bare target and one whose target carries a path as the worker targets do. The helper records them in the journal:
   ```bash
   SCRATCH="/acc-probe-$(openssl rand -hex 4)"
   acc_add_mount "$SCRATCH" "$ECHO_TARGET" &&
     acc_add_mount "$SCRATCH-path" "$ECHO_TARGET/azure-haven/api/call-token"
   ```
4. Print the two values on the Hub with `echo "$ACC_HTTPS_ORIGIN" "$SCRATCH"` and set both variables in the shell of an allowed tailnet device. From that device, send one request with a synthetic header: `curl -sS -H "X-Acc-Probe: synthetic-$(openssl rand -hex 4)" "$ACC_HTTPS_ORIGIN$SCRATCH/probe"`. Then send `curl -sS "$ACC_HTTPS_ORIGIN$SCRATCH-path"` and the same with `/` and with `/x` added.
5. Read the echo. It shows which `Tailscale-User-*` names Serve forwarded, and the path it received. The first request must arrive as `/probe`. The other three must arrive as `/azure-haven/api/call-token`, `/azure-haven/api/call-token/` and `/azure-haven/api/call-token/x`, so only the exact path reaches the worker's route. Anything else: remove the scratch mounts and stop, because the worker mounts of section 4 would not work.
6. Remove the scratch mounts with the helper, then stop the listener: `acc_remove_mounts`. It removes only journal paths that Serve still has, so the scratch mounts go and nothing else is touched.

**(b) Patch the nginx template (the source), then recreate the frontend.** The frontend renders its nginx config from `/templates/nginx/frappe.conf.template` at each start. That template is built into the image. Editing the rendered file under `/etc/nginx/conf.d/` is lost on the next restart, so do not do it. Instead, mount an edited copy of the template over the source path, outside the repository:

1. Create the working copy from the snapshot, with mode 644 so the container can read it:
   ```bash
   mkdir -p -m 700 "$HOME/acc-hub-https/nginx" &&
     cp "$SNAP_DIR/nginx-template.before.conf" "$HOME/acc-hub-https/nginx/frappe.conf.template" &&
     chmod 644 "$HOME/acc-hub-https/nginx/frappe.conf.template"
   ```
2. Edit that working copy. In **every** `location` block that contains `proxy_pass`, the block must contain exactly these lines (replace any `$proxy_add_x_forwarded_for` line with the first one; keep every other line and every other `$` variable as the template has them):
   ```nginx
   proxy_set_header X-Forwarded-For $remote_addr;
   proxy_set_header Tailscale-User-Login "";
   proxy_set_header Tailscale-User-Name "";
   proxy_set_header Tailscale-User-Profile-Pic "";
   ```
   nginx replaces, and does not merge, an inherited `proxy_set_header` when a location sets its own, so a location that inherits the header is a failure.
3. Create the overlay file (outside the repository) that mounts the working copy over the source path:
   ```yaml
   services:
     frontend:
       volumes:
         - ${HOME}/acc-hub-https/nginx/frappe.conf.template:/templates/nginx/frappe.conf.template:ro
   ```
   Save it as `$HOME/acc-hub-https/compose.nginx-header.yaml`. Then record that the deployment requires it (the marker makes `refresh.sh` and `create-site.sh` refuse to run while the file is missing), add it to the compose file list for this runbook, and recreate the frontend:
   ```bash
   HDR_OVERLAY="$HOME/acc-hub-https/compose.nginx-header.yaml"
   HDR_REQUIRED="$HOME/acc-hub-https/header-overlay.required"
   umask 077
   # One chain. The marker is a hard prerequisite: write it, read it back, and only then recreate the frontend.
   # If the marker is not written or does not read back, nothing after it runs.
   printf 'required\n' > "$HDR_REQUIRED" &&
     [ "$(cat "$HDR_REQUIRED")" = required ] &&
     FRAPPE_COMPOSE+=(-f "$HDR_OVERLAY") &&
     "${FRAPPE_COMPOSE[@]}" up -d --no-deps frontend
   ```
   Do not run any Serve change (section 4) unless this chain ended with the frontend recreate succeeding.
   The recreate is needed once, because a plain restart does not add a mount. The frontend entrypoint then renders the mounted template.
4. Dump the effective config (read-only) and point `NGINX_LIVE_CONF_FILE` at it in the env file:
   ```bash
   bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/nginx-effective.conf" -- "${FRAPPE_COMPOSE[@]}" exec -T frontend nginx -T
   ```
   Point `NGINX_LIVE_CONF_FILE` at that file only after the capture prints `capture ok`. The file is written only when `nginx -T` exits 0 with output.
   If `check.sh` reports `identity_headers_logged` true, the offending line is in the logging include that the image builds in (`/etc/nginx/snippets/acc_logging.conf`). That is an image change, not a runbook change: stop and report it.

**Note (the deploy scripts honour the overlay).** `deploy/refresh.sh` and `deploy/create-site.sh` add `$HDR_OVERLAY` to every compose call whenever `$HOME/acc-hub-https/compose.nginx-header.yaml` exists, so a frontend recreate through either script keeps the header mount. Each prints one line naming the file (the name only, never a value). The apply step, `refresh.sh` and `create-site.sh` must run under the same operator `HOME`, because the marker and the overlay both live under `$HOME/acc-hub-https`. The Hub has one operator account, and this runbook relies on it.

**(c) Identity headers stay out of logs.** This is the same file as (b). No `log_format` or `access_log` may reference `$http_tailscale_*`, and `check.sh` checks it through the dump in (b)4.

**(d) Header gate (required before section 4).** Run the before-check again, now that the nginx source is patched and the scratch mount is gone:
```bash
bash deploy/hub-https/check.sh --phase before --env "$ENV_FILE" --out "$SNAP_DIR/check-header-gate.json"
grep -o '"proxy_locations":[0-9]*\|"proxy_locations_failing":[0-9]*\|"identity_headers_logged":[a-z]*' "$SNAP_DIR/check-header-gate.json"
```
Continue only if the output shows `proxy_locations` at least 1, `proxy_locations_failing` 0 and `identity_headers_logged` false. Those three values are the only ones printed. Record them, with the outcome of (a) and the owner's rate-limit statement below, in the change record.

**(e) Rate-limit statement.** The owner confirms, from the worker code, that the worker **applies its global rate cap whenever trusted per-client attribution is unavailable** (no trusted `X-Forwarded-For` from the Serve hop). Record the confirmation in the change record. Per-client limits use trusted `real_ip` from the Serve hop only.

## 4. Add the Serve handlers on the ACC port only

**Before any mutation**, re-run the before-check and require the section 1 gate again, plus the header gate in 3a(d). Stop unless `acc_plan` is ok, `acc_https_listening` is false, and `acc_serve_handlers` is ok with `acc_port_handlers` 0.

Each helper call adds one handler on `ACC_HTTPS_PORT`, validates it first, and records the path only after Serve accepts it. **Never use `reset`, and never run a port-wide `off`.**

```bash
# One && chain: the batch stops at the first failed step, so a pasted batch cannot run the next add. The header marker
# must read back as "required" (section 3a(b)) before any Serve change.
[ "$(cat "$HOME/acc-hub-https/header-overlay.required" 2>/dev/null)" = required ] &&
  acc_add_mount / "$PREVIEW_DESK_TARGET" &&                                 # Preview Desk at the root of the ACC port
  acc_add_mount "$AZURE_HAVEN_PATH" "$AZURE_HAVEN_TARGET" &&               # connected Azure Haven path
  acc_add_mount "$WORKER_HANDOFF_PATH" "$WORKER_HANDOFF_TARGET" &&         # same-origin proxy to the worker (no direct exposure)
  acc_add_mount "$WORKER_TOKEN_PATH" "$WORKER_TOKEN_TARGET" &&
  bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/serve-after.json" -- tailscale serve status --json
```

- If any `acc_add_mount` fails, stop and run `acc_remove_mounts` (section 7) for the mounts recorded so far.
- Every `*_TARGET` must be a loopback address from the env file (`http://127.0.0.1:PORT`). Only the two worker targets carry a path, each exactly its own route (section 0). None may be a public address. The worker targets must bind to loopback only (checked by `check.sh`).
- Do not add a root `/` handler on any port other than the ACC port, and do not run any command that names port 443.
- Funnel must stay off. `tailscale funnel status` must not show an active funnel.

## 5. Live-only Hub settings

The following are live-only on the Hub and are not in the repository: `site_config` `host_name`, the nginx `/socket.io` Host header, `webserver_host`, and `socketio_port`. They are changed only if the change record says so. Each change:

1. Record the old value from the snapshot in step 1.
2. Make the change and restart only the services that read it (`backend`, `websocket`, `frontend`, as in `deploy/create-site.sh`). For an nginx change, edit the template working copy from 3a(b), then `"${FRAPPE_COMPOSE[@]}" restart frontend`. Never edit the rendered file.
3. Re-run the after-check (step 6) and keep the diff against the snapshot.

**Open:** the W1 change set does not decide these values. The owner decides them in the change record.

## 6. After-check

1. Add the serve-before file to the env file as `SERVE_BEFORE_JSON`, then run:
   ```bash
   bash deploy/hub-https/check.sh --phase after --env "$ENV_FILE" --out "$SNAP_DIR/check-after.json"
   ```
   The report covers: listeners (socket table readable, the ACC port, plain ports, and a loopback-only listener for each worker target); the ACC plan; Serve status (a status that cannot be read or parsed fails the Serve, Funnel, 443 and ACC checks); Funnel off; the 443 handler, which must exist in both the before and after snapshots and match by full key, hostname included (a missing `SERVE_BEFORE_JSON` fails); the ACC port, which must carry HTTPS transport and exactly the env mount map, with no TCP forward and no foreground handler; the certificate (days remaining and name only); service HTTP status (code only, ordinal keys); the same-origin paths (each must return its configured status exactly; redirects, 401 and 403 never pass); the socket.io handshake over HTTPS; the nginx checks in 3a(b) and 3a(c); and the secure-context browser check.
2. **Secure-context check, both URLs.** `check.sh` runs `secure-context.mjs` for `SECURE_CONTEXT_DESK_URL` and for `SECURE_CONTEXT_WEBSITE_URL`. The two values must equal the planned routes exactly: the Desk URL is `ACC_HTTPS_ORIGIN` plus `/`, and the website URL is `ACC_HTTPS_ORIGIN` plus `AZURE_HAVEN_PATH`, with no trailing slash added. If either does not match, the browser does not start and the check fails. Each run requires a 2xx response and a final URL equal to the expected URL (a login redirect or a 404 fails), and only then checks `isSecureContext` and the microphone.
   **Prerequisites:** run `npm install` in `deploy/hub-https/`, then either `npx playwright-core install chromium` in that directory, or set `CHROMIUM_EXECUTABLE_PATH` in the environment to an existing Chromium binary. Without one of these, the browser check fails.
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
- **Both secure-context URLs pass** (`secure_context_browser` ok, with `desk` and `website` each `route_ok`, `isSecureContext` and `getUserMedia` true).
- **The public build is inert:** the public website build served at `SECURE_CONTEXT_WEBSITE_URL` contains no voice hooks. The owner greps the served assets for each hook identifier listed in the change record, and every count is 0.
- **The retained plain-HTTP ports expose no worker entry point:** from a tailnet device, each plain-HTTP port answers none of the worker mount paths with a worker response. Each request returns a connection refusal, a 404, or the plain-HTTP frontend's own page. The owner records the result per port and per worker path, not the URLs.
- Plain-HTTP ports are **not** closed by this runbook. They stay until acceptance.

## 7. ROLLBACK

**Never run `tailscale serve reset`, and never run a port-wide `off`** (a `--https=PORT off` without `--set-path` removes every handler on that port). The helper removes only the mounts this runbook recorded in `$SNAP_DIR/acc-mounts-added.txt`, and only where Serve still has them. Each path gets its own `--set-path` off command. The journal is never truncated.

Each block below is one `&&` chain. Paste a whole block at once. A block that fails stops inside the chain, and you then run no later block until the cause is fixed. Run the blocks in order.

**Block R1: remove the mounts, check Serve against the snapshot, restore the nginx source and the Hub settings, restart.**

```bash
acc_remove_mounts &&
  bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/serve-rollback.json" -- tailscale serve status --json &&
  cmp -s "$SNAP_DIR/serve-before.json" "$SNAP_DIR/serve-rollback.json" &&
  cp "$SNAP_DIR/nginx-template.before.conf" "$HOME/acc-hub-https/nginx/frappe.conf.template" &&
  "${FRAPPE_COMPOSE[@]}" cp "$SNAP_DIR/site_config.before.json" "backend:/home/frappe/frappe-bench/sites/${SITE_NAME}/site_config.json" &&
  "${FRAPPE_COMPOSE[@]}" cp "$SNAP_DIR/common_site_config.before.json" backend:/home/frappe/frappe-bench/sites/common_site_config.json &&
  "${FRAPPE_COMPOSE[@]}" restart backend websocket frontend
```

`cmp` prints nothing on a mismatch. If R1 stops right after the Serve capture, `serve-rollback.json` differs from `serve-before.json`: do not restore until that is resolved.

If `acc_remove_mounts` stops, or the journal is missing, the chain does not start. Do not guess. Compare `tailscale serve status --json` with `serve-before.json` and remove only ACC-port paths that are absent from the before snapshot, one `--set-path` off at a time. Then continue with R1 only when `serve-before.json` matches the live status.

The restored template is the image's own content, so the frontend renders the original config again. Keep the overlay mounted during R1, so the restore goes through the same source. The copies in R1 overwrite the current file with the snapshot even when the two are identical; that is harmless.

**Block R2: remove the header overlay (run only in a new shell).** Open a new shell before R2, so the `FRAPPE_COMPOSE` array of that shell no longer lists the overlay. Rebuild the array from `deploy/README.md` §3 without the overlay. Clear the marker first, then rename the overlay so no script discovers it, then recreate the frontend. Confirm the container paths with the `ls` in section 1 before R1.

```bash
rm -f "$HOME/acc-hub-https/header-overlay.required" &&
  { [ ! -e "$HOME/acc-hub-https/compose.nginx-header.yaml" ] || mv "$HOME/acc-hub-https/compose.nginx-header.yaml" "$HOME/acc-hub-https/compose.nginx-header.yaml.removed"; } &&
  "${FRAPPE_COMPOSE[@]}" up -d --no-deps --force-recreate frontend
```

**Block R3: fresh nginx dump, compare with the baseline, compare the reports.** The rollback env is the baseline env with only the nginx dump replaced, so the owner's post-change env file never reaches the rollback check. The two reports differ in `generated_at` on every run, so they are compared with `--compare`, which ignores only that field. The two nginx dumps are compared byte for byte with `--compare-dumps`.

```bash
bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/nginx-effective.rollback.conf" -- "${FRAPPE_COMPOSE[@]}" exec -T frontend nginx -T &&
  bash deploy/hub-https/check.sh --compare-dumps "$SNAP_DIR/nginx-effective.before.conf" "$SNAP_DIR/nginx-effective.rollback.conf" &&
  { grep -v '^NGINX_LIVE_CONF_FILE=' "$SNAP_DIR/hub-https.baseline.env"; printf 'NGINX_LIVE_CONF_FILE=%s\n' "$SNAP_DIR/nginx-effective.rollback.conf"; } > "$SNAP_DIR/hub-https.rollback.env" &&
  chmod 600 "$SNAP_DIR/hub-https.rollback.env" &&
  bash deploy/hub-https/check.sh --phase before --env "$SNAP_DIR/hub-https.rollback.env" --out "$SNAP_DIR/check-rollback.json" &&
  bash deploy/hub-https/check.sh --compare "$SNAP_DIR/check-before.json" "$SNAP_DIR/check-rollback.json"
```

- The dump compare runs first, right after the capture, so an unrelated failure in the report check can never skip it.
- The report compare prints `same` or `different`. `different` means the rollback report does not match the before report. Stop.
- The dump compare prints `same` or `differ`, then the two sha256 hashes. It never prints the dump contents. A missing or empty dump exits 2 (no verdict), which is a stop, not a pass.

**If the dump compare prints `differ`:** keep the rollback open and do not declare it complete. Before any recapture, preserve the first rollback dump under a separate name, and recapture only if that copy succeeded:

```bash
[ ! -e "$SNAP_DIR/nginx-effective.rollback.first.conf" ] &&
  cp -p "$SNAP_DIR/nginx-effective.rollback.conf" "$SNAP_DIR/nginx-effective.rollback.first.conf" &&
  bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/nginx-effective.rollback.conf" -- "${FRAPPE_COMPOSE[@]}" exec -T frontend nginx -T &&
  bash deploy/hub-https/check.sh --compare-dumps "$SNAP_DIR/nginx-effective.before.conf" "$SNAP_DIR/nginx-effective.rollback.conf"
```

Keep `nginx-effective.before.conf`, `nginx-effective.rollback.first.conf` and the baseline env, and do not delete or overwrite them. If the block stops and prints nothing, the first dump is already saved: its first line refuses a second copy. Recapture with the same invocation and environment (the same operator `HOME`, the same `FRAPPE_COMPOSE`, the same `SNAP_DIR`). When the recapture prints `same`, or when it fails or you need another one, run block R3 again from the top; the first dump is already safe. Only R3 also writes the rollback env and compares the reports. Inspect the protected dumps locally on the Hub, and never paste them into chat, an issue or a change record. If a recapture still prints `differ`, escalate the persistent mismatch to the owner. The byte-exact gate does not change: rollback is complete only when the dump compare prints `same`.

The ACC listener must be gone, the ACC port must have no Serve handler, and the 443 handler and plain-HTTP ports must match the before report.

Rollback is complete when the report compare prints `same`, the dump compare prints `same`, and the T3 Code 443 handler is unchanged.


## 8. Files in this directory

| File | Purpose |
| --- | --- |
| `RUNBOOK.md` | This document (owner-run). |
| `check.sh` | Read-only checks, `--phase before\|after`. Writes one JSON report. `--print-key NAME` validates and prints one config value. |
| `secure-context.mjs` | Headless Chromium check for one full URL: route (2xx, exact final URL), then `isSecureContext` and microphone `getUserMedia`. Prints booleans only. |
| `hub-https.env.example` | Placeholder-only env template. The real file lives outside the repository. |
| `package.json`, `test/` | Node tests for argument handling, the helpers in this runbook and `check.sh`. Run `node --test deploy/hub-https/test/hub-https.test.mjs` (no network). |
