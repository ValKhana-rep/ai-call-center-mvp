# Hub HTTPS through Tailscale Serve (D-01, W1)

> **Status: runbook only. Nothing here has been run.** The owner runs the root block of section 0c, as root, and the Tailscale admin console, and nothing else that touches Serve. The service account runs every other step and has no access to tailscaled. Agents do not run these steps.

## 0. What this changes and what it does not

- **Adds:** tailnet-only HTTPS handlers on one separate port (`ACC_HTTPS_PORT`) for the Preview Desk at `/`, and same-origin proxy paths to the voice worker's loopback endpoints (handoff, which also carries the call-action route, and call-token). The connected Azure Haven copy has no mount of its own: the `/` mount already reaches the frontend's nginx with the full path, which serves it at `AZURE_HAVEN_PATH`. A separate mount would be wrong, because Tailscale Serve strips the mount path before it proxies, so `/azure-haven/x` would reach nginx as `/x` and the website and its chat would break.
  The worker handoff mount is `WORKER_HANDOFF_PATH=/acc-worker/handoff` with the target `http://127.0.0.1:PORT/handoff`. This one mount serves `/acc-worker/handoff/room-token` and `/acc-worker/handoff/call-action`. The website's call-token mount is `WORKER_TOKEN_PATH=/azure-haven/api/call-token` with the target `http://127.0.0.1:PORT/azure-haven/api/call-token`. Serve removes the mount path and then asks the target's own path, so the worker receives the full routes it knows.
  **Do not widen the handoff mount to `/acc-worker`.** The worker serves the staff routes and the website's call-token route on one listener, so a wider mount, or a worker target without its path, would open a second way to the call-token route and to every route added later. `check.sh` refuses both, so the preflight does too. The Desk's own setting stays `/acc-worker` (`ai_call_center_worker_path`): it adds `/handoff/...` itself.
- **Does not:** change the T3 Code HTTPS handler on 443; use Funnel; add port forwarding or public DNS; close the plain-HTTP tailnet ports (they stay until acceptance); rename the machine.
- **Port 443 is pinned.** It belongs to T3 Code. `ACC_HTTPS_PORT` may never be 443, and the owner's root block and `check.sh` both refuse it. No command in this runbook adds, changes or removes anything on 443. Rollback (section 0c, `MODE=rollback`) removes only the three planned ACC mounts.
- **Guest calls stay off** after this runbook (`GUEST_TOKEN_ENABLED=false`, 0b(e)); switching them on is a separate owner approval.
- **Tailnet-wide settings:** MagicDNS and HTTPS certificates apply to every device on the tailnet, not just this change.

Scope: this runbook covers ONE stack, the Preview stack. The Demo stack is not covered and needs its own runbook.

Config values come from an env file **outside the repository** (see `hub-https.env.example`). The env file is **never sourced**. Each value is read one key at a time with the same data-only parser that `check.sh` uses, and `check.sh --print-key` validates it before printing. Run these commands from the repository root.

## 0a. Preflight (service account: reads the values for the owner's root block)

```bash
export ENV_FILE="$HOME/acc-hub-https/hub-https.env"      # chmod 600, outside the repo
export SNAP_DIR="$HOME/acc-hub-https/snapshot"          # outside the repo
umask 077
mkdir -p -m 700 "$SNAP_DIR"
[ "$(stat -c %a "$SNAP_DIR")" = 700 ] || echo "STOP: snapshot directory is not mode 700"
envget() { bash deploy/hub-https/check.sh --env "$ENV_FILE" --print-key "$1"; }
# Each value is validated by check.sh --print-key, set in this shell for the later service-account steps, and the
# first group is printed for the owner's root block. A value that is missing or invalid is not set; the chains of
# the later steps begin with a guard on the values they use, so they do not run.
for k in HUB_TAILNET_NAME ACC_HTTPS_PORT ACC_HTTPS_ORIGIN SITE_NAME PREVIEW_DESK_TARGET WORKER_HANDOFF_PATH WORKER_HANDOFF_TARGET WORKER_TOKEN_PATH WORKER_TOKEN_TARGET; do
  if v="$(envget "$k")" && [ -n "$v" ]; then printf -v "$k" '%s' "$v"; export "$k"; printf '%s=%s\n' "$k" "$v"; else echo "STOP: $k is missing or invalid (value not shown)"; fi
done
for k in AZURE_HAVEN_PATH NGINX_LIVE_CONF_FILE; do
  if v="$(envget "$k")" && [ -n "$v" ]; then printf -v "$k" '%s' "$v"; export "$k"; else echo "STOP: $k is missing or invalid (value not shown)"; fi
done
```

Each printed line is copied by hand into the top values of the root block (section 0c), and the block validates them again, with the same rules. The service account runs no `tailscale` command in this section or anywhere else in the runbook.

`ACC_HTTPS_ORIGIN` is `https://` plus `HUB_TAILNET_NAME` plus `:` plus `ACC_HTTPS_PORT`, and `check.sh` checks it that way. The owner's root block takes `HUB_NAME` (= `HUB_TAILNET_NAME`), `ACC_PORT` (= `ACC_HTTPS_PORT`) and the three worker and Desk values from these lines; `DESK_TARGET` is `PREVIEW_DESK_TARGET`, and the handoff and token paths and targets are the `WORKER_*` values. `STATE` is a new root-only directory for the window (section 0c). Re-running this section harms nothing: it only prints values and creates `SNAP_DIR` if it is missing. In a new shell, run this section again before any step that uses these variables.

## 0b. Prerequisites (read before section 1)

**(a) The frontend also publishes on loopback, in the stack's own file lists.** Serve proxies only to loopback targets. A stack whose frontend is published only on the tailnet address cannot be reached by Serve. Add a second, loopback publish in an override file outside the repository, `$HOME/acc-hub-https/compose.loopback-publish.yaml`, with a free loopback port in place of the placeholder:

```yaml
services:
  frontend:
    ports:
      - "127.0.0.1:<free loopback port>:8080"
```

The file must be in two lists, both outside the repository: the stack's own wrapper (`dc.sh` of this stack, which holds its file list permanently; `deploy/README.md` section 14 describes it), and `FRAPPE_COMPOSE` (see (c)). A recreate through the wrapper uses the wrapper's list, not the operator shell's array: the owner's `dc.sh up` commands, and any script run with this wrapper (`flow-cutover.sh` takes it through `--dc`). A file that is only in the array is dropped by such a recreate, and Serve then loses its target.

Compose applies `ports` lists in `-f` order, and a file with `ports: !override` replaces the list built from the files before it. So the rule is: no file after the loopback file may set a `ports` entry for the frontend (the header overlay of 3a(b) sets none, so the scripts may add it after the wrapper's list).

Add the file to the wrapper and to `FRAPPE_COMPOSE`, then recreate only the frontend through the wrapper with the overlay arguments of item (h) (build `FRAPPE_COMPOSE` as in (c) first), `<dc.sh> "${HDR_ARGS[@]}" up -d --no-deps --force-recreate frontend`, and run DUMP of item (h); there is no GATE at this step, because the template is not patched yet. The recreate interrupts the site for a short time. Then check, in this order:

1. The rendered config through the wrapper has the loopback entry and nothing else for the frontend: `<dc.sh> config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["frontend"]["ports"])'`. Before section 9 the tailnet publish is also listed, so expect two entries.
2. The running container publishes the loopback address: `<dc.sh> port frontend 8080` prints a line that starts with `127.0.0.1:`.
3. `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:<free loopback port>/login` prints `200`.

**(b) Who runs the steps.** The service account needs no access to tailscaled. Every command that talks to tailscaled is in the owner's root block (section 0c), which the owner runs as root and whose output the owner copies back. Every other step runs as the service account, the account that owns the rootless Docker and `$HOME/acc-hub-https`. Check that shell first, with `XDG_RUNTIME_DIR` set: `docker info --format '{{.SecurityOptions}}'` names `rootless`.

**(c) `FRAPPE_COMPOSE` is the running stack's own list.** Do not copy the list in `deploy/README.md` section 3. Read the project, the environment file and the file list of the running stack from its labels, using the frontend container's name:

```bash
docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.project.environment_file"}} {{index .Config.Labels "com.docker.compose.project.config_files"}}' <frontend container>
```

Build `FRAPPE_COMPOSE` from that output: `docker compose -p <project> --env-file <environment file>`, then one `-f` per comma-separated file of the third field, in the same order. The labels show what the last recreate used: the loopback file of (a) appears once (a) has been recreated through the wrapper, and the header overlay of 3a(b) appears once the frontend was recreated with it. Add the loopback file yourself when the labels do not list it yet. **Leave the header overlay out of the array**: a recreate adds it from `HDR_ARGS` (item (h)), so a `-f` pair for it in the array would be given twice. If the labels list it, remove that pair from the array:

```bash
without_file() { # without_file <path>: FRAPPE_COMPOSE minus the pair "-f <path>", in NO_FILE
  local f="$1" i=0
  NO_FILE=()
  while [ "$i" -lt "${#FRAPPE_COMPOSE[@]}" ]; do
    if [ "${FRAPPE_COMPOSE[$i]}" = -f ] && [ "${FRAPPE_COMPOSE[$((i + 1))]:-}" = "$f" ]; then i=$((i + 2)); continue; fi
    NO_FILE+=("${FRAPPE_COMPOSE[$i]}"); i=$((i + 1))
  done
}
without_file "$HOME/acc-hub-https/compose.nginx-header.yaml" && FRAPPE_COMPOSE=("${NO_FILE[@]}")
```

Check the array with `"${FRAPPE_COMPOSE[@]}" config --services`, which must list `backend` and `frontend`.

**(d) Node and Chromium.** Node 22 or newer (`deploy/hub-https/package.json`). `npm install` in `deploy/hub-https/` needs network access. Then either `npx playwright-core install chromium` there, or set `CHROMIUM_EXECUTABLE_PATH` to an existing Chrome for Testing binary. `secure-context.mjs` sets no sandbox option, so the playwright-core default applies (its `chromiumSandbox` option is off), and Chromium starts with its sandbox disabled. That is what lets it start on a host that forbids user namespaces. No code change was needed for that.

**(e) The worker must listen before the before-gate.** `check.sh --phase before` (section 1) requires a listener on each worker target's port, on loopback only (`listeners`: `worker_N_listening` and `worker_N_loopback_only`). So the worker's stack must already run, with `HANDOFF_ENDPOINT_ENABLED=true` in the worker's `--env-file` and **`GUEST_TOKEN_ENABLED=false` for this step** (with `GUEST_TOKEN_ENABLED=true` the worker refuses to start without the endpoint). Start it with `up -d` when no call is running (`deploy/README.md` section 12).

**(f) The handoff port is not a used port.** `RECEPTIONIST_HANDOFF_PORT` and the port in `WORKER_HANDOFF_TARGET` and `WORKER_TOKEN_TARGET` must not be the chat sidecar's port (`WREN_DEMO_PORT`, default `8787`) nor any other port in use. Check with `ss -ltn` before you choose it.

**(g) `socketio_port` follows the port the Desk is opened on.** If the Desk is opened on the ACC port, the site's `socketio_port` must be the ACC port too. The command and its effects are in section 5, after section 4; do not run it here.

**(h) The header overlay argument, the dump (DUMP) and the header gate (GATE).** Three parts. Every chain below that recreates or restarts the frontend starts with `[ "$HDR_OK" = 1 ] &&` (section 3a(b) sets `HDR_OK` itself, in its own chain). So run the HDR part once in each new shell before any other part.

*HDR part, overlay argument.* Every recreate passes the overlay as `deploy/README.md` section 16 does: `HDR_ARGS` is set from the overlay file, and when the deployment requires the overlay but the file is missing, `HDR_OK` stays 0 and nothing runs.

```bash
HDR_OVERLAY="$HOME/acc-hub-https/compose.nginx-header.yaml"
HDR_REQUIRED="$HOME/acc-hub-https/header-overlay.required"
HDR_OK=0; HDR_ARGS=()
if [ -f "$HDR_OVERLAY" ]; then HDR_ARGS=(-f "$HDR_OVERLAY"); HDR_OK=1
elif [ -e "$HDR_REQUIRED" ]; then echo "STOP: $HDR_OVERLAY is required but missing; nothing was changed" >&2
else HDR_OK=1; fi
```

*DUMP part.* Needed after **every** recreate or restart of the frontend, whatever the template: it takes a fresh nginx dump into the file that `NGINX_LIVE_CONF_FILE` names (section 0a). Section 6 and the section 9 steps read that dump. The first line removes the dump of an earlier run, so a skipped or failed capture leaves none.

```bash
rm -f "$NGINX_LIVE_CONF_FILE" &&
  [ "$HDR_OK" = 1 ] &&
  bash deploy/hub-https/check.sh --capture-dump "$NGINX_LIVE_CONF_FILE" -- "${FRAPPE_COMPOSE[@]}" "${HDR_ARGS[@]}" exec -T frontend nginx -T
```

*GATE part.* Needed only while the **patched** template with the overlay is in use: section 3a(d), section 4 step 1, section 5, section 6 step 1, section 9 steps 2, 3 and 5, and section 9 step 6 for its steps (5), (3) and (2), where GATE is run but is no condition for `MODE=rollback`. It is **not** needed at 0b(a), in R1 or in R2: there the image's own template is in place, and the gate must fail by design. GATE runs after DUMP. It reads only the `nginx_forwarded_for` values of a new report that this run writes, and ignores the exit code of `check.sh`, because other checks (listeners, for one) may fail without affecting it. It ends with one `STOP header-gate` line when `HDR_OK` is not 1, when the dump is missing or older than the start of the running frontend container, when a value is missing, when `proxy_locations` is 0, when `proxy_locations_failing` is not 0, or when identity headers are logged. Paste the whole GATE part; it runs `header_gate` at its end.

```bash
header_gate() (
  [ "${HDR_OK:-0}" = 1 ] || { echo "STOP header-gate HDR_OK is not 1 (run the HDR part of 0b(h))"; exit 1; }
  cid="$("${FRAPPE_COMPOSE[@]}" ps -q frontend 2>/dev/null)"
  started="$(docker inspect --format '{{.State.StartedAt}}' "$cid" 2>/dev/null)" && since="$(date -d "$started" +%s 2>/dev/null)" && [ -n "$started" ] || { echo "STOP header-gate the frontend start time cannot be read"; exit 1; }
  dumped="$(stat -c %Y "$NGINX_LIVE_CONF_FILE" 2>/dev/null)" && [ "$dumped" -ge "$since" ] || { echo "STOP header-gate the dump is not newer than the running frontend (run DUMP again)"; exit 1; }
  report="$(mktemp "$SNAP_DIR/check-header-gate.XXXXXX")" || { echo "STOP header-gate no new report file"; exit 1; }
  bash deploy/hub-https/check.sh --phase before --env "$ENV_FILE" --out "$report" >/dev/null 2>&1
  nginx="$(grep -o '"nginx_forwarded_for":{[^}]*}' "$report" 2>/dev/null)"
  locs="$(printf '%s' "$nginx" | grep -o '"proxy_locations":[0-9]*' | cut -d: -f2)"
  failing="$(printf '%s' "$nginx" | grep -o '"proxy_locations_failing":[0-9]*' | cut -d: -f2)"
  logged="$(printf '%s' "$nginx" | grep -o '"identity_headers_logged":[a-z]*' | cut -d: -f2)"
  if [ -z "$locs" ] || [ -z "$failing" ] || [ -z "$logged" ]; then echo "STOP header-gate the nginx values are missing from the report"; exit 1; fi
  if [ "$locs" -lt 1 ]; then echo "STOP header-gate proxy_locations is 0"; exit 1; fi
  if [ "$failing" != 0 ]; then echo "STOP header-gate proxy_locations_failing is not 0"; exit 1; fi
  if [ "$logged" != false ]; then echo "STOP header-gate identity headers are logged"; exit 1; fi
  echo "PASS header-gate proxy_locations=$locs proxy_locations_failing=$failing identity_headers_logged=$logged"
)
header_gate
```

The gate passes only with `PASS header-gate` as its last line. Record that line, as 3a(d) requires. Every new run writes a new report named `check-header-gate.` plus six random characters in `SNAP_DIR`, so an old report is never read.

## 0c. The owner's root block (the only place with tailscale commands)

The service account needs no access to tailscaled; every command that talks to it is in the owner's root blocks. The owner pastes this one block into a root shell, once per MODE, and copies back only its PASS, FAIL and STOP lines. Each step of this runbook is marked **owner, root** or **service account**.

The block runs no file from a checkout and reads no file the service account can write. It keeps its state in the root-only directory `STATE`, one directory per window. Each tailscale call has the limit `TS_TIMEOUT` (60 seconds); a call that does not finish counts as failed. Do not interrupt the block. On a terminal, Ctrl-C can be swallowed while a call runs: the run may then go on to its end (also to `PASS apply-proved`), or end with `STOP add-failed`. Only the last line counts, so wait for it. Ctrl-\ does not stop the running call either: the block undoes what it tried after that call ends and prints its last line. Each call ends after `TS_TIMEOUT` at the latest.

**Undo.** Before each add, the block records the path and its target. When a run stops after its first add, it removes each recorded path that the live config shows with its own target (or, when the status cannot be read, tries to remove each recorded path), then compares the whole Serve config with the snapshot. Nothing else is removed: not 443, not a path the block did not add, not a mount with another target. The last line of the output is then one of:
- `PASS undone` and then the cause, for example `STOP add-failed`. The whole config equals the snapshot again.
- `STOP mounts-may-remain`. The block could not show that the config equals the snapshot.

**Recovery, by the last line:**
- `STOP` with a cause, after `PASS undone`: fix the cause, then paste the same `MODE` again with the same `STATE`. The snapshot is still valid.
- `STOP mounts-may-remain`: paste `MODE=rollback` (after a trial, `MODE=trial-off`) with the same `STATE`. Gate: its `PASS rollback-proved` (or `PASS trial-off-proved`). Only then go on.
- `STOP config-changed-since-snapshot` or `STOP config-changed-outside-acc` (the config differs from the snapshot outside the ACC port): the same `STATE` cannot work any more. The owner decides what changed. Then take a new snapshot with a new `STATE`.
- `STOP acc-port-not-snapshot`: nothing was read from Serve and nothing changed. `ACC_PORT` is not the port of the snapshot in `STATE`, or `STATE` holds no readable saved port. Paste the same `MODE` again with the port and the `STATE` of this window's snapshot. A `STATE` without a readable saved port cannot be used: the owner decides.
- `STOP unexpected-acc-mount`: nothing was removed. The owner decides what the foreign entry on the ACC port is.
- `STOP interrupted` or `STOP status-unreadable` in `MODE=rollback` or `MODE=trial-off`: nothing is wrong with the mounts that the block would remove; paste the same `MODE` again with the same `STATE`.
- `STOP acc-port-not-empty` (something is left on the ACC port, and nothing else differs): after `FAIL off-failed`, paste the same `MODE` again first, because a removal can fail on a timeout and the proof is what counts. Only a leftover that is not one of the planned mounts is for the owner by hand, as a change record entry; the owner then runs `MODE=verify` or `MODE=rollback` again.
- A snapshot that stops leaves no `STATE` behind, so it can be run again with the same `STATE` after the cause is fixed, unless it was interrupted: that can leave `STATE` behind, which later modes refuse, and a repeat gives `STOP state-exists`. If no mount was ever added in this window, take the snapshot again with a new `STATE`.

Order of the modes in one window: `snapshot` (section 1), `trial` and `trial-off` (3a(a)), `apply` (section 4), `verify` (section 6), and `rollback` (section 7). `snapshot` refuses an existing `STATE`, so a new window needs a new `STATE` value. After a FAIL or STOP line, use the recovery rules above before the next step.

```bash
# OWNER ROOT BLOCK. Paste the whole block into a ROOT shell, after you set the values at the top.
# It runs no file from a checkout and reads no file that the service account can write. Its programs are
# inside this block, and its one interpreter is /usr/bin/python3 -I. Its only writes are under STATE. Its output is
# PASS, FAIL and STOP lines with a fixed short name, and nothing else: no host name, address, target or config content.
#   MODE=snapshot  save the Serve config and ACC_PORT to STATE and check that the ACC port is free (run once per window)
#   MODE=trial     add two scratch mounts for the header trial (3a(a)); MODE=trial-off removes them again
#   MODE=apply     add the three planned mounts, then prove the result (needs snapshot)
#   MODE=verify    read only: the planned mounts are there and nothing else changed (needs snapshot)
#   MODE=rollback  remove the planned mounts that exist, then prove the whole config equals the snapshot
# Every mode needs ACC_PORT, HUB_NAME and STATE. trial and trial-off need SCRATCH and ECHO_TARGET. apply, verify and
# rollback need DESK_TARGET, HANDOFF_PATH, HANDOFF_TARGET, TOKEN_PATH and TOKEN_TARGET. The other values may stay
# CHANGE_ME in a mode that does not use them. Values come from the print-key output (section 0a), copied by hand.
# The block prints none of these values (section 0a prints them for copying). TS_TIMEOUT is the limit in seconds for each tailscale call.
(
umask 077
MODE=snapshot
STATE=/root/acc-serve-CHANGE_ME
ACC_PORT=CHANGE_ME
HUB_NAME=CHANGE_ME
DESK_TARGET=CHANGE_ME
HANDOFF_PATH=CHANGE_ME
HANDOFF_TARGET=CHANGE_ME
TOKEN_PATH=CHANGE_ME
TOKEN_TARGET=CHANGE_ME
ECHO_TARGET=CHANGE_ME
SCRATCH=CHANGE_ME
TS_TIMEOUT=60

pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; }
CAUSE=""
stop() { CAUSE="$1"; exit 1; }
DONE=0; SNAP_CREATED=0; SNAP_DONE=0; UNDO_OK=0
ATT_P=(); ATT_T=() # every path this run tried to add, with its target, recorded before the add
on_signal() { CAUSE="${CAUSE:-interrupted}"; exit 1; }
finish() { # the one exit path: undo what this run tried to add, then the last line
  trap '' INT TERM HUP QUIT
  trap - EXIT
  [ "$DONE" = 1 ] && return 0
  if [ "${#ATT_P[@]}" -gt 0 ]; then
    undo_attempted
    if [ "$UNDO_OK" = 1 ]; then pass undone; else CAUSE=mounts-may-remain; fi
  fi
  if [ "$SNAP_CREATED" = 1 ] && [ "$SNAP_DONE" != 1 ]; then
    rm -f "$S/serve-before.json.tmp" "$S/serve-before.json.tmp.tmp" "$S/acc-port" 2>/dev/null
    rmdir "$S" 2>/dev/null
  fi
  [ -n "$CAUSE" ] && printf 'STOP %s\n' "$CAUSE"
  return 0
}
trap on_signal INT TERM HUP QUIT
trap '' TSTP
trap finish EXIT
[ "$(id -u)" = 0 ] || stop not-root
case "$MODE" in snapshot|trial|trial-off|apply|verify|rollback) ;; *) stop mode-unknown ;; esac

# ---- the values: strict; the same rules as the print-key output of section 0a, and the Serve plan
valid_port() { [[ "$1" =~ ^[1-9][0-9]{0,4}$ ]] && (( 10#$1 <= 65535 && 10#$1 != 443 )); }
valid_origin() { [[ "$1" =~ ^http://(127\.0\.0\.1|localhost):([1-9][0-9]{0,4})$ ]] && (( 10#${BASH_REMATCH[2]} <= 65535 )); }
valid_path() { [[ "$1" =~ ^/[A-Za-z0-9._~-]+(/[A-Za-z0-9._~-]+)*$ ]] && [[ "$1/" != *"/./"* && "$1/" != *"/../"* ]]; }
valid_hub() { [[ "$1" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$ ]]; }
valid_scratch() { [[ "$1" =~ ^/acc-probe-[a-z0-9]{4,16}$ ]]; }
valid_handoff_target() { local o="${1%/handoff}"; [[ "$1" == "$o/handoff" ]] && valid_origin "$o"; }
valid_token_target() { local o="${1%/azure-haven/api/call-token}"; [[ "$1" == "$o/azure-haven/api/call-token" ]] && valid_origin "$o"; }
state_parent_ok() { # the parent of STATE: an existing directory owned by root, not writable by group or others
  local parent owner mode
  parent="$(dirname "$STATE")"
  [ -d "$parent" ] || return 1
  read -r owner mode <<< "$(stat -c '%u %a' "$parent")" || return 1
  [ "$owner" = 0 ] && (( (8#$mode & 022) == 0 ))
}
valid_port "$ACC_PORT" || stop value-acc-port
valid_hub "$HUB_NAME" || stop value-hub-name
case "$STATE" in *CHANGE_ME*) stop value-state-path ;; /*) ;; *) stop value-state-path ;; esac
state_parent_ok || stop value-state-parent
case "$MODE" in
  snapshot) ;;
  trial|trial-off)
    valid_scratch "$SCRATCH" || stop value-scratch
    valid_origin "$ECHO_TARGET" || stop value-echo-target ;;
  apply|verify|rollback)
    valid_origin "$DESK_TARGET" || stop value-desk-target
    valid_path "$HANDOFF_PATH" && [[ "$HANDOFF_PATH" == */handoff ]] || stop value-handoff-path
    valid_handoff_target "$HANDOFF_TARGET" || stop value-handoff-target
    valid_path "$TOKEN_PATH" && [[ "$TOKEN_PATH" != / ]] || stop value-token-path
    valid_token_target "$TOKEN_TARGET" || stop value-token-target
    [[ "$HANDOFF_PATH" != "$TOKEN_PATH" ]] || stop value-paths-distinct ;;
esac

S="$STATE"
PY_TOOL="$(cat <<'PY_END'
import json, sys
def load(path):
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict):
        raise ValueError("not an object")
    return doc
def on_port(key, port):
    return str(key).rsplit(":", 1)[-1] == port
def sessions(doc):
    out = [doc]
    for group in ("Foreground", "Services"):
        for sess in (doc.get(group) or {}).values():
            if isinstance(sess, dict):
                out.append(sess)
    return out
def funnel_on(doc):
    for sess in sessions(doc):
        for value in (sess.get("AllowFunnel") or {}).values():
            if value:
                return True
    return False
def port_used(doc, port):
    for sess in sessions(doc):
        if any(on_port(k, port) for k in (sess.get("Web") or {})):
            return True
        if port in (sess.get("TCP") or {}):
            return True
        if any(on_port(k, port) for k in (sess.get("AllowFunnel") or {})):
            return True
    return False
def t3_present(doc, hub):
    web = doc.get("Web") or {}
    return bool((web.get(hub + ":443") or {}).get("Handlers")) and "443" in (doc.get("TCP") or {})
def strip(doc, port):
    out = {}
    for key, value in doc.items():
        if key in ("Web", "AllowFunnel"):
            out[key] = {k: v for k, v in (value or {}).items() if not on_port(k, port)}
        elif key == "TCP":
            out[key] = {k: v for k, v in (value or {}).items() if k != port}
        elif key in ("Foreground", "Services"):
            done = {}
            for name, sess in (value or {}).items():
                if isinstance(sess, dict):
                    sess = dict(sess)
                    if "Web" in sess:
                        sess["Web"] = {k: v for k, v in (sess["Web"] or {}).items() if not on_port(k, port)}
                    if "TCP" in sess:
                        sess["TCP"] = {k: v for k, v in (sess["TCP"] or {}).items() if k != port}
                    if "AllowFunnel" in sess:
                        sess["AllowFunnel"] = {k: v for k, v in (sess["AllowFunnel"] or {}).items() if not on_port(k, port)}
                done[name] = sess
            out[key] = done
        else:
            out[key] = value
    return out
def norm(value):
    if isinstance(value, dict):
        out = {}
        for k, x in value.items():
            x = norm(x)
            if x != {}:
                out[k] = x
        return out
    return value
cmd, args = sys.argv[1], sys.argv[2:]
try:
    if cmd == "free":
        doc = load(args[0]); port, hub = args[1], args[2]
        if funnel_on(doc):
            print("funnel-on"); sys.exit(1)
        if not t3_present(doc, hub):
            print("443-missing"); sys.exit(1)
        if port_used(doc, port):
            print("acc-port-in-use"); sys.exit(1)
        for sess in sessions(doc)[1:]:
            if any(on_port(k, "443") for k in (sess.get("Web") or {})) or "443" in (sess.get("TCP") or {}):
                print("443-in-foreground"); sys.exit(1)
    elif cmd == "same":
        before, now, port = load(args[0]), load(args[1]), args[2]
        if strip(before, port) != strip(now, port):
            print("config-changed-outside-acc"); sys.exit(1)
    elif cmd == "whole":
        before, now, port = load(args[0]), load(args[1]), args[2]
        if norm(before) == norm(now):
            sys.exit(0)
        if norm(strip(before, port)) == norm(strip(now, port)):
            print("acc-port-not-empty"); sys.exit(1)
        print("config-changed-outside-acc"); sys.exit(1)
    elif cmd == "ours":
        doc, port, hub, path, target = load(args[0]), args[1], args[2], args[3], args[4]
        handler = (((doc.get("Web") or {}).get(hub + ":" + port) or {}).get("Handlers") or {}).get(path)
        sys.exit(0 if handler and handler.get("Proxy") == target else 1)
    elif cmd == "planned":
        doc, port, hub = load(args[0]), args[1], args[2]
        want = json.loads(args[3])
        if funnel_on(doc) or not t3_present(doc, hub):
            print("acc-mounts-differ"); sys.exit(1)
        web = doc.get("Web") or {}
        keys = [k for k in web if on_port(k, port)]
        if want:
            if keys != [hub + ":" + port]:
                print("acc-mounts-differ"); sys.exit(1)
            handlers = (web[keys[0]] or {}).get("Handlers") or {}
            got = {p: (v or {}).get("Proxy") for p, v in handlers.items()}
            if got != want or (doc.get("TCP") or {}).get(port) != {"HTTPS": True}:
                print("acc-mounts-differ"); sys.exit(1)
        else:
            if keys or port in (doc.get("TCP") or {}):
                print("acc-mounts-differ"); sys.exit(1)
        for sess in sessions(doc)[1:]:
            if port_used(sess, port):
                print("acc-mounts-differ"); sys.exit(1)
    elif cmd == "subset":
        doc, port, hub = load(args[0]), args[1], args[2]
        allowed = json.loads(args[3])
        web = doc.get("Web") or {}
        for k in [k for k in web if on_port(k, port)]:
            if k != hub + ":" + port:
                print("unexpected-acc-mount"); sys.exit(1)
            for p, v in ((web[k] or {}).get("Handlers") or {}).items():
                if p not in allowed or (v or {}).get("Proxy") != allowed[p]:
                    print("unexpected-acc-mount"); sys.exit(1)
        if any(on_port(k, port) for k in (doc.get("AllowFunnel") or {})):
            print("unexpected-acc-mount"); sys.exit(1)
        for sess in sessions(doc)[1:]:
            if port_used(sess, port):
                print("unexpected-acc-mount"); sys.exit(1)
        if port in (doc.get("TCP") or {}) and (doc.get("TCP") or {}).get(port) != {"HTTPS": True}:
            print("unexpected-acc-mount"); sys.exit(1)
    elif cmd == "present":
        doc, port, hub = load(args[0]), args[1], args[2]
        paths = [p for p in ((doc.get("Web") or {}).get(hub + ":" + port) or {}).get("Handlers", {})]
        print(" ".join(paths))
except (OSError, ValueError, KeyError, TypeError):
    print("config-unparseable"); sys.exit(1)
PY_END
)"
py() { /usr/bin/python3 -I -c "$PY_TOOL" "$@"; }

status_to() { # status_to <file>: the live Serve config into <file>, root-only; returns 1 when it cannot be read
  local tmp="$1.tmp"
  { timeout "$TS_TIMEOUT" tailscale serve status --json > "$tmp" </dev/null; } 2>/dev/null || { rm -f "$tmp" 2>/dev/null; return 1; }
  [ -s "$tmp" ] && chmod 600 "$tmp" && mv -f "$tmp" "$1" && return 0
  rm -f "$tmp" 2>/dev/null
  return 1
}
read_status() { status_to "$1" || stop status-unreadable; }
acc_listening() { # 0 when something listens on the ACC port (ss is read only)
  local listing
  listing="$(ss -H -ltn "sport = :$ACC_PORT")" || stop listing-unreadable
  [ -n "$listing" ]
}
add_mount() { timeout "$TS_TIMEOUT" tailscale serve --bg --https="$ACC_PORT" --set-path "$1" "$2" >/dev/null 2>&1 </dev/null; }
off_mount() { timeout "$TS_TIMEOUT" tailscale serve --https="$ACC_PORT" --set-path "$1" off >/dev/null 2>&1 </dev/null; }

PLAN_JSON="$(printf '{"/":"%s","%s":"%s","%s":"%s"}' "$DESK_TARGET" "$HANDOFF_PATH" "$HANDOFF_TARGET" "$TOKEN_PATH" "$TOKEN_TARGET")"
TRIAL_JSON="$(printf '{"%s":"%s","%s-path":"%s/azure-haven/api/call-token"}' "$SCRATCH" "$ECHO_TARGET" "$SCRATCH" "$ECHO_TARGET")"
PLANNED_PATHS=("/" "$HANDOFF_PATH" "$TOKEN_PATH")
PLANNED_TARGETS=("$DESK_TARGET" "$HANDOFF_TARGET" "$TOKEN_TARGET")
TRIAL_PATHS=("$SCRATCH" "$SCRATCH-path")
TRIAL_TARGETS=("$ECHO_TARGET" "$ECHO_TARGET/azure-haven/api/call-token")

undo_attempted() { # removes each attempted path that the live config shows with our target; then the whole-config proof
  local i now="$S/serve-undo.json"
  if status_to "$now" 2>/dev/null; then
    for i in "${!ATT_P[@]}"; do
      if py ours "$now" "$ACC_PORT" "$HUB_NAME" "${ATT_P[$i]}" "${ATT_T[$i]}" >/dev/null 2>&1; then
        off_mount "${ATT_P[$i]}" || fail off-failed
      fi
    done
  else
    for i in "${!ATT_P[@]}"; do
      off_mount "${ATT_P[$i]}" || fail off-failed
    done
  fi
  if status_to "$now" 2>/dev/null && py whole "$S/serve-before.json" "$now" "$ACC_PORT" >/dev/null 2>&1; then UNDO_OK=1; fi
}

# Every later mode works only on the port that the snapshot was taken for, checked before any tailscale call.
if [ "$MODE" != snapshot ]; then
  [ -f "$S/serve-before.json" ] || stop no-snapshot
  [ "$(cat "$S/acc-port" 2>/dev/null)" = "$ACC_PORT" ] || stop acc-port-not-snapshot
fi

case "$MODE" in
snapshot)
  [ ! -e "$S" ] || stop state-exists
  mkdir -m 700 "$S" || stop state-mkdir
  SNAP_CREATED=1
  read_status "$S/serve-before.json.tmp"
  tok="$(py free "$S/serve-before.json.tmp" "$ACC_PORT" "$HUB_NAME")" || stop "${tok:-free-failed}"
  acc_listening && stop acc-port-listening
  printf '%s\n' "$ACC_PORT" > "$S/acc-port" || stop state-write
  mv -f "$S/serve-before.json.tmp" "$S/serve-before.json" || stop state-write
  SNAP_DONE=1
  pass snapshot-saved
  ;;
trial|apply)
  read_status "$S/serve-now.json"
  tok="$(py free "$S/serve-now.json" "$ACC_PORT" "$HUB_NAME")" || stop "${tok:-free-failed}"
  py same "$S/serve-before.json" "$S/serve-now.json" "$ACC_PORT" >/dev/null || stop config-changed-since-snapshot
  acc_listening && stop acc-port-listening
  if [ "$MODE" = trial ]; then
    timeout "$TS_TIMEOUT" tailscale version > "$S/version.txt" 2>/dev/null </dev/null || stop version-unreadable
    PATHS=("${TRIAL_PATHS[@]}"); TARGETS=("${TRIAL_TARGETS[@]}"); WANT="$TRIAL_JSON"
  else
    PATHS=("${PLANNED_PATHS[@]}"); TARGETS=("${PLANNED_TARGETS[@]}"); WANT="$PLAN_JSON"
  fi
  i=0
  while [ "$i" -lt "${#PATHS[@]}" ]; do
    p="${PATHS[$i]}"; t="${TARGETS[$i]}"
    i=$((i + 1))
    ATT_P+=("$p"); ATT_T+=("$t")
    if add_mount "$p" "$t"; then pass "add-$i"; else fail add-failed; stop add-failed; fi
  done
  read_status "$S/serve-after.json"
  tok="$(py planned "$S/serve-after.json" "$ACC_PORT" "$HUB_NAME" "$WANT")" || { fail "${tok:-proof-failed}"; stop "${tok:-proof-failed}"; }
  tok="$(py same "$S/serve-before.json" "$S/serve-after.json" "$ACC_PORT")" || { fail "${tok:-proof-failed}"; stop "${tok:-proof-failed}"; }
  DONE=1
  if [ "$MODE" = trial ]; then pass trial-proved; else pass apply-proved; fi
  ;;
trial-off|rollback)
  read_status "$S/serve-now.json"
  if [ "$MODE" = trial-off ]; then ALLOWED="$TRIAL_JSON"; WANT_PATHS=("${TRIAL_PATHS[@]}"); else ALLOWED="$PLAN_JSON"; WANT_PATHS=("${PLANNED_PATHS[@]}"); fi
  tok="$(py subset "$S/serve-now.json" "$ACC_PORT" "$HUB_NAME" "$ALLOWED")" || stop "${tok:-unexpected-acc-mount}"
  present="$(py present "$S/serve-now.json" "$ACC_PORT" "$HUB_NAME")" || stop config-unparseable
  for p in "${WANT_PATHS[@]}"; do
    case " $present " in
      *" $p "*) if off_mount "$p"; then pass "off-$MODE"; else fail off-failed; fi ;;
    esac
  done
  read_status "$S/serve-after-off.json"
  tok="$(py whole "$S/serve-before.json" "$S/serve-after-off.json" "$ACC_PORT")" || stop "${tok:-config-unparseable}"
  pass "$MODE-proved"
  ;;
verify)
  read_status "$S/serve-now.json"
  tok="$(py planned "$S/serve-now.json" "$ACC_PORT" "$HUB_NAME" "$PLAN_JSON")" || stop "${tok:-acc-mounts-differ}"
  tok="$(py same "$S/serve-before.json" "$S/serve-now.json" "$ACC_PORT")" || stop "${tok:-config-changed-outside-acc}"
  pass verify-proved
  ;;
esac
)
```

## 1. Before-snapshot (no change yet)

The captures of steps 2 and 3 are the baseline of the window, and the rollback compares with them. Both chains refuse to run while one of their files exists (`STOP captures-exist`), and they are never repeated in a window.

**A new window** is allowed only (a) after a complete rollback of the earlier window: section 9 step 6 first if section 9 ran, then all of section 7 (`MODE=rollback`, R1, R2, R3) with that window's own `STATE` and `SNAP_DIR`, until R3 has printed `same` twice; or (b) after a window that stopped before the marker or the overlay file of 3a(b) was written. After (a), do 0b(a) again before section 1 (R2 removed the loopback publish), and repeat the site settings made since the baseline (R1 put the older `site_config.json` and `common_site_config.json` back; `deploy/README.md` section 16 step 5). In case (b), also one in which step 2 or 3 stopped, fix the cause first. Only then does it take a new `STATE` and an emptied snapshot directory: move the old one aside, `mv "$SNAP_DIR" "$SNAP_DIR.$(date +%Y%m%d-%H%M%S)"`, and run section 0a again, which creates it anew. Every other window, one in which either of them was written or 3a(b) has run, an accepted one too, stays in place and goes on with its own `SNAP_DIR` (and its `STATE`, unless the recovery rules of section 0c call for a new one). Never start a new window on top of it. Both chains also refuse while the header marker or the overlay file of 3a(b) exists (`STOP earlier-window-open`).

1. **Owner, root: Serve snapshot.** Paste section 0c with `MODE=snapshot` and a new `STATE`. Gate: `PASS snapshot-saved`. The block also checks that nothing is on the ACC port, that 443 is present and that Funnel is off. A snapshot that stops leaves no `STATE` behind: fix the cause the STOP name gives, and paste the block again with the same `STATE` (after an interrupted one, see the recovery rules of section 0c).
2. **Service account: baseline.** Freeze the baseline inputs, then run the read-only check on them and keep the report. Every later comparison uses these copies, never the owner's env file, because the change edits that file. The baseline env is the env file with `NGINX_LIVE_CONF_FILE` pointing at the pre-change nginx dump:
   One chain: each step runs only if the step before it succeeded. The capture writes the dump only when `nginx -T` exits 0 with output. If it fails, no dump, no baseline env and no report are written.
   ```bash
   { { [ ! -e "$HOME/acc-hub-https/header-overlay.required" ] && [ ! -e "$HOME/acc-hub-https/compose.nginx-header.yaml" ]; } || ! echo "STOP earlier-window-open: an earlier window is still in place (section 7); nothing was changed" >&2; } &&
     { { [ ! -e "$SNAP_DIR/nginx-effective.before.conf" ] && [ ! -e "$SNAP_DIR/hub-https.baseline.env" ] && [ ! -e "$SNAP_DIR/check-before.json" ]; } || ! echo "STOP captures-exist: section 1 step 2 ran before; nothing was changed" >&2; } &&
     bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/nginx-effective.before.conf" -- "${FRAPPE_COMPOSE[@]}" exec -T frontend nginx -T &&
     { grep -v '^NGINX_LIVE_CONF_FILE=' "$ENV_FILE"; printf 'NGINX_LIVE_CONF_FILE=%s\n' "$SNAP_DIR/nginx-effective.before.conf"; } > "$SNAP_DIR/hub-https.baseline.env" &&
     chmod 600 "$SNAP_DIR/hub-https.baseline.env" &&
     bash deploy/hub-https/check.sh --phase before --env "$SNAP_DIR/hub-https.baseline.env" --out "$SNAP_DIR/check-before.json"
   ```
   **Gate.** Continue only if step 1 printed `PASS snapshot-saved`, this chain printed no STOP line (the report would be an older one) and the report shows: `acc_plan` ok; `listeners` ok (`socket_table_readable` true); `acc_https_listening` false; 443 is checked by the owner's snapshot in step 1, not by this report. Stop on any other failure you did not expect. Sections 3a and later may not start until this gate passes.
3. **Service account: site and nginx source snapshot.** Snapshot the live-only Hub settings and the frontend's nginx **source**. The frontend's entrypoint renders its nginx config from a template at every start, so the template is the source to snapshot and to change. The rendered file is only a result. Confirm the paths first, then snapshot:
   One chain. Every capture is written only on success (exit 0 and nonempty), so a failed read can never leave an empty snapshot for the rollback to restore.
   ```bash
   { { [ ! -e "$HOME/acc-hub-https/header-overlay.required" ] && [ ! -e "$HOME/acc-hub-https/compose.nginx-header.yaml" ]; } || ! echo "STOP earlier-window-open: an earlier window is still in place (section 7); nothing was changed" >&2; } &&
     { { [ ! -e "$SNAP_DIR/site_config.before.json" ] && [ ! -e "$SNAP_DIR/common_site_config.before.json" ] && [ ! -e "$SNAP_DIR/nginx-template.before.conf" ] && [ ! -e "$SNAP_DIR/nginx-rendered.before.conf" ]; } || ! echo "STOP captures-exist: section 1 step 3 ran before; nothing was changed" >&2; } &&
     [ -n "${SITE_NAME:-}" ] && [ -n "${NGINX_LIVE_CONF_FILE:-}" ] &&
     "${FRAPPE_COMPOSE[@]}" exec -T frontend ls /templates/nginx /etc/nginx/conf.d &&
     bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/site_config.before.json" -- "${FRAPPE_COMPOSE[@]}" exec -T backend cat "sites/${SITE_NAME}/site_config.json" &&
     bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/common_site_config.before.json" -- "${FRAPPE_COMPOSE[@]}" exec -T backend cat sites/common_site_config.json &&
     bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/nginx-template.before.conf" -- "${FRAPPE_COMPOSE[@]}" exec -T frontend cat /templates/nginx/frappe.conf.template &&
     bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/nginx-rendered.before.conf" -- "${FRAPPE_COMPOSE[@]}" exec -T frontend cat /etc/nginx/conf.d/frappe.conf &&
     chmod 600 "$SNAP_DIR"/*
   ```
   `FRAPPE_COMPOSE` is built as in 0b(c). Only a path may differ from these examples. Do not print these files.

Stop here if the before-report shows failures you did not expect, if step 1 printed no PASS, or if a chain of step 2 or 3 printed a STOP line.

## 2. Prerequisite: the Hub already has a neutral hostname

**Before any certificate is issued, the Hub machine must already carry a neutral, non-identifying MagicDNS name** (no personal name, no project or client name, no role words such as "receptionist" or "guest"). Set `HUB_TAILNET_NAME` and `ACC_HTTPS_ORIGIN` to that existing name.

**A rename is not part of this runbook.** Renaming the machine changes the MagicDNS hostname that T3 Code clients use, so it is **a separate owner-coordinated T3 migration and out of scope here.** If the name needs to change, stop and open that migration first.

Certificates for tailnet names come from a public certificate authority, and **Certificate Transparency logs publish the machine name and the tailnet suffix.** Anyone can read those logs. Record the owner's acknowledgement of that disclosure in the change record. It cannot be undone.

`check.sh` enforces the name: the `acc_plan` check requires `ACC_HTTPS_ORIGIN` to equal `https://HUB_TAILNET_NAME:ACC_HTTPS_PORT` exactly, and the owner's root block compares 443 by its full Serve key (the hostname included), so a handler under a different hostname fails. `check.sh` never reads the Serve config.

## 3. Enable MagicDNS and HTTPS in the admin console

1. Enable **MagicDNS** (tailnet-wide).
2. Enable **HTTPS certificates** (tailnet-wide).
3. Check the tailnet access policy (ACL). The HTTPS listener must be reachable only by the intended Preview users and devices. Confirm there is **no Funnel grant** for this machine and no rule that exposes it outside the tailnet.
4. Record the owner acknowledgements in the change record: CT-log disclosure accepted, and the ACL scope.

## 3a. Header prerequisites (required before any application mount)

Frappe's auth code trusts the **first** `X-Forwarded-For` value, and Serve forwards tailnet identity headers, which are personal data. Every item below is required, in this order. Record the outcome of each in the change record. Record header **names** and yes/no results only, never header values.

**(a) The header trial (owner, root; the echo listener and the device requests are the service account's and the owner's).** The trial shows how Serve passes paths on. It uses the two scratch mounts of the root block and nothing else:
1. **Owner, root:** paste section 0c with `MODE=trial`, with `ECHO_TARGET` set to the echo listener of step 2 and `SCRATCH` set to a new scratch path. The block records the Tailscale version in `STATE/version.txt`, adds the two scratch mounts and proves that nothing else changed. Gate: `PASS trial-proved`. Read the version from that file, and record it in the change record. The path rules below were read in the Tailscale source of 1.80.0 and 1.106.8. With an older version, a newer one, or one you cannot tell, stop unless step 4 shows exactly the paths it names.
2. **Service account:** start a header-echo listener bound to loopback on the port of `ECHO_TARGET`. It returns, as plain text, the request header **names** and the request path it received, and never the values.
3. **Owner, from an allowed tailnet device:** set `ACC_HTTPS_ORIGIN` (printed by section 0a) and `SCRATCH` (the value you put in the root block in step 1), then send one request with a synthetic header: `curl -sS -H "X-Acc-Probe: synthetic-$(openssl rand -hex 4)" "$ACC_HTTPS_ORIGIN$SCRATCH/probe"`. Then send `curl -sS "$ACC_HTTPS_ORIGIN$SCRATCH-path"` and the same with `/` and with `/x` added.
4. **Owner:** read the echo. It shows which `Tailscale-User-*` names Serve forwarded, and the path it received. The first request must arrive as `/probe`. The other three must arrive as `/azure-haven/api/call-token`, `/azure-haven/api/call-token/` and `/azure-haven/api/call-token/x`, so only the exact path reaches the worker's route. Anything else: go to step 5 and stop, because the worker mounts of section 4 would not work.
5. **Owner, root:** paste section 0c with `MODE=trial-off`, the same `SCRATCH` and the same `ECHO_TARGET`, and the same `STATE`. Gate: `PASS trial-off-proved`. Then **service account:** stop the echo listener.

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
   # If the marker is not written or does not read back, nothing after it runs. The overlay arguments are set
   # from item (h) of section 0b after the marker exists, so the recreate passes the overlay once.
   printf 'required\n' > "$HDR_REQUIRED" &&
     [ "$(cat "$HDR_REQUIRED")" = required ] &&
     [ -f "$HDR_OVERLAY" ] &&
     HDR_ARGS=(-f "$HDR_OVERLAY") && HDR_OK=1 &&
     "${FRAPPE_COMPOSE[@]}" "${HDR_ARGS[@]}" up -d --no-deps --force-recreate frontend
   ```
   Do not run any Serve change (section 4) unless this chain ended with the frontend recreate succeeding.
   The recreate is needed once, because a plain restart does not add a mount. The frontend entrypoint then renders the mounted template.
4. Dump the effective config (read-only) into the file that `NGINX_LIVE_CONF_FILE` names in the env file (section 0a). Run DUMP of 0b(h); GATE is in 3a(d):
   ```bash
   bash deploy/hub-https/check.sh --capture-dump "$NGINX_LIVE_CONF_FILE" -- "${FRAPPE_COMPOSE[@]}" "${HDR_ARGS[@]}" exec -T frontend nginx -T
   ```
   The env file's `NGINX_LIVE_CONF_FILE` must name that file before the gate of 3a(d) runs. The capture prints `capture ok` only when it wrote the file, which happens only when `nginx -T` exits 0 with output. Every later recreate of the frontend writes this file again (item (h) of section 0b).
   If `check.sh` reports `identity_headers_logged` true, the offending line is in the logging include that the image builds in (`/etc/nginx/snippets/acc_logging.conf`). That is an image change, not a runbook change: stop and report it.

**Note (the deploy scripts honour the overlay).** `deploy/refresh.sh` and `deploy/create-site.sh` add `$HDR_OVERLAY` to every compose call whenever `$HOME/acc-hub-https/compose.nginx-header.yaml` exists, so a frontend recreate through either script keeps the header mount. Each prints one line naming the file (the name only, never a value). The apply step, `refresh.sh` and `create-site.sh` must run under the same operator `HOME`, because the marker and the overlay both live under `$HOME/acc-hub-https`. The Hub has one operator account, and this runbook relies on it.

**(c) Identity headers stay out of logs.** This is the same file as (b). No `log_format` or `access_log` may reference `$http_tailscale_*`, and `check.sh` checks it through the dump in (b)4.

**(d) Header gate (required before section 4).** Now that the nginx source is patched and the scratch mount is gone, run DUMP and then GATE of section 0b(h), in one shell that has run the HDR part:

```bash
header_gate
```

Continue only if the last line is `PASS header-gate`, with `proxy_locations` at least 1, `proxy_locations_failing` 0 and `identity_headers_logged` false. Those three values are the only ones printed. Record them, with the outcome of (a) and the owner's rate-limit statement below, in the change record.

**(e) Rate-limit statement.** The owner confirms, from the worker code, that the worker **applies its global rate cap whenever trusted per-client attribution is unavailable** (no trusted `X-Forwarded-For` from the Serve hop). Record the confirmation in the change record. Per-client limits use trusted `real_ip` from the Serve hop only.

## 4. Add the Serve handlers on the ACC port only

1. **Service account: the gates.** HTTPS must already be enabled for the tailnet: section 3 is the gate for that. The block's `free` check does not test it; if HTTPS is off, the first add fails after its `TS_TIMEOUT` and is undone. Run DUMP and GATE of item (h) of section 0b (the GATE of 3a(d), on a fresh dump). Then run the before-check again, into its own report. Do not use a section 1 block for it: section 1's captures are never repeated in a window.
   ```bash
   rm -f "$SNAP_DIR/check-before-apply.json" &&
     bash deploy/hub-https/check.sh --phase before --env "$ENV_FILE" --out "$SNAP_DIR/check-before-apply.json"
   grep -o '"acc_plan":{"ok":[a-z]*\|"listeners":{"ok":[a-z]*\|"socket_table_readable":[a-z]*\|"acc_https_listening":[a-z]*' "$SNAP_DIR/check-before-apply.json"
   ```
   The four lines must read, in this order, `"listeners":{"ok":true`, `"socket_table_readable":true`, `"acc_https_listening":false` and `"acc_plan":{"ok":true`. Stop on any other failure in the report that you did not expect. The header marker must read back as `required` (section 3a(b)): `[ "$(cat "$HOME/acc-hub-https/header-overlay.required" 2>/dev/null)" = required ]`. Continue only if all hold, and the trial of 3a(a) ended with `PASS trial-off-proved`.
2. **Owner, root: apply.** Paste section 0c with `MODE=apply`, the same `STATE` as the snapshot, and the values of section 0a. The block first checks that the Serve config still equals the snapshot outside the ACC port, then adds the three planned mounts (`/` to the Desk, the handoff path to the handoff target, the token path to the token target), then proves the result. Gate: `PASS add-1`, `PASS add-2`, `PASS add-3` and `PASS apply-proved`. On a FAIL or STOP line, read the recovery rules of section 0c: the block has undone what it added (`PASS undone`) or says `STOP mounts-may-remain`. Do not paste `MODE=apply` again until those rules say so.
3. **Service account:** do not start section 5 or section 6 before step 2 has printed `PASS apply-proved`.

- Every target must be a loopback address (`http://127.0.0.1:PORT`). Only the two worker targets carry a path, each exactly its own route (section 0). None may be a public address. The block refuses any other value.
- Do not add a root `/` handler on any port other than the ACC port, and do not run any command that names port 443. The block never does either.
- Funnel must stay off. The block refuses to start when Funnel is on for any entry of the config.

## 5. Live-only Hub settings

**Service account: every step of this section.** The following are live-only on the Hub and are not in the repository: `site_config` `host_name`, the nginx `/socket.io` Host header, `webserver_host`, and `socketio_port`. They are changed only if the change record says so. Each change:

1. Record the old value from the snapshot in step 1.
2. Make the change and restart only the services that read it (`backend`, `websocket`, `frontend`, as in `deploy/create-site.sh`). For an nginx change, edit the template working copy from 3a(b), then `"${FRAPPE_COMPOSE[@]}" restart frontend`. Never edit the rendered file.
3. Re-run the after-check (step 6) and keep the diff against the snapshot.

**Desk port for live updates (`socketio_port`), only when the change record says so.** frappe-ui pages dial `host:<socketio_port>` when the Desk's page URL has a port (`deploy/README.md` section 11). When the Desk is opened on the ACC port, set the site's value to `ACC_HTTPS_PORT`, which Serve proxies to the frontend's `/socket.io`. Record the old value first: `check.sh` does not read it, so take it from `$SNAP_DIR/site_config.before.json` (the `socketio_port` key, or none). Then:

```bash
[ "$HDR_OK" = 1 ] && [ -n "${SITE_NAME:-}" ] && [ -n "${ACC_HTTPS_PORT:-}" ] &&
  "${FRAPPE_COMPOSE[@]}" exec -T backend bench --site "$SITE_NAME" set-config -p socketio_port "$ACC_HTTPS_PORT" &&
  "${FRAPPE_COMPOSE[@]}" exec -T backend bench --site "$SITE_NAME" clear-cache &&
  "${FRAPPE_COMPOSE[@]}" restart backend websocket frontend
```

The restart is the services list named in item 2 above. After the restart, run DUMP and GATE of section 0b(h), because the frontend re-renders its template at each start. Effects: live updates on the old plain port (the port that `frontend` publishes for 8080) stop, because pages opened there now dial the ACC port. Run section 6 again after it. `create-site.sh`, when it runs for this stack, sets `socketio_port` back to `HTTP_PUBLISH_PORT`, so run this block again after that. `refresh.sh` acts on the Demo stack only (its fixed site and its own wrapper) and does not reset this stack's value. Do not point it at this stack: it takes the first line that `compose port frontend 8080` prints, and with two publishes that may be the loopback one. A manual `refresh/postcheck.py` run after this block reports the site value as different from the published port.

**Open:** the W1 change set does not decide these values. The owner decides them in the change record.

## 6. After-check

1. **Owner, root: verify.** Paste section 0c with `MODE=verify` and the same `STATE`. It is read only: it checks that the planned mounts are the only ACC entries and that nothing else changed since the snapshot. Gate: `PASS verify-proved`. Then **service account:** set `OWNER_SERVE_RESULT=pass` in the env file if the block printed PASS, and `OWNER_SERVE_RESULT=fail` if it printed FAIL or STOP. Then run DUMP and GATE of section 0b(h), so that the report reads the nginx state of the current frontend, and run:
   ```bash
   bash deploy/hub-https/check.sh --phase after --env "$ENV_FILE" --out "$SNAP_DIR/check-after.json"
   ```
   The report covers: listeners (socket table readable, the ACC port, plain ports, and a loopback-only listener for each worker target); the ACC plan; the owner's Serve result (`owner_serve_blocks`, which fails unless it is `pass`); the certificate (days remaining and name only); service HTTP status (code only, ordinal keys); the same-origin paths (each must return its configured status exactly; redirects, 401 and 403 never pass); the socket.io handshake over HTTPS; the nginx checks in 3a(b) and 3a(c); and the secure-context browser check. The Serve config itself is read only by the owner's block, never by `check.sh`.
2. **Service account: secure-context check, both URLs.** `check.sh` runs `secure-context.mjs` for `SECURE_CONTEXT_DESK_URL` and for `SECURE_CONTEXT_WEBSITE_URL`. The two values must equal the planned routes exactly: the Desk URL is `ACC_HTTPS_ORIGIN` plus `/`, and the website URL is `ACC_HTTPS_ORIGIN` plus `AZURE_HAVEN_PATH` plus `/` (nginx answers the path without the slash with a 301 to the path with it, so the planned route has the slash). If either does not match, the browser does not start and the check fails. Each run requires a 2xx response and a final URL equal to the expected URL (a login redirect or a 404 fails), and only then checks `isSecureContext` and the microphone.
   **Prerequisites:** run `npm install` in `deploy/hub-https/`, then either `npx playwright-core install chromium` in that directory, or set `CHROMIUM_EXECUTABLE_PATH` in the environment to an existing Chromium binary. Without one of these, the browser check fails.
3. **Owner: the three probes** (run from outside the service account's reach, see the list). Record each result in the env file as `pass` or `fail`, then re-run step 6.1:
   - **Off-tailnet:** from a device outside the tailnet, the ACC HTTPS origin must fail to connect.
   - **Unauthorised tailnet device:** from a tailnet device not in the ACL, the origin must be refused.
   - **Spoofed forwarding:** from a tailnet device that is allowed, send a request to a Frappe path that needs a session (so an unauthenticated response is expected) with a forged header, and check that the header is not trusted:
     ```bash
     curl -sS -o /dev/null -w '%{http_code}\n' -H "X-Forwarded-For: <forged-address>" "$ACC_HTTPS_ORIGIN/<session-required-path>"
     ```
     Use a forged address that is not this device's address and record it in the change record. The probe passes only if the status is the same as an unforged request, no session or identity is granted by the forged header, and the frontend access log for that request shows the connecting address and not the forged value.
   These are `OFF_TAILNET_RESULT`, `UNAUTH_TAILNET_RESULT` and `SPOOF_FORWARD_RESULT`.
4. **Service account:** compare the reports:
   ```bash
   diff "$SNAP_DIR/check-before.json" "$SNAP_DIR/check-after.json"
   ```
   Expected differences: `phase`, `generated_at`, the owner's Serve result (`owner_serve_blocks`, `pass` after apply), the certificate (days remaining, the name only), the same-origin paths and the socket.io handshake (the ACC origin is new in the after report), the nginx checks (the header overlay and the template changed), the browser check, the listener on the ACC port (`acc_https_listening`, `true` after apply), the three owner probes (`off_tailnet_probe`, `unauthorised_tailnet_probe` and `spoofed_forwarding_probe`, `pass` in the after report), and `overall_ok` and `failed_checks` (`true` and `0` in the after report; they differ only when the before report had a failure). That list is for the normal run. In the run of section 6 that section 9 step 2 asks for, the closed tailnet port has also left the env file: the report has one `plain_http` field fewer and, if the port had an `HTTP_SERVICES` entry, one service entry fewer (the ordinal numbers after it move up), unless another service was listed in its place. The Serve handlers (the ACC port and 443) are not in this report: the owner's `PASS verify-proved` and `PASS rollback-proved` prove them. Any other change, any new public listener, or any worker port on a non-loopback address is a failure. Roll back.

**Acceptance lines.** The change is accepted only when all of these hold, recorded in the change record:
- **Both secure-context URLs pass** (`secure_context_browser` ok, with `desk` and `website` each `route_ok`, `isSecureContext` and `getUserMedia` true).
- **The connected copy is the one checked here:** `SECURE_CONTEXT_WEBSITE_URL` serves the connected copy, which does have the voice hooks. Nothing in this runbook checks that it is inert. The inert-build check (no voice hooks in the served assets) belongs to the separately published public site, not to this change.
- **The retained plain-HTTP ports expose no worker entry point:** from a tailnet device, each plain-HTTP port answers none of the worker mount paths with a worker response. Each request returns a connection refusal, a 404, or the plain-HTTP frontend's own page. The owner records the result per port and per worker path, not the URLs.
- Plain-HTTP ports are **not** closed by this runbook. They stay until acceptance.

## 7. ROLLBACK

**Owner, root: the rollback is `MODE=rollback` in section 0c.** It removes only the three planned ACC mounts that exist, then proves that the whole Serve config equals the snapshot (a leftover on the ACC port, or any other change, is a STOP, and the recovery rules of section 0c apply). It never resets the config, never removes by port, never touches 443, and never restores the whole config. An ACC entry that is not one of the three planned mounts makes it stop without removing anything. Gate for everything below: its line `PASS rollback-proved`.

**Order when section 9 ran:** section 9 step 6 comes first, for its steps (5), (3) and (2), in that order. The order that matters: the trust in the forwarded address goes off first (3), then the plain publish opens again (2), and only then are the mounts removed, with this `MODE=rollback`. Then block R1, R2 and R3. Never run `MODE=rollback` while a step of section 9 is half done. Step 6, its (5), (3) and (2), comes first for every `MODE=rollback` after section 9, also in a window that stays in place and only changes its mounts. Such a window runs no R block: after the rollback it runs section 4 and section 6 again, then section 9 again (step 5 only with its owner approval).

Each block below is one `&&` chain. Paste a whole block at once. Run the HDR part of 0b(h) first in the shell that runs them. If 3a(b) never ran (there is no `$HOME/acc-hub-https/nginx` folder), skip R1 and go on with R2. A block that fails stops inside the chain, and you then run no later block until the cause is fixed. Run the blocks in order.

**If the HDR part says that the overlay is required but missing** (`HDR_OK` stays 0), the marker was written and the overlay file is not there, for example because 3a(b) stopped before the file was saved. The rollback removes the overlay anyway, so clear the marker, then run the HDR part again and go on with R1. This line keeps the marker while the file exists:

```bash
[ ! -e "$HOME/acc-hub-https/compose.nginx-header.yaml" ] &&
  rm -f "$HOME/acc-hub-https/header-overlay.required"
```

If `FRAPPE_COMPOSE` lists the missing file, take it out as in 0b(c).

**Block R1: restore the nginx source and the Hub settings, restart (service account).** Gate: the owner's `MODE=rollback` printed `PASS rollback-proved`. R1 must not start before that line. If section 9 ran, do its rollback (9.6) first.

```bash
[ "$HDR_OK" = 1 ] && [ -n "${SITE_NAME:-}" ] && [ -n "${ACC_HTTPS_PORT:-}" ] && [ -f "$SNAP_DIR/nginx-template.before.conf" ] &&
  cp "$SNAP_DIR/nginx-template.before.conf" "$HOME/acc-hub-https/nginx/frappe.conf.template" &&
  "${FRAPPE_COMPOSE[@]}" cp "$SNAP_DIR/site_config.before.json" "backend:/home/frappe/frappe-bench/sites/${SITE_NAME}/site_config.json" &&
  "${FRAPPE_COMPOSE[@]}" cp "$SNAP_DIR/common_site_config.before.json" backend:/home/frappe/frappe-bench/sites/common_site_config.json &&
  "${FRAPPE_COMPOSE[@]}" exec -T backend bench --site "$SITE_NAME" clear-cache &&
  "${FRAPPE_COMPOSE[@]}" restart backend websocket frontend
```

The restored template is the image's own content, so the frontend renders the original config again. Keep the overlay mounted during R1, so the restore goes through the same source. The copies in R1 overwrite the current file with the snapshot even when the two are identical; that is harmless. The `clear-cache` is the one section 5 runs when it sets `socketio_port`, so the cached site config follows the restored file. If the owner's rollback printed STOP, R1 does not run: the STOP name says what the owner decides next. After R1, run DUMP of section 0b(h) only. There is no GATE: the image's own template is back, so the gate must fail here by design.

**Block R2: remove the header overlay, then the loopback file (new shell of the service account).** The owner's rollback has removed every ACC mount, so no Serve target depends on the loopback publish any more. Open a new shell of the same service account, prepared as in 0b(b): rootless Docker reachable. Do not repeat section 1 in that shell: its captures are the snapshots that R1 and R3 use, and they are never repeated in a window. To get back the variables, run section 0a again with `ENV_FILE` and `SNAP_DIR` exported. Re-running 0a harms nothing: it only prints values and creates `SNAP_DIR` if it is missing. Then rebuild `FRAPPE_COMPOSE` as in 0b(c) from the labels of the running frontend.

Part 1, the header overlay. Clear the marker first, then rename the overlay so no script discovers it, then take the overlay out of the array (the labels list it), then re-evaluate item (h) of section 0b, which now sets no `HDR_ARGS`, and recreate the frontend with those arguments. This rollback removes the header overlay on purpose, so GATE of 0b(h) does not apply to it; DUMP of 0b(h) follows the recreate, and block R3 takes its own fresh dump and compares it with the baseline.

```bash
rm -f "$HOME/acc-hub-https/header-overlay.required" &&
  { [ ! -e "$HOME/acc-hub-https/compose.nginx-header.yaml" ] || mv "$HOME/acc-hub-https/compose.nginx-header.yaml" "$HOME/acc-hub-https/compose.nginx-header.yaml.removed"; } &&
  without_file "$HOME/acc-hub-https/compose.nginx-header.yaml" && FRAPPE_COMPOSE=("${NO_FILE[@]}")
```

Then, in the same shell, the HDR part of item (h) of section 0b (the `HDR_OVERLAY` and `HDR_REQUIRED` lines and the `if`). Then the recreate, which is followed by DUMP of item (h) only:

```bash
[ "$HDR_OK" = 1 ] && [ "${#HDR_ARGS[@]}" = 0 ] &&
  "${FRAPPE_COMPOSE[@]}" up -d --no-deps --force-recreate frontend
```

Part 2, the loopback file. Only in a full rollback. Remove the loopback file from the stack's wrapper list (the owner's file outside the repository, `deploy/README.md` section 14) and from `FRAPPE_COMPOSE`, then recreate the frontend through the wrapper with the overlay arguments of 0b(h), which are empty now. Then run DUMP of 0b(h) only. The tailnet publish of the stack is back in effect.

```bash
without_file "$HOME/acc-hub-https/compose.loopback-publish.yaml" && FRAPPE_COMPOSE=("${NO_FILE[@]}") &&
  [ "$HDR_OK" = 1 ] && [ "${#HDR_ARGS[@]}" = 0 ] &&
  <dc.sh> "${HDR_ARGS[@]}" up -d --no-deps --force-recreate frontend
```

Check the rendered ports as in 0b(a) item 1: they must show no loopback entry from this runbook.

Confirm the container paths with the `ls` in section 1 before R1.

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
- If `check.sh` exits 1 only for a failure that the before report also has, the chain stops before its last line; then run that last line (the report compare) alone; it must print `same`.

**If the dump compare prints `differ`:** keep the rollback open and do not declare it complete. Before any recapture, preserve the first rollback dump under a separate name, and recapture only if that copy succeeded:

```bash
[ ! -e "$SNAP_DIR/nginx-effective.rollback.first.conf" ] &&
  cp -p "$SNAP_DIR/nginx-effective.rollback.conf" "$SNAP_DIR/nginx-effective.rollback.first.conf" &&
  bash deploy/hub-https/check.sh --capture-dump "$SNAP_DIR/nginx-effective.rollback.conf" -- "${FRAPPE_COMPOSE[@]}" exec -T frontend nginx -T &&
  bash deploy/hub-https/check.sh --compare-dumps "$SNAP_DIR/nginx-effective.before.conf" "$SNAP_DIR/nginx-effective.rollback.conf"
```

Keep `nginx-effective.before.conf`, `nginx-effective.rollback.first.conf` and the baseline env, and do not delete or overwrite them. If the block stops and prints nothing, the first dump is already saved: its first line refuses a second copy. Recapture with the same invocation and environment (the same operator `HOME`, the same `FRAPPE_COMPOSE`, the same `SNAP_DIR`). When the recapture prints `same`, or when it fails or you need another one, run block R3 again from the top; the first dump is already safe. Only R3 also writes the rollback env and compares the reports. Inspect the protected dumps locally on the Hub, and never paste them into chat, an issue or a change record. If a recapture still prints `differ`, escalate the persistent mismatch to the owner. The byte-exact gate does not change: rollback is complete only when the dump compare prints `same`.

The ACC listener must be gone (`acc_https_listening` false in the rollback report), and the plain-HTTP ports must match the before report. The Serve side is proved by the owner's `PASS rollback-proved`: no ACC handler is left, and the 443 handler is unchanged.

Rollback is complete when the report compare prints `same`, the dump compare prints `same`, and the T3 Code 443 handler is unchanged.



## 8. Files in this directory

| File | Purpose |
| --- | --- |
| `RUNBOOK.md` | This document (owner-run). |
| `check.sh` | Read-only checks, `--phase before\|after`. Writes one JSON report. `--print-key NAME` validates and prints one config value. |
| `secure-context.mjs` | Headless Chromium check for one full URL: route (2xx, exact final URL), then `isSecureContext` and microphone `getUserMedia`. Prints booleans only. |
| `hub-https.env.example` | Placeholder-only env template. The real file lives outside the repository. |
| `package.json`, `test/` | Node tests: `hub-https.test.mjs` (argument handling, `check.sh`, the runbook's text) and `root-block.test.mjs` (the root block of section 0c, against a fake `tailscale`). Run `node --test deploy/hub-https/test/*.test.mjs` (no network). |

## 9. Real visitor addresses for the request limits (final, separate steps)

Section 15 of `deploy/README.md` explains the request limits. Their per-client counts need the real visitor address, and the header that carries it can be forged by anyone who reaches a port that does not overwrite it. So these steps run in this order, and each one is recorded in the change record before the next. Step 5 is a separate approval, not part of the window.

1. **Service account: HTTPS accepted.** Section 6 passes and its acceptance lines hold on the ACC port.
2. **Service account: close the tailnet publish; loopback only. Hard stop before step 3.** The tailnet publish of the frontend is a plain port that the request limits must not trust. In the loopback file of 0b(a), replace the `ports` list, so that it does not merge with the tailnet publish:

   ```yaml
   services:
     frontend:
       ports: !override
         - "127.0.0.1:<free loopback port>:8080"
   ```

   `!override` replaces the `ports` list built from the files before this one. So no file after this one may set a `ports` entry for the frontend (see 0b(a)). Check the rendered config through the wrapper before the recreate: `<dc.sh> config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["frontend"]["ports"])'` must print exactly one entry, with `host_ip` `127.0.0.1`. Then recreate only the frontend through the wrapper, with the overlay arguments of 0b(h): `[ "$HDR_OK" = 1 ] && <dc.sh> "${HDR_ARGS[@]}" up -d --no-deps --force-recreate frontend`. The recreate interrupts the site for a short time. Then run DUMP and GATE of 0b(h).

   Check after the recreate, all three, and DUMP and GATE of 0b(h). **Do not go on to step 3 unless all of them pass and the plain-port edit and the section 6 run below pass too**:
   - `<dc.sh> port frontend 8080` prints exactly one line, and it starts with `127.0.0.1:`. This is the lookup the deploy scripts use, so it must not show the tailnet address.
   - From a tailnet device, the old tailnet address and port refuse the connection.
   - On the Hub, `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:<free loopback port>/login` prints `200`, and the ACC origin still answers (section 6).

   Before the plain ports are changed: `check.sh` requires every port in `PLAIN_HTTP_PORTS` to be listening (`plain_http_N_listening`, both phases), and any `HTTP_SERVICES` entry that does not answer fails the `services` check. So the closed tailnet port must leave the env file. Remove that port from `PLAIN_HTTP_PORTS` (keep the other plain ports; section 6 still applies to them), and remove its `HTTP_SERVICES` entry if it has one. If that was the only entry, first list another service of the stack that answers: with an empty `HTTP_SERVICES` the `services` check fails (`configured` false). Then run section 6 again with the edited env file. The other plain ports stay listed and listening until acceptance, as section 0 says. No script of this runbook reads `ACC_FRONTEND_URL` for this stack.
3. **Service account: only then trust the header.** Read the ONE address that the frontend log shows for the Serve hop: the first field of a request line from the ACC origin. It is the gateway address the container sees, not a visitor's address. Put these three values in the stack's Compose environment file (the file named by the `environment_file` label of the running frontend, see 0b(c)), then recreate only the frontend through the wrapper with the overlay arguments of 0b(h), and run DUMP and GATE of 0b(h). The upstream frontend service reads them from that file by interpolation. Nothing else is needed: no `environment:` entry in the loopback file.

   ```
   UPSTREAM_REAL_IP_ADDRESS=<observed gateway address>
   UPSTREAM_REAL_IP_HEADER=X-Forwarded-For
   UPSTREAM_REAL_IP_RECURSIVE=off
   ```

   Use the single observed address, not a range. Check: the frontend log shows the real address in the first field for a request from the ACC origin.
4. **Owner, from two devices: dry-run check.** `ACC_NGINX_LIMIT_DRY_RUN` stays on (its default). Send one request from each of two devices; the first field of each log line must differ and must be that device's own address. Then send a request with a forged `X-Forwarded-For` value from one device: the log must still show that device's address, not the forged value.
5. **Service account: enforce (separate, owner-approved step).** Only with the owner's approval recorded in the change record: set `ACC_NGINX_LIMIT_DRY_RUN=off` in the Compose environment file, and recreate only the frontend through the wrapper with the overlay arguments of 0b(h), then DUMP and GATE of 0b(h). Refused requests then get 429.
6. **Service account: rollback, in reverse order.** Each undo runs before the next, and the header is never trusted while the tailnet publish is open. Each recreate below uses the overlay arguments of 0b(h). After (5), (3) and (2), run DUMP and GATE of 0b(h). After (1), run DUMP of 0b(h) only: (1) is section 7 with R1 to R3, which have no GATE. Then:
   - (5) set `ACC_NGINX_LIMIT_DRY_RUN` back to `on` (or remove the line) and recreate the frontend.
   - (3) remove the three `UPSTREAM_REAL_IP_*` lines from the Compose environment file, and recreate the frontend. The values then fall back to the upstream defaults (`127.0.0.1`, `X-Forwarded-For`, `off`), so the header is no longer taken from the visitor's side.
   - (2) restore the loopback file to its 0b(a) form (a `ports` list without `!override`, which merges with the stack's tailnet publish again) and recreate the frontend. The file stays in the wrapper's list and in `FRAPPE_COMPOSE`: while any ACC mount exists, Serve's target is this loopback port. Put the closed port back into `PLAIN_HTTP_PORTS` (and its `HTTP_SERVICES` entry, if it had one; take out an entry that 9.2 listed in its place) in the env file, then run section 6 again. When the rollback stops here and the window stays in place with its mounts, section 6 must pass. When `MODE=rollback` follows, for (1) or to change the mounts of a window that stays in place, that run of section 6 is a record: a failing result does not hold back `MODE=rollback`. What must hold before `MODE=rollback` is both of these (GATE is not one of them):
     - The forwarded address is no longer trusted. After the recreate of this step, DUMP of 0b(h) has run on the new frontend, and `grep -o 'set_real_ip_from[^;]*;' "$NGINX_LIVE_CONF_FILE"` prints `set_real_ip_from 127.0.0.1;`, the default, and no line with the address observed in step 3.
     - The loopback publish answers: `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:<free loopback port>/login` prints a status other than `000`. Any HTTP status counts, because nginx answering at all is the condition. A status other than `200` (for example `502` while the backend is down) is recorded in the change record and does not hold back `MODE=rollback`.

     If one of them does not hold, do (3) or (2) again until it does, or take it to the owner.
   - (1) the ACC mounts: the owner's `MODE=rollback` of section 7, then R1, R2 and R3 of section 7. They remove the mounts first and only then the loopback file from the wrapper and `FRAPPE_COMPOSE`. Never remove the loopback file while a Serve mount still points at it.

Scope: this section changes only the frontend, and only on the Preview stack covered by this runbook.
