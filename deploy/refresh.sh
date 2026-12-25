#!/usr/bin/env bash
# acc-demo Hub refresh: FINAL procedure (owner directive 2026-12-03). Prepared for the owner-attended run. NOT RUN.
#
# Deploys <SHA> (must be on origin/main) to the running demo (compose project acc-demo), migrates, verifies,
# creates the synthetic C' fixtures, starts n8n with delivery disabled, checks every requirement, takes the baseline
# backup and writes an evidence file under ~/acc-demo/evidence/.
#
# Usage: refresh.sh <SHA> [--dry-run] [--accept-divergence] [--set-reset-keys] [--with-fixtures]
#                         [--with-n8n] [--live-sha <SHA>] [--mem-floor-mib <MiB>]
# Environment (all optional; see deploy/README.md, "Refreshing acc-demo"):
#   ACC_DEMO_DIR      the acc-demo deployment directory (dc.sh, compose.acc-demo.yaml, secrets/). Default $HOME/acc-demo.
#   ACC_REPO_DIR      the ai-call-center-mvp checkout that holds origin/main. Default $HOME/projects/ai-call-center-mvp.
#   ACC_REFRESH_DIR   directory with postcheck.py, fixtures.py, compose.n8n.override.yaml. Default $ACC_DEMO_DIR/refresh.
#   ACC_FRONTEND_URL  base URL for the frontend health check. Default: the host port compose publishes for frontend.
#   --dry-run            print every state-changing step; read-only checks only. No fetch, no lock, no files written.
#   --accept-divergence  required for the final run: the live revision (8e873d4, on fix/kb-token-search-approved) is
#                        not an ancestor of main. Owner decision 2026-12-03: KB token search is dropped by the refresh.
#   --set-reset-keys     set ai_call_center_site_marker=demo and the reset allowlist. Required with --with-fixtures.
#   --with-fixtures      create the C' fixtures (fixtures.py), then the verify-fixtures gate.
#   --with-n8n           start n8n (compose.n8n.override.yaml). Needs gen-secrets.sh to have run (owner-attended).
#   --live-sha <SHA>     the revision the demo runs now (default 8e873d4ab1b799e82e78947aa5e62c26d0919fc2).
#   --mem-floor-mib <N>  abort before any change when MemAvailable is below N MiB (default 1536 = 1.5 GiB, about 22%
#                        of the Hub's 7.0 GiB). Warn below 2560 MiB and when swap in use exceeds 4096 MiB.
#
# Order: 0 preflights (memory, health, agent.env time zone, n8n secrets), a) target on main, b) release tree,
# c) NEW pre-refresh backup and pre-state (overlay rollback copy saved first), d) repoint overlay, recreate the
# configurator (one-shot), app services, websocket, then frontend, bounded frontend health, e) migrate, f) reset keys,
# g) mounts, image IDs, tree checksum, scheduler and verify, h) fixtures, i) n8n, j) final gate (verify or verify-fixtures,
# then service health), k) baseline backup, l) evidence file.
# Realtime (socket.io) settings (deploy/README.md section 11), in step d after the recreate and before
# migrate: common_site_config.json webserver_host/webserver_port (a change recreates websocket, then
# frontend), then the site's socketio_port = the port compose publishes for the frontend (migrate then
# clears the cached boot info). Needs realtime_conf.py (deploy/lib) next to postcheck.py.
#
# Never runs `down`, never removes volumes, never touches frappe-* or acc-preview-* containers, never edits
# ~/acc-demo/app, never prints or writes secret values. Every run takes a NEW backup; backups are never reused.
set -euo pipefail

ACC="${ACC_DEMO_DIR:-$HOME/acc-demo}"
REPO="${ACC_REPO_DIR:-$HOME/projects/ai-call-center-mvp}"
REFRESH_DIR="${ACC_REFRESH_DIR:-$ACC/refresh}"
SITE=demo-clinic.localhost
DC="$ACC/dc.sh"
COMPOSE_FILE="$ACC/compose.acc-demo.yaml"
N8N_OVERRIDE="$REFRESH_DIR/compose.n8n.override.yaml"
REALTIME_CONF="$REFRESH_DIR/realtime_conf.py"  # copy of deploy/lib/realtime_conf.py (deploy/README.md section 8)
FLOW_LIB="$REFRESH_DIR/flow_cutover.sh"  # copy of deploy/lib/flow_cutover.sh (deploy/README.md sections 8 and 14)
SECRETS="$ACC/secrets"
EVIDENCE_DIR="$ACC/evidence"
LIVE_SHA_DEFAULT=8e873d4ab1b799e82e78947aa5e62c26d0919fc2
N8N_DIGEST=sha256:63bdcfdea7e0d21152a7ad8f62e6622658c5eae3835e7515dbd9b610cdb76111
# One-shot: recreated FIRST, so backend, websocket and frontend start on a configured site. Must exit 0.
CONFIG_SERVICE=configurator
# Recreated together after the configurator. websocket is included: it runs the ACC image too.
APP_SERVICES=(backend queue-short queue-long scheduler websocket)
# Recreated after the app services: frontend's nginx resolves backend:8000 and websocket:9000 once, at start.
FRONT_SERVICE=frontend
# Services whose bind-mount of the ACC release tree is checked (websocket has no ACC overlay mount).
MOUNT_SERVICES=(configurator backend queue-short queue-long scheduler)
# Every app-image service; each container's image ID must equal the ID of its configured image reference.
IMAGE_SERVICES=(configurator backend queue-short queue-long scheduler websocket frontend)
# Frontend health: at most FRONT_HEALTH_ATTEMPTS tries, each two requests of at most FRONT_HEALTH_MAX_TIME seconds,
# FRONT_HEALTH_INTERVAL seconds apart: 30 x (4 + 4 + 2) = about 300 s of probes at most. With ACC_FRONTEND_URL
# unset, each attempt also spends up to FRONT_DISCOVERY_MAX_TIME (30 s) on the address lookup. (The default was 6 tries.)
FRONT_HEALTH_ATTEMPTS="${FRONT_HEALTH_ATTEMPTS:-30}"
FRONT_HEALTH_INTERVAL="${FRONT_HEALTH_INTERVAL:-2}"
FRONT_HEALTH_MAX_TIME="${FRONT_HEALTH_MAX_TIME:-4}"
# Each frontend address lookup (compose port) is bounded on its own; a failed lookup is retried on the next attempt.
FRONT_DISCOVERY_MAX_TIME="${FRONT_DISCOVERY_MAX_TIME:-30}"
HEALTH_SERVICES=(backend queue-short queue-long scheduler websocket db)
BENCH_BACKUPS=/home/frappe/frappe-bench/sites/$SITE/private/backups
MOUNT_TARGET=/home/frappe/frappe-bench/apps/ai_call_center
MEM_FLOOR_MIB_DEFAULT=1536
MEM_WARN_MIB=2560
SWAP_WARN_MIB=4096

say()  { printf '[%s] %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf 'REFUSED: %s\n' "$*" >&2; exit 1; }
usage() {
  cat <<'EOF'
Usage: refresh.sh <SHA> [--dry-run] [--accept-divergence] [--set-reset-keys] [--with-fixtures]
                        [--with-n8n] [--live-sha <SHA>] [--mem-floor-mib <MiB>]
See the header of this file and deploy/README.md ("Refreshing acc-demo").
EOF
  exit 2
}

DRY=0; ACCEPT_DIVERGENCE=0; RESET_KEYS=0; WITH_FIXTURES=0; WITH_N8N=0
SHA=""; LIVE_SHA="$LIVE_SHA_DEFAULT"; MEM_FLOOR_MIB="$MEM_FLOOR_MIB_DEFAULT"
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --accept-divergence) ACCEPT_DIVERGENCE=1 ;;
    --set-reset-keys) RESET_KEYS=1 ;;
    --with-fixtures) WITH_FIXTURES=1 ;;
    --with-n8n) WITH_N8N=1 ;;
    --live-sha) LIVE_SHA="${2:?--live-sha needs a value}"; shift ;;
    --mem-floor-mib) MEM_FLOOR_MIB="${2:?--mem-floor-mib needs a value}"; shift ;;
    -h|--help) usage ;;
    -*) die "unknown option $1" ;;
    *) [ -z "$SHA" ] || die "exactly one SHA expected"; SHA="$1" ;;
  esac
  shift
done
[ -n "$SHA" ] || usage
[ "$WITH_FIXTURES" = 0 ] || [ "$RESET_KEYS" = 1 ] || die "--with-fixtures needs --set-reset-keys (the fixtures refuse without the demo marker)"

# Every state-changing command goes through act(): printed in dry-run, executed otherwise.
act() { if [ "$DRY" = 1 ]; then printf '  [dry-run] %s\n' "$*"; else "$@"; fi; }
# A refusal before any change: dies for real; in a dry run it only warns, so the whole sequence can be reviewed.
gate() { if [ "$DRY" = 1 ]; then warn "dry-run: the real run would refuse: $*"; else die "$*"; fi; }
# BEGIN hub-https header overlay (identical block in deploy/refresh.sh and deploy/create-site.sh; the tests compare them)
# The nginx header overlay (deploy/hub-https/RUNBOOK.md, section 3a(b)). When the file exists, every compose call
# includes it, so a frontend recreate keeps the header mount. The marker file is written by the HTTPS apply step and
# says the deployment requires the overlay: with the marker present and the file missing, the script refuses at
# startup, before any change. Only file names are printed.
HDR_OVERLAY="$HOME/acc-hub-https/compose.nginx-header.yaml"
HDR_REQUIRED="$HOME/acc-hub-https/header-overlay.required"
HDR_OVERLAY_ARGS=()
if [ -f "$HDR_OVERLAY" ]; then
  HDR_OVERLAY_ARGS=(-f "$HDR_OVERLAY")
  printf 'hub-https header overlay present (compose.nginx-header.yaml): included in every compose call\n'
elif [ -e "$HDR_REQUIRED" ]; then
  printf 'REFUSED: the Hub HTTPS deployment requires the header overlay (compose.nginx-header.yaml), which is missing. Nothing was changed.\n' >&2
  exit 1
fi
# END hub-https header overlay
# Every compose call goes through this wrapper, so the overlay (when present) is always in the file list.
dc_run() { "$DC" "${HDR_OVERLAY_ARGS[@]}" "$@"; }

TS=$(date -u +%Y%m%dT%H%M%SZ)
SNAP="$ACC/snapshots/pre-refresh-$TS"
FULL=""; LIVE_FULL=""; PRE_BASE=""; LAST_BASE=""; BASELINE_DIR=""; BASELINE_BASE=""; FINAL_OUT=""
NEW_SRC=""; REL=""; PREV_SRC=""
FLOW_LAYER=0  # 1 when dc.sh renders the flow-server service; set in preflight (deploy/README.md section 14)
PUBLIC_HTTP_PORT=""  # the frontend's published host port, found in step d; passed to postcheck.py
FINAL_MODE=verify
if [ "$WITH_FIXTURES" = 1 ]; then FINAL_MODE=verify-fixtures; fi

# ---- helpers ------------------------------------------------------------------------------------------------------
mem_mib() { awk -v k="$1" '$1 == k":" {print int($2/1024)}' /proc/meminfo; }

svc_state() {  # prints "<service> <state> <health>"
  local svc="$1" cid st hl
  cid=$(dc_run ps -q "$svc" 2>/dev/null) || true
  if [ -z "$cid" ]; then echo "$svc absent absent"; return 0; fi
  read -r st hl < <(docker inspect "$cid" --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}no-healthcheck{{end}}') || true
  echo "$svc $st $hl"
}

health_gate() {  # health_gate <service>...: returns 1 when any service is not running, or not healthy when it has a check
  local bad=0 line
  for svc in "$@"; do
    line=$(svc_state "$svc")
    echo "   $line"
    case "$line" in
      *" running healthy"|*" running no-healthcheck") ;;
      *) bad=1 ;;
    esac
  done
  return $bad
}

run_py() {  # run_py <MODE>: postcheck.py inside the backend container (read-only); prints its output
  dc_run exec -T -i -e SITE="$SITE" -e MODE="$1" -e EXPECT_SHA="$FULL" -e PUBLIC_HTTP_PORT="$PUBLIC_HTTP_PORT" backend \
    bash -c 'cd /home/frappe/frappe-bench/sites && exec /home/frappe/frappe-bench/env/bin/python -I -' \
    < "$REFRESH_DIR/postcheck.py"
}

run_fixtures() {  # run_fixtures: fixtures.py inside the backend container; output to $SNAP/fixtures.out
  dc_run exec -T -i -e SITE="$SITE" backend \
    bash -c 'cd /home/frappe/frappe-bench/sites && exec /home/frappe/frappe-bench/env/bin/python -I -' \
    < "$REFRESH_DIR/fixtures.py" > "$SNAP/fixtures.out" 2>&1
}

manifest_is_one_json_line() {  # manifest_is_one_json_line <file>: exactly one line and valid JSON object via python3 -I (the script's JSON tool); fails closed without it
  [ "$(wc -l < "$1" | tr -d ' ')" = 1 ] || return 1
  # Requires exactly one JSON value and that value to be an object: NaN, Infinity and -Infinity are refused, and a second value (concatenated objects) or an array is refused.
  if python3 -I -c 'import sys' >/dev/null 2>&1; then
    python3 -I -c '
import json, sys
def _refuse(token):
    raise ValueError("non-finite JSON constant: " + token)
with open(sys.argv[1], encoding="utf-8") as fh:
    value = json.loads(fh.read(), parse_constant=_refuse)
if not isinstance(value, dict):
    raise SystemExit(1)
' "$1" >/dev/null 2>&1
  else
    return 1  # no jq fallback: some jq builds accept NaN/Infinity, so without python3 the manifest is refused
  fi
}

extract_fixture_manifest() {  # extract_fixture_manifest <dest>: writes <dest> from fixtures.out (exactly one @@MANIFEST@@ line, valid one-line JSON); fails otherwise
  local dest="$1" tmp="$1.tmp"
  if ! sed -n 's/^@@MANIFEST@@//p' "$SNAP/fixtures.out" > "$tmp" || ! manifest_is_one_json_line "$tmp"; then
    rm -f "$tmp"
    return 1
  fi
  mv -f "$tmp" "$dest"
}

cid_of() {  # cid_of <service>: the service's container id (stopped one-shots included); prints nothing when absent
  dc_run ps -a -q "$1" 2>/dev/null | head -n 1 || true
}

live_app_source() {  # prints the ACC bind-mount source the running backend uses now; fails (prints nothing) when it cannot be read
  local cid src
  cid=$(cid_of backend)
  [ -n "$cid" ] || return 1
  src=$(docker inspect "$cid" --format '{{range .Mounts}}{{if eq .Destination "'"$MOUNT_TARGET"'"}}{{.Source}}{{end}}{{end}}') || return 1
  printf '%s\n' "$src"
}

record_prev_src() {  # PREV_SRC is the rollback target: read before any change, and refuse when it cannot be verified
  PREV_SRC=$(live_app_source) || PREV_SRC=""
  [ -n "$PREV_SRC" ] || gate "cannot determine the live backend's ACC bind-mount source; refusing before any change"
}

warn_if_prev_is_target() {  # PREV_SRC equal to NEW_SRC: the live backend already runs the target; warn, never refuse
  if [ -n "$PREV_SRC" ] && [ "$PREV_SRC" = "$NEW_SRC" ]; then
    warn "live backend already mounts the target release; the rollback snapshot will name the target. Use the snapshot from the run that first changed the overlay"
  fi
  return 0
}

mount_ok() {  # mount_ok <service>: 0 when the service's container bind-mounts the release tree
  local cid src
  cid=$(cid_of "$1")
  [ -n "$cid" ] || return 1
  src=$(docker inspect "$cid" --format '{{range .Mounts}}{{if eq .Destination "'"$MOUNT_TARGET"'"}}{{.Source}}{{end}}{{end}}' 2>/dev/null) || true
  [ "$src" = "$NEW_SRC" ]
}

intended_image_ref() {  # intended_image_ref <service>: the image reference compose configures (not the running container)
  dc_run config --format json | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["services"][sys.argv[1]]["image"])' "$1"
}

service_image_ok() {  # service_image_ok <service>: 0 when its container runs the image ID the configured reference resolves to
  local svc="$1" ref want cid got
  ref=$(intended_image_ref "$svc" 2>/dev/null) || ref=""
  [ -n "$ref" ] || return 1
  want=$(docker image inspect --format '{{.Id}}' "$ref" 2>/dev/null) || want=""
  [ -n "$want" ] || return 1
  cid=$(cid_of "$svc")
  [ -n "$cid" ] || return 1
  got=$(docker inspect "$cid" --format '{{.Image}}' 2>/dev/null) || got=""
  [ "$got" = "$want" ]
}

assert_images() {  # post-refresh gate: every app-image service must run its intended image ID; prints each mismatch
  local svc ref want cid got bad=0
  for svc in "${IMAGE_SERVICES[@]}"; do
    if service_image_ok "$svc"; then
      say "   image $svc: running the intended image"
      continue
    fi
    ref=$(intended_image_ref "$svc" 2>/dev/null) || ref="?"
    cid=$(cid_of "$svc")
    got=""
    if [ -n "$cid" ]; then got=$(docker inspect "$cid" --format '{{.Image}}' 2>/dev/null) || got=""; fi
    want=$(docker image inspect --format '{{.Id}}' "$ref" 2>/dev/null) || want=""
    warn "image mismatch: $svc runs ${got:-no container}, its configured image $ref is ${want:-unresolved}"
    bad=1
  done
  return $bad
}

frontend_base_url() {  # ACC_FRONTEND_URL, else the host address compose publishes for the frontend's port 8080
  local hp
  if [ -n "${ACC_FRONTEND_URL:-}" ]; then printf '%s\n' "$ACC_FRONTEND_URL"; return 0; fi
  hp=$(timeout "$FRONT_DISCOVERY_MAX_TIME" "$DC" "${HDR_OVERLAY_ARGS[@]}" port "$FRONT_SERVICE" 8080 2>/dev/null | head -n 1 | tr -d '\r') || true
  [ -n "$hp" ] || return 1
  printf 'http://%s\n' "${hp/0.0.0.0/127.0.0.1}"
}

check_health_settings() {  # the frontend gate's inputs: attempts and max time are positive integers, interval is 0 or more
  local ok=0
  [[ "$FRONT_HEALTH_ATTEMPTS" =~ ^[1-9][0-9]*$ ]] || { warn "FRONT_HEALTH_ATTEMPTS must be a positive integer (is '$FRONT_HEALTH_ATTEMPTS')"; ok=1; }
  [[ "$FRONT_HEALTH_MAX_TIME" =~ ^[1-9][0-9]*$ ]] || { warn "FRONT_HEALTH_MAX_TIME must be a positive integer (is '$FRONT_HEALTH_MAX_TIME')"; ok=1; }
  [[ "$FRONT_HEALTH_INTERVAL" =~ ^(0|[1-9][0-9]*)$ ]] || { warn "FRONT_HEALTH_INTERVAL must be a non-negative integer (is '$FRONT_HEALTH_INTERVAL')"; ok=1; }
  [[ "$FRONT_DISCOVERY_MAX_TIME" =~ ^[1-9][0-9]*$ ]] || { warn "FRONT_DISCOVERY_MAX_TIME must be a positive integer (is '$FRONT_DISCOVERY_MAX_TIME')"; ok=1; }
  return $ok
}

frontend_health_gate() {  # /login and /api/method/ping must both return 200 through the frontend, each with curl exit 0
  local base="" code_login="" code_ping="" rc_login=0 rc_ping=0 i
  check_health_settings || return 1
  if [ "$DRY" = 1 ]; then
    printf '  [dry-run] frontend health: /login and /api/method/ping must return 200 (at most %s attempts, %s s apart)\n' \
      "$FRONT_HEALTH_ATTEMPTS" "$FRONT_HEALTH_INTERVAL"
    return 0
  fi
  for i in $(seq 1 "$FRONT_HEALTH_ATTEMPTS"); do
    # A failed address lookup is simply retried on the next attempt, so one slow lookup cannot fail the gate alone.
    if [ -z "$base" ]; then base=$(frontend_base_url) || base=""; fi
    if [ -n "$base" ]; then
      rc_login=0; code_login=$(curl -s -o /dev/null -w '%{http_code}' --max-time "$FRONT_HEALTH_MAX_TIME" "$base/login") || rc_login=$?
      rc_ping=0; code_ping=$(curl -s -o /dev/null -w '%{http_code}' --max-time "$FRONT_HEALTH_MAX_TIME" "$base/api/method/ping") || rc_ping=$?
      if [ "$rc_login" = 0 ] && [ "$code_login" = 200 ] && [ "$rc_ping" = 0 ] && [ "$code_ping" = 200 ]; then
        say "   frontend $base: /login 200, /api/method/ping 200 (attempt $i of $FRONT_HEALTH_ATTEMPTS)"
        return 0
      fi
    fi
    if [ "$i" -lt "$FRONT_HEALTH_ATTEMPTS" ]; then sleep "$FRONT_HEALTH_INTERVAL"; fi
  done
  if [ -z "$base" ]; then
    warn "cannot find the frontend's published address after $FRONT_HEALTH_ATTEMPTS attempts (each lookup at most $FRONT_DISCOVERY_MAX_TIME s); set ACC_FRONTEND_URL"
    return 1
  fi
  warn "frontend $base: /login $code_login (curl exit $rc_login), /api/method/ping $code_ping (curl exit $rc_ping) after $FRONT_HEALTH_ATTEMPTS attempts"
  return 1
}

overlay_edit() {  # overlay_edit <src> <dst> <new-source>: write dst = src with its ACC app source line set to new-source
  python3 -I - "$1" "$2" "$3" <<'PY'
import os
import re
import shutil
import sys

src, dst, new = sys.argv[1:4]
text = open(src, encoding="utf-8").read()
# Exactly one overlay line may name the ACC app: the legacy app/ dir or a release tree's apps/ai_call_center.
line_re = re.compile(r"^([ \t]*source:[ \t]*)(\S+)([ \t]*)$", re.M)
legacy = re.compile(r"/app/ai_call_center$")
release = re.compile(r"/releases/[^/]+/apps/ai_call_center$")
hits = [m for m in line_re.finditer(text) if legacy.search(m.group(2)) or release.search(m.group(2))]
if len(hits) != 1:
    sys.exit(f"refusing: expected exactly one overlay source line for the ACC app (legacy app/ or releases/<sha>/apps/ai_call_center), found {len(hits)}")
m = hits[0]
if new:
    text = text[: m.start()] + m.group(1) + new + m.group(3) + text[m.end():]
tmp = dst + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    fh.write(text)
if os.path.abspath(dst) == os.path.abspath(src):
    shutil.copymode(src, tmp)  # in place: keep the mode only, so the rewritten overlay's mtime records the repoint
else:
    shutil.copystat(src, tmp)  # snapshot copy: keeps mode and mtime, as cp -p did
os.replace(tmp, dst)
PY
}

snapshot_overlay_before() {  # rollback copy, taken BEFORE repoint_overlay; its app source is the previously live one
  local dst="$SNAP/compose.acc-demo.yaml.before"
  if [ "$DRY" = 1 ]; then
    printf '  [dry-run] save the overlay as %s with its app source set to the live source %s\n' "$dst" "${PREV_SRC:-(as found)}"
    return 0
  fi
  overlay_edit "$COMPOSE_FILE" "$dst" "$PREV_SRC"
  say "   overlay snapshot $dst (app source ${PREV_SRC:-as found})"
}

repoint_overlay() {  # rewrites the overlay's single ACC app source line to the release tree (legacy or release layout)
  if grep -qF "source: $NEW_SRC" "$COMPOSE_FILE"; then
    say "   overlay already points at the release"
  elif [ "$DRY" = 1 ]; then
    printf '  [dry-run] edit the one ACC app source line of %s to "source: %s"\n' "$COMPOSE_FILE" "$NEW_SRC"
  else
    overlay_edit "$COMPOSE_FILE" "$COMPOSE_FILE" "$NEW_SRC"
    say "   overlay repointed to $NEW_SRC"
  fi
}

configurator_exited_zero() {  # the one-shot ran to completion: its last container is stopped with exit code 0
  local cid st
  cid=$(cid_of "$CONFIG_SERVICE")
  [ -n "$cid" ] || return 1
  st=$(docker inspect "$cid" --format '{{.State.Status}} {{.State.ExitCode}}') || return 1
  [ "$st" = "exited 0" ]
}

svc_running() {  # svc_running <service>: its container is running now
  local cid st
  cid=$(cid_of "$1")
  [ -n "$cid" ] || return 1
  st=$(docker inspect "$cid" --format '{{.State.Status}}') || return 1
  [ "$st" = running ]
}

recreate_app_services() {  # configurator (one-shot), app services, then frontend, then the frontend health gate
  act dc_run up -d --no-deps --force-recreate "$CONFIG_SERVICE" || fail_changed "configurator recreate failed (docker compose up)"
  if [ "$DRY" = 0 ]; then
    local cid rc=0 code=""
    cid=$(cid_of "$CONFIG_SERVICE")
    [ -n "$cid" ] || fail_changed "configurator container not found after its recreate"
    # One-shot: never waited on as healthy. docker wait is bounded by timeout; it must exit 0.
    code=$(timeout 300 docker wait "$cid") || rc=$?
    if [ "$rc" = 124 ]; then fail_changed "configurator did not finish within 300 s (see docker logs $cid)"; fi
    if [ "$rc" != 0 ] || [ "$code" != 0 ]; then fail_changed "configurator exited with status ${code:-unknown} (see docker logs $cid)"; fi
    say "   configurator ran and exited 0"
  fi
  act dc_run up -d --no-deps --force-recreate --wait "${APP_SERVICES[@]}" || fail_changed "app services (${APP_SERVICES[*]}) recreate failed"
  act dc_run up -d --no-deps --force-recreate --wait "$FRONT_SERVICE" || fail_changed "$FRONT_SERVICE recreate failed"
  frontend_health_gate || fail_changed "frontend health check failed: /login or /api/method/ping is not 200 through the frontend"
}

converge_app_services() {  # step d: recreate the app stack unless every check says it already runs the release; then the frontend
  local all_current=1 svc
  for svc in "${MOUNT_SERVICES[@]}"; do mount_ok "$svc" || all_current=0; done
  for svc in "${IMAGE_SERVICES[@]}"; do service_image_ok "$svc" || all_current=0; done
  if [ "${FLOW_LAYER:-0}" = 1 ]; then  # a missing flow-runtime mount forces the recreate (Flow, deploy/README.md section 14)
    for svc in "${FLOW_APP_SERVICES[@]}"; do
      [ "$(flow_mount_volume "$svc" "$FLOW_MOUNT")" = "${PROJECT}_flow-runtime" ] || all_current=0
    done
  fi
  configurator_exited_zero || all_current=0
  for svc in "${APP_SERVICES[@]}"; do svc_running "$svc" || all_current=0; done
  if [ "$DRY" = 1 ] || [ "$all_current" = 0 ]; then
    recreate_app_services
    return 0
  fi
  say "   all services already run the release on their intended images; skipping the app-service recreate"
  # nginx resolves the backend and websocket upstreams once, at its start: restart the frontend on every current-stack run too,
  # so a partial earlier run cannot leave it on stale upstream addresses
  act dc_run up -d --no-deps --force-recreate --wait "$FRONT_SERVICE" || fail_changed "$FRONT_SERVICE recreate failed"
  frontend_health_gate || fail_changed "frontend health check failed after the $FRONT_SERVICE recreate: /login or /api/method/ping is not 200 through the frontend"
}

realtime_plan() {  # realtime_plan common|site: settings that differ (deploy/README.md section 11), one "<scope> <key> <value>" line each; read-only
  if [ "$1" = common ]; then
    dc_run exec -T backend cat /home/frappe/frappe-bench/sites/common_site_config.json | python3 -I "$REALTIME_CONF" plan-common
  else
    dc_run exec -T backend cat "/home/frappe/frappe-bench/sites/$SITE/site_config.json" | python3 -I "$REALTIME_CONF" plan-site "$PUBLIC_HTTP_PORT"
  fi
}

apply_realtime_common() {  # step d, after the recreate: common webserver_host/webserver_port; a change recreates websocket, then frontend
  local plan scope key value
  if [ "$DRY" = 1 ] && [ ! -r "$REALTIME_CONF" ]; then
    printf '  [dry-run] realtime settings not planned: %s is missing\n' "$REALTIME_CONF"
    return 0
  fi
  plan=$(realtime_plan common) || fail_changed "cannot read common_site_config.json for the realtime settings"
  if [ -z "$plan" ]; then
    say "   realtime: common webserver_host and webserver_port already set"
    return 0
  fi
  while read -r scope key value; do
    case "$scope $key" in
      "common webserver_host") act dc_run exec -T backend bench set-config -g "$key" "$value" || fail_changed "bench set-config -g $key failed" ;;
      "common webserver_port") act dc_run exec -T backend bench set-config -gp "$key" "$value" || fail_changed "bench set-config -gp $key failed" ;;
      *) fail_changed "unexpected realtime setting: $scope $key" ;;
    esac
  done <<< "$plan"
  say "   realtime: common webserver_host and webserver_port written; recreating websocket (it reads them only at its start), then $FRONT_SERVICE"
  act dc_run up -d --no-deps --force-recreate --wait websocket || fail_changed "websocket recreate failed after the realtime settings"
  act dc_run up -d --no-deps --force-recreate --wait "$FRONT_SERVICE" || fail_changed "$FRONT_SERVICE recreate failed after the realtime settings"
  frontend_health_gate || fail_changed "frontend health check failed after the realtime settings"
}

public_http_port() {  # the host port compose publishes for the frontend's port 8080; fails (prints nothing) when unknown
  local hp
  hp=$(timeout "$FRONT_DISCOVERY_MAX_TIME" "$DC" "${HDR_OVERLAY_ARGS[@]}" port "$FRONT_SERVICE" 8080 2>/dev/null | head -n 1 | tr -d '\r') || true
  [ -n "$hp" ] || return 1
  printf '%s\n' "${hp##*:}"
}

apply_realtime_site() {  # step d, after apply_realtime_common, before migrate (it clears the cached boot info): the site's socketio_port
  local plan scope key value
  if [ "$DRY" = 1 ] && [ ! -r "$REALTIME_CONF" ]; then
    printf '  [dry-run] realtime settings not planned: %s is missing\n' "$REALTIME_CONF"
    return 0
  fi
  PUBLIC_HTTP_PORT=$(public_http_port) || PUBLIC_HTTP_PORT=""
  if [ -z "$PUBLIC_HTTP_PORT" ]; then
    warn "cannot find the port compose publishes for $FRONT_SERVICE; the site's socketio_port is not managed (deploy/README.md section 11)"
    return 0
  fi
  plan=$(realtime_plan site) || fail_changed "cannot plan the site's socketio_port for the published port '$PUBLIC_HTTP_PORT'"
  if [ -z "$plan" ]; then
    say "   realtime: site socketio_port already right for the published port $PUBLIC_HTTP_PORT (none is needed on 80 or 443)"
    return 0
  fi
  read -r scope key value <<< "$plan"
  [ "$scope $key" = "site socketio_port" ] || fail_changed "unexpected realtime setting: $scope $key"
  act dc_run exec -T backend bench --site "$SITE" set-config -p socketio_port "$value" || fail_changed "bench set-config socketio_port failed"
  say "   realtime: site socketio_port set to $value (the published HTTP port); the migrate below clears the cached boot info"
}

verdict() {  # verdict <postcheck output>: 0 when the @@JSON@@ line says ok; prints the failing checks
  python3 -I -c '
import json, sys
lines = [l[len("@@JSON@@"):] for l in open(sys.argv[1], encoding="utf-8") if l.startswith("@@JSON@@")]
if not lines:
    print("no postcheck output")
    sys.exit(1)
data = json.loads(lines[-1])
for c in data.get("checks", []):
    if not c["ok"]:
        print("FAILED: " + c["check"] + (" :: " + c["detail"] if c["detail"] else ""))
sys.exit(0 if data.get("ok") is True else 1)
' "$1"
}

scheduler_check() {  # bench scheduler status must say running; disabled, paused or inactive fails
  local out="$SNAP/scheduler-status.txt"
  if [ "$DRY" = 1 ]; then
    printf '  [dry-run] %s exec -T backend bench --site %s scheduler status (must report running)\n' "$DC" "$SITE"
    return 0
  fi
  dc_run exec -T backend bench --site "$SITE" scheduler status > "$out" 2>&1 || true
  if grep -Eiq 'disabled|paused|inactive' "$out"; then return 1; fi
  grep -Eiq '(^|[^a-z])(running|active|enabled)([^a-z]|$)' "$out" || return 1  # Frappe 16 wording: "Scheduler is enabled for site ..."
  say "   scheduler: $(tail -n 1 "$out" | tr -d '\r')"
}

agent_tz_parity() {  # reads only the AGENT_BUSINESS_TIMEZONE key of agent.env (a zone name, not a secret)
  local f="$SECRETS/agent.env" v=""
  if [ ! -r "$f" ]; then say "   AGENT_BUSINESS_TIMEZONE: $f not readable; parity not checked"; return 0; fi
  v=$(awk -F= '$1 == "AGENT_BUSINESS_TIMEZONE" {v = $2} END {print v}' "$f" | tr -d "\"' \r")
  if [ -z "$v" ]; then
    say "   AGENT_BUSINESS_TIMEZONE: not set in the Hub's agent.env; the worker default applies (America/Jamaica, decision 2026-12-02); parity by default only"
  elif [ "$v" = "America/Jamaica" ]; then
    say "   AGENT_BUSINESS_TIMEZONE=America/Jamaica: parity OK"
  else
    warn "AGENT_BUSINESS_TIMEZONE=$v differs from America/Jamaica"
  fi
}

n8n_preflight() {  # read-only; checks presence and mode only, never prints a value
  if [ ! -f "$SECRETS/n8n-signing.secret" ]; then
    gate "missing $SECRETS/n8n-signing.secret: run gen-secrets.sh first (owner-attended)"
    return 0
  fi
  local mode
  mode=$(stat -c '%a' "$SECRETS/n8n-signing.secret")
  [ "$mode" = 600 ] || gate "n8n-signing.secret must be mode 600 (is $mode)"
  if ! python3 -I -c '
import sys
key = ""
for line in open(sys.argv[1], encoding="utf-8"):
    if line.startswith("N8N_ENCRYPTION_KEY="):
        key = line.split("=", 1)[1].strip()
sys.exit(0 if len(key) >= 32 else 1)
' "$SECRETS/compose.env"; then
    gate "N8N_ENCRYPTION_KEY must be defined in secrets/compose.env (it is reused, not generated)"
  fi
  if [ -z "$(docker images --digests --format '{{.Repository}} {{.Digest}}' n8nio/n8n | awk -v d="$N8N_DIGEST" '$2 == d')" ]; then
    gate "the pinned n8n image digest is not present locally (pull_policy is never)"
  fi
  say "   n8n preflight: signing secret present (mode 600); encryption key present in compose.env (value not printed); image digest present"
}

n8n_checks() {  # after start: key equals compose.env (compared inside python, never printed), timezone, health
  local cid
  cid=$(dc_run ps -q n8n) || true
  if [ -z "$cid" ]; then warn "n8n container not found"; return 1; fi
  docker inspect "$cid" --format '{{range .Config.Env}}{{println .}}{{end}}' | python3 -I -c '
import sys
env = {}
for line in sys.stdin:
    line = line.rstrip("\n")
    if "=" in line:
        name, value = line.split("=", 1)
        env[name] = value
want = ""
for line in open(sys.argv[1], encoding="utf-8"):
    if line.startswith("N8N_ENCRYPTION_KEY="):
        want = line.split("=", 1)[1].strip()
same = bool(want) and env.get("N8N_ENCRYPTION_KEY") == want
tz = env.get("GENERIC_TIMEZONE", "")
print("n8n: N8N_ENCRYPTION_KEY equals the secrets/compose.env value: " + ("yes" if same else "NO"))
print("n8n: GENERIC_TIMEZONE=" + tz)
sys.exit(0 if same and tz == "America/Jamaica" else 1)
' "$SECRETS/compose.env"
}

take_backup() {  # take_backup <dest-dir>: a NEW bench backup with files, copied out with SHA256SUMS; sets LAST_BASE
  local dest="$1" suffix CID NEWDB
  if [ "$DRY" = 1 ]; then
    printf '  [dry-run] %s exec -T backend bench --site %s backup --with-files\n' "$DC" "$SITE"
    printf '  [dry-run] copy the newest set (database.sql.gz, files.tar, private-files.tar, site_config_backup.json) to %s with SHA256SUMS (mode 600)\n' "$dest"
    LAST_BASE="<backup-set-base>"
    return 0
  fi
  umask 077
  mkdir -p "$dest"
  chmod 700 "$dest"
  dc_run exec -T backend bench --site "$SITE" backup --with-files
  NEWDB=$(dc_run exec -T backend bash -c "ls -1 $BENCH_BACKUPS/*-database.sql.gz | sort | tail -n 1" | tr -d '\r')
  LAST_BASE=$(basename "$NEWDB" -database.sql.gz)
  CID=$(dc_run ps -q backend)
  [ -n "$CID" ] || die "backend container not found"
  for suffix in database.sql.gz files.tar private-files.tar site_config_backup.json; do
    docker cp "$CID:$BENCH_BACKUPS/$LAST_BASE-$suffix" "$dest/$LAST_BASE-$suffix"
  done
  (cd "$dest" && sha256sum "$LAST_BASE"-* > SHA256SUMS && chmod 600 "$LAST_BASE"-* SHA256SUMS)
  say "   backup set $LAST_BASE in $dest; SHA256SUMS sha256=$(sha256sum "$dest/SHA256SUMS" | cut -d' ' -f1)"
}

rollback_help() {
  # Every argument is shell-quoted with printf %q, so the printed commands survive spaces in paths.
  local dcq hq="" nq a
  dcq=$(printf "%q" "$DC")
  nq=$(printf "%q" "$N8N_OVERRIDE")
  if [ "${#HDR_OVERLAY_ARGS[@]}" -gt 0 ]; then for a in "${HDR_OVERLAY_ARGS[@]}"; do hq+="$(printf "%q " "$a")"; done; fi
  printf '\n================ ROLLBACK (not run; step 2 needs owner approval) ================\n'
  printf 'Pre-refresh snapshot: %s   (baseline: %s)\n' "$SNAP" "${BASELINE_DIR:-not taken yet}"
  # The Flow steps come first, while dc.sh still has the flow-server layer (only when the layer is in use).
  if [ "${FLOW_LAYER:-0}" = 1 ]; then
    flow_rollback_text
    printf 'OVERLAY steps (after the Flow steps):\n'
  fi
  cat <<EOF
1. Repoint the overlay to the previously live app source and recreate the same services. Paste it as ONE block: the subshell stops at the first failed step, so no service starts before the configurator has exited 0.
     (
       set -euo pipefail
       cp -p "$SNAP/compose.acc-demo.yaml.before" "$COMPOSE_FILE"
       $dcq $hq config -q
       $dcq $hq up -d --no-deps --force-recreate $CONFIG_SERVICE
       CFG=\$($dcq $hq ps -a -q $CONFIG_SERVICE | head -n 1)
       [ -n "\$CFG" ]
       CODE=\$(timeout 300 docker wait "\$CFG")   # the one-shot configurator must exit 0 within 300 s
       [ "\$CODE" = 0 ]
       $dcq $hq up -d --no-deps --force-recreate --wait ${APP_SERVICES[*]}
       $dcq $hq up -d --no-deps --force-recreate --wait $FRONT_SERVICE
       BASE=\$(timeout 30 $dcq $hq port $FRONT_SERVICE 8080 | head -n 1 | tr -d '\r' | sed 's#^0\.0\.0\.0#127.0.0.1#; s#^#http://#')
       [ -n "\$BASE" ]
       CODE=\$(curl -s -o /dev/null -w '%{http_code}' --max-time $FRONT_HEALTH_MAX_TIME "\$BASE/login")   # expect 200
       [ "\$CODE" = 200 ]
       CODE=\$(curl -s -o /dev/null -w '%{http_code}' --max-time $FRONT_HEALTH_MAX_TIME "\$BASE/api/method/ping")   # expect 200
       [ "\$CODE" = 200 ]
     )
   The previous app source ${PREV_SRC:-(not recorded)} is never modified by this script.
2. Only if migrate ran and the data must go back (DESTRUCTIVE: overwrites the site database and removes the fixtures):
     CID=\$($dcq $hq ps -q backend)
     docker cp "$SNAP/$PRE_BASE-database.sql.gz" "\$CID:$BENCH_BACKUPS/"
     docker cp "$SNAP/$PRE_BASE-files.tar" "\$CID:$BENCH_BACKUPS/"
     docker cp "$SNAP/$PRE_BASE-private-files.tar" "\$CID:$BENCH_BACKUPS/"
     $dcq $hq exec -T backend bench --site $SITE restore $BENCH_BACKUPS/$PRE_BASE-database.sql.gz \\
       --with-public-files $BENCH_BACKUPS/$PRE_BASE-files.tar --with-private-files $BENCH_BACKUPS/$PRE_BASE-private-files.tar --force
     then repeat step 1.
3. n8n only (its data volume is kept): $dcq $hq -f $nq stop n8n
Never run: "$DC" down -v, or any command that removes volumes.
==============================================================================
EOF
}

fail_changed() {  # a failure after the first change: print the rollback procedure, then stop
  rollback_help
  die "$@"
}

write_evidence() {  # write_evidence: one evidence file, names, versions, digests and results; no secret values
  local ev="$EVIDENCE_DIR/refresh-$TS.txt" mem1
  mem1=$(mem_mib MemAvailable)
  umask 077
  mkdir -p "$EVIDENCE_DIR"
  python3 -I - "$FINAL_OUT" "$ev" "$TS" "$FULL" "$LIVE_FULL" "$SNAP" "$BASELINE_DIR" "$MEM_AVAIL" "$SWAP_USED" \
    "$WITH_FIXTURES" "$WITH_N8N" "$ACCEPT_DIVERGENCE" "$RESET_KEYS" "$mem1" <<'PY'
import hashlib
import json
import pathlib
import sys

(final_out, ev, ts, target, live, snap, baseline, mem0, swap0, fixtures, n8n, accept, reset, mem1) = sys.argv[1:15]
data = {}
for line in open(final_out, encoding="utf-8"):
    if line.startswith("@@JSON@@"):
        data = json.loads(line[len("@@JSON@@"):])
state = data.get("state", {})
out = []
add = out.append
yn = lambda v: "yes" if v == "1" else "no"
add(f"acc-demo Hub refresh evidence ({ts} UTC)")
add("")
add("Target")
add(f"  deployed SHA (full): {target}")
add(f"  REVISION marker on the mounted tree: {state.get('revision_marker')}")
add(f"  live revision before the refresh: {live}")
add(f"  divergence accepted (--accept-divergence): {yn(accept)}")
add(f"  reset-safety keys set (--set-reset-keys): {yn(reset)}")
add(f"  fixtures created (--with-fixtures): {yn(fixtures)}")
add(f"  n8n started (--with-n8n): {yn(n8n)}")
add("")
add("Versions (from the mounted tree and the site)")
for app, version in sorted(state.get("versions", {}).items()):
    add(f"  {app}: {version}")
add("")
add("Images (dc.sh config --images; digests where pinned)")
images = pathlib.Path(snap, "images.txt")
for line in (images.read_text(encoding="utf-8").splitlines() if images.exists() else ["(not captured)"]):
    add(f"  {line}")
add("  n8n (compose.n8n.override.yaml): n8nio/n8n:2.48.4@sha256:63bdcfdea7e0d21152a7ad8f62e6622658c5eae3835e7515dbd9b610cdb76111")
add("")
add("Final gate (postcheck)")
add(f"  mode: {data.get('mode')}, ok: {data.get('ok')}")
for c in data.get("checks", []):
    detail = f" :: {c['detail']}" if c.get("detail") else ""
    add(f"  [{'ok' if c['ok'] else 'FAILED'}] {c['check']}{detail}")
add("")
add("Time zone, mail, recipients and flags")
add(f"  System Settings time zone: {state.get('time_zone')}")
add(f"  mute_emails: {state.get('mute_emails')}; enabled outgoing Email Accounts: {len(state.get('outgoing_email_accounts', []))}")
add(f"  allow_tests: {state.get('allow_tests')}; developer_mode: {state.get('developer_mode')}")
add(f"  delivery enabled (AI Automation Settings): {state.get('delivery_enabled')}; Group E rows E2E-13, E2E-23, E2E-36 pending")
add("")
sched = pathlib.Path(snap, "scheduler-status.txt")
add("Scheduler")
add("  " + (sched.read_text(encoding="utf-8").strip().splitlines() or ["(not captured)"])[-1])
add("")
add("Memory (MiB)")
add(f"  MemAvailable before: {mem0}; swap used before: {swap0}; MemAvailable after: {mem1}")
add("")
ps = pathlib.Path(snap, "ps-final.txt")
add("Services (docker compose ps: service, state, status)")
for line in (ps.read_text(encoding="utf-8").splitlines() if ps.exists() else ["(not captured)"]):
    add(f"  {line}")
add("")
add("Backup sets (file names and sha256 only)")
for label, directory in (("pre-refresh", snap), ("baseline", baseline)):
    sums = pathlib.Path(directory, "SHA256SUMS") if directory else None
    if sums and sums.exists():
        add(f"  {label}: {directory}")
        add(f"    sha256 of SHA256SUMS: {hashlib.sha256(sums.read_bytes()).hexdigest()}")
        for line in sums.read_text(encoding="utf-8").splitlines():
            digest, name = line.split(None, 1)
            add(f"    {digest}  {name.strip()}")
add("")
add("Not covered by this file (owner-attended; see deploy/README.md)")
add("  API keys for the supervisor and the MIS user (generated after the baseline, delivered by popup or secret file)")
add("  n8n owner account, Data Tables, credentials, workflow import and activation (UI steps)")
add("  the Group E acceptance itself, and any change to delivery enabled")
pathlib.Path(ev).write_text("\n".join(out) + "\n", encoding="utf-8")
print("evidence written: " + ev)
PY
  printf "Flow\n  %s\n" "${FLOW_EVIDENCE:-flow: not evaluated}" >> "$ev"
  chmod 600 "$ev"
}

build_release_tree() {  # build_release_tree <FULL> <REL>: keep a verified tree, else build it (step b)
  local full="$1" rel="$2" src="$2/apps/ai_call_center"
  if [ -f "$rel/MANIFEST.sha256" ] && (cd "$src" && sha256sum --check --quiet "$rel/MANIFEST.sha256") 2>/dev/null; then
    say "   release already built and verified; skipping"
    return 0
  fi
  rm -rf "$rel.partial"
  (
    # umask 022 for this tree only, in its own subshell: the container's user must be able to read it (P-124).
    # The caller's umask (077) stays for the backup, the snapshots and the evidence.
    umask 022
    mkdir -p "$rel.partial"
    git -C "$REPO" archive --format=tar "$full" apps/ai_call_center | tar -x -C "$rel.partial"
    printf '%s\n' "$full" > "$rel.partial/apps/ai_call_center/REVISION"
    (cd "$rel.partial/apps/ai_call_center" && find . -type f ! -name MANIFEST.sha256 -print0 | sort -z | xargs -0 sha256sum | sed 's#  \./#  #') > "$rel.partial/MANIFEST.sha256"
  )
  rm -rf "$rel"
  mv "$rel.partial" "$rel"
  (cd "$src" && sha256sum --check --quiet "$rel/MANIFEST.sha256")
  say "   built and verified: $(wc -l < "$rel/MANIFEST.sha256") files"
}

release_tree_readable() {  # release_tree_readable <REL>: set u=rwX,go=rX on the tree and prove it (P-124), before any recreate
  local rel="$1" releases found bad
  releases="$(dirname "$rel")"
  # A find that fails is a failed check, never "nothing found": its status is tested, not the empty output.
  found="$(find "$releases" -maxdepth 0 ! -perm -o=x)" || die "cannot inspect the releases folder $releases. The running stack has not been changed."
  if [ -n "$found" ]; then
    die "the releases folder $releases is not searchable by other users, so the container user cannot reach the release tree. Make it searchable (chmod o+x) and rerun. The running stack has not been changed."
  fi
  chmod -R u=rwX,go=rX "$rel" || die "cannot set readable modes on $rel. The running stack has not been changed."
  # Both tests are grouped, so -print applies to a directory that lacks o+rx as well as to a file that lacks o+r.
  bad="$(find "$rel" \( \( -type d ! -perm -o=rx \) -o \( ! -type d ! -perm -o=r \) \) -print)" || die "cannot inspect the release tree $rel. The running stack has not been changed."
  if [ -n "$bad" ]; then
    die "release tree $rel has entries the container user cannot read or search (first: $(printf '%s\n' "$bad" | sed -n 1p)). The running stack has not been changed."
  fi
}

# Test hook: ACC_REFRESH_SOURCE_ONLY=1 stops here, after the function definitions, so tests can call the helpers.
if [ "${ACC_REFRESH_SOURCE_ONLY:-0}" = 1 ]; then return 0 2>/dev/null || exit 0; fi

# ---- 0. preflights: read-only, before any change ------------------------------------------------------------------
say "mode: $([ "$DRY" = 1 ] && echo DRY-RUN || echo EXECUTE) target=$SHA site=$SITE memfloor=${MEM_FLOOR_MIB}MiB accept_divergence=$ACCEPT_DIVERGENCE reset_keys=$RESET_KEYS fixtures=$WITH_FIXTURES n8n=$WITH_N8N"
if [ "$DRY" = 0 ]; then
  exec 9>"$REFRESH_DIR/.refresh.lock"
  flock -n 9 || die "another refresh holds $REFRESH_DIR/.refresh.lock"
fi
# Read-only: the app source the running backend mounts now. It is the rollback target, recorded before any change.
record_prev_src
LIVE_APP="${PREV_SRC:-$ACC/app/ai_call_center}"

say "0) preflights (read-only; nothing changes before the gates pass)"
check_health_settings || gate "invalid FRONT_HEALTH_* setting (see above); nothing was changed"
[ -r "$REALTIME_CONF" ] || gate "missing $REALTIME_CONF: copy deploy/lib/realtime_conf.py next to postcheck.py (deploy/README.md section 8); nothing was changed"
[ -r "$FLOW_LIB" ] || die "missing $FLOW_LIB: copy deploy/lib/flow_cutover.sh next to postcheck.py (deploy/README.md section 8); nothing was changed"
# shellcheck source=/dev/null
source "$FLOW_LIB"
MEM_AVAIL=$(mem_mib MemAvailable)
SWAP_TOTAL=$(mem_mib SwapTotal)
SWAP_FREE=$(mem_mib SwapFree)
SWAP_USED=$((SWAP_TOTAL - SWAP_FREE))
say "   memory: MemAvailable=${MEM_AVAIL} MiB, swap used ${SWAP_USED} of ${SWAP_TOTAL} MiB (floor ${MEM_FLOOR_MIB} MiB, warn below ${MEM_WARN_MIB} MiB)"
if [ "$MEM_AVAIL" -lt "$MEM_FLOOR_MIB" ]; then gate "MemAvailable ${MEM_AVAIL} MiB is below the floor ${MEM_FLOOR_MIB} MiB; nothing was changed"; fi
if [ "$MEM_AVAIL" -lt "$MEM_WARN_MIB" ]; then warn "MemAvailable ${MEM_AVAIL} MiB is below the warn level ${MEM_WARN_MIB} MiB; watch swap during migrate"; fi
if [ "$SWAP_USED" -gt "$SWAP_WARN_MIB" ]; then warn "swap in use ${SWAP_USED} MiB is above ${SWAP_WARN_MIB} MiB"; fi
say "   health before any change (warn only):"
health_gate "${HEALTH_SERVICES[@]}" || warn "a service is not running or not healthy before the refresh (see above)"
agent_tz_parity
if [ "$WITH_N8N" = 1 ]; then n8n_preflight; fi

# Flow (deploy/README.md section 14): everything is gated on the rendered compose config. Read-only here.
PROJECT=$(flow_project_name 2>/dev/null) || PROJECT=""
[ "$PROJECT" = acc-demo ] || gate "compose project is '${PROJECT:-unknown}', expected acc-demo (dc.sh); nothing was changed"
if flow_layer_present; then FLOW_LAYER=1; else FLOW_LAYER=0; fi
flow_read_conf || gate "cannot read the Flow settings from common_site_config.json; nothing was changed"
PRE_FLOW_MANAGER="$FLOW_CONF_MANAGER"
PRE_FLOW_URL="$FLOW_CONF_URL"
if [ "$FLOW_LAYER" = 1 ]; then
  flow_activity || gate "cannot read the Flow activity; nothing was changed"
  [ "$(flow_json_field "$FLOW_ACTIVITY" paused)" = 0 ] || gate "Flow run(s) are Paused: answer or cancel them in Desk first; nothing was changed"
  say "   Flow: flow-server layer present; manager=$PRE_FLOW_MANAGER url=$PRE_FLOW_URL"
else
  if [ "$PRE_FLOW_MANAGER" = supervisor ]; then
    gate "common_site_config says supervisor but dc.sh has no flow-server layer; no daemon would run; nothing was changed"
  fi
  say "   Flow layer absent: Flow ownership unchanged (manager=$PRE_FLOW_MANAGER)"
  FLOW_EVIDENCE="flow: layer absent, unchanged (manager=$PRE_FLOW_MANAGER)"
fi

# ---- a) the target must be on origin/main --------------------------------------------------------------------------
say "a) verify target is on origin/main"
if [ "$DRY" = 0 ]; then
  git -C "$REPO" fetch --quiet origin main
else
  say "   dry-run: no fetch; using the local origin/main ref $(git -C "$REPO" rev-parse --short origin/main)"
fi
FULL=$(git -C "$REPO" rev-parse --verify --quiet "$SHA^{commit}") || die "$SHA is not a commit in $REPO"
git -C "$REPO" merge-base --is-ancestor "$FULL" origin/main || die "$FULL is not on origin/main"
say "   target $FULL is on origin/main"

LIVE_FULL=$(git -C "$REPO" rev-parse --verify --quiet "$LIVE_SHA^{commit}") || die "live revision $LIVE_SHA is not in $REPO"
if git -C "$REPO" merge-base --is-ancestor "$LIVE_FULL" "$FULL"; then
  say "   live revision $LIVE_FULL is an ancestor of the target: no live commit is dropped"
elif [ "$ACCEPT_DIVERGENCE" = 1 ]; then
  warn "live $LIVE_FULL is NOT an ancestor of $FULL; continuing under --accept-divergence (owner decision 2026-12-03: KB token search is dropped)"
else
  die "live $LIVE_FULL is not an ancestor of $FULL. Refreshing would drop KB token search (fix/kb-token-search-approved). Re-run with --accept-divergence only after the owner decides."
fi
if [ "$DRY" = 0 ]; then
  TMPCHK=$(mktemp -d "$REFRESH_DIR/.check.XXXXXX")
  git -C "$REPO" archive "$LIVE_FULL" apps/ai_call_center | tar -x -C "$TMPCHK"
  if diff -rq -x __pycache__ -x REVISION "$TMPCHK/apps/ai_call_center" "$LIVE_APP" >/dev/null 2>&1; then
    say "   live app dir $LIVE_APP matches $LIVE_FULL"
  else
    warn "live app dir $LIVE_APP differs from $LIVE_FULL (the rollback target is the untouched dir)"
  fi
  rm -rf "$TMPCHK"
else
  say "   dry-run: live app dir comparison skipped (it needs a temporary directory)"
fi

# ---- b) release tree and sha256 manifest --------------------------------------------------------------------------
REL="$ACC/releases/$FULL"
NEW_SRC="$REL/apps/ai_call_center"
warn_if_prev_is_target
say "b) release tree $REL (git archive, REVISION marker, sha256 manifest)"
if [ "$DRY" = 1 ]; then
  printf '  [dry-run] git archive %s apps/ai_call_center | tar -x -C %s.partial (umask 022); write REVISION and MANIFEST.sha256; move to %s; chmod -R u=rwX,go=rX and prove it readable\n' "$FULL" "$REL" "$REL"
else
  build_release_tree "$FULL" "$REL"
  release_tree_readable "$REL"
  say "   release tree readable by the container user (u=rwX,go=rX)"
fi

# ---- c) NEW pre-refresh backup and pre-state ----------------------------------------------------------------------
say "c) NEW pre-refresh backup -> $SNAP"
take_backup "$SNAP"
PRE_BASE="$LAST_BASE"
# The rollback copy of the overlay is saved here, before step d changes anything (it names the previously live source).
snapshot_overlay_before
if [ "$DRY" = 1 ]; then
  printf '  [dry-run] %s config --images > %s/images.txt (read-only)\n' "$DC" "$SNAP"
  dc_run config --images | sort -u | sed 's/^/     /' || true
  printf '  [dry-run] postcheck MODE=capture -> %s/pre_state.json\n' "$SNAP"
else
  dc_run config --images | sort -u > "$SNAP/images.txt"
  run_py capture | sed -n 's/^@@JSON@@//p' > "$SNAP/pre_state.json"
  say "   pre-state captured: $SNAP/pre_state.json"
fi
# Flow (FLOW_LAYER=1 only): the pre-state, the pilot switch off, the drain, and every local daemon stopped. This runs
# before the app services are recreated and before the manager becomes supervisor (deploy/README.md section 14).
if [ "$FLOW_LAYER" = 1 ]; then
  FLOW_STATE_DIR="$SNAP"
  flow_read_pilot || fail_changed "cannot read the Flow pilot switch before the change"
  flow_save flow-pre.txt "$(flow_pre_text)"
  say "c2) Flow: pilot switch off, drain Running runs, stop every local daemon"
  flow_pause
  flow_drain
  flow_stop_old_daemons
else
  say "c2) Flow layer absent: no Flow step"
fi

# ---- d) repoint the overlay and recreate the app services ---------------------------------------------------------
say "d) repoint overlay ${PREV_SRC:-(current app source of the overlay)} -> $NEW_SRC; recreate $CONFIG_SERVICE (one-shot), ${APP_SERVICES[*]}, then $FRONT_SERVICE"
repoint_overlay
act dc_run config -q || fail_changed "compose config validation failed after repointing $COMPOSE_FILE"
converge_app_services
if [ "$FLOW_LAYER" = 1 ]; then flow_apply_settings; fi
apply_realtime_common
apply_realtime_site
if [ "$FLOW_LAYER" = 1 ]; then
  # The callback migration needs the stopped daemon and the new callback host; flow-server starts before bench migrate,
  # because after_migrate's sync_server_tools needs the daemon.
  say "d) Flow: callback migration of pre-cutover sessions, then flow-server"
  flow_migrate
  flow_start
fi

# ---- e) migrate ---------------------------------------------------------------------------------------------------
say "e) bench migrate (log: $SNAP/migrate.log)"
if [ "$DRY" = 1 ]; then
  printf '  [dry-run] %s exec -T backend bench --site %s migrate\n' "$DC" "$SITE"
else
  if ! dc_run exec -T backend bench --site "$SITE" migrate > "$SNAP/migrate.log" 2>&1; then
    tail -n 20 "$SNAP/migrate.log" >&2 || true
    fail_changed "bench migrate failed; full log: $SNAP/migrate.log"
  fi
  say "   migrate finished (exit 0)"
fi

# ---- f) reset-safety keys -----------------------------------------------------------------------------------------
if [ "$RESET_KEYS" = 1 ]; then
  say "f) reset-safety keys: ai_call_center_site_marker=demo; allowlist [$SITE]"
  act dc_run exec -T backend bench --site "$SITE" set-config ai_call_center_site_marker demo
  act dc_run exec -T backend bench --site "$SITE" set-config -p ai_call_center_reset_allowed_sites "[\"$SITE\"]"
else
  say "f) reset-safety keys not requested (--set-reset-keys)"
fi

# ---- g) mounts, tree checksum, scheduler, verify -------------------------------------------------------------------
say "g) mounts, tree checksum, scheduler, verify"
if [ "$DRY" = 1 ]; then
  printf '  [dry-run] check the mount source of %s is %s\n' "${MOUNT_SERVICES[*]}" "$NEW_SRC"
  printf '  [dry-run] check the image ID of %s against its configured image\n' "${IMAGE_SERVICES[*]}"
  if [ "$FLOW_LAYER" = 1 ]; then printf '  [dry-run] check the image ID of %s against its configured image\n' "$FLOW_SERVICE"; fi
  printf '  [dry-run] sha256 check of the mounted tree against %s/MANIFEST.sha256\n' "$REL"
  scheduler_check
  printf '  [dry-run] postcheck MODE=verify (REVISION == target, roles, report, permlevel 9, doctypes, time zone, scheduler, mail, synthetic recipients, flags, booking)\n'
else
  for svc in "${MOUNT_SERVICES[@]}"; do
    CID=$(cid_of "$svc")
    [ -n "$CID" ] || fail_changed "$svc container not found"
    SRC=$(docker inspect "$CID" --format '{{range .Mounts}}{{if eq .Destination "'"$MOUNT_TARGET"'"}}{{.Source}}{{end}}{{end}}') || fail_changed "docker inspect failed for $svc"
    if [ "$SRC" != "$NEW_SRC" ]; then fail_changed "$svc mounts $SRC, expected $NEW_SRC"; fi
  done
  say "   all app-mounting services mount $NEW_SRC"
  if ! assert_images; then fail_changed "image check failed: a service is not on its configured image (see the warnings above)"; fi
  say "   every app-image service runs its intended image"
  if [ "$FLOW_LAYER" = 1 ]; then
    service_image_ok "$FLOW_SERVICE" || fail_changed "$FLOW_SERVICE is not on its configured image"
    say "   $FLOW_SERVICE runs its intended image"
  fi
  if ! dc_run exec -T -i backend bash -c "cd $MOUNT_TARGET && sha256sum --check --quiet -" < "$REL/MANIFEST.sha256"; then
    fail_changed "mounted tree does not match the manifest"
  fi
  say "   mounted tree matches the manifest"
  if ! scheduler_check; then fail_changed "scheduler is not ON and running (see $SNAP/scheduler-status.txt)"; fi
  run_py verify > "$SNAP/postcheck-verify.out" || true
  if ! verdict "$SNAP/postcheck-verify.out"; then fail_changed "post-migrate verification failed (see $SNAP/postcheck-verify.out)"; fi
  say "   verify passed"
fi

# ---- h) C' fixtures -----------------------------------------------------------------------------------------------
if [ "$WITH_FIXTURES" = 1 ]; then
  say "h) C' fixtures (synthetic, example.test only)"
  if [ "$DRY" = 1 ]; then
    printf '  [dry-run] fixtures.py via dc.sh exec (refuses unless the demo marker is set)\n'
  else
    rm -f "$SNAP/fixtures-manifest.json" "$SNAP/fixtures-manifest.FAILED.json"
    if ! run_fixtures; then
      sed '/^@@MANIFEST@@/d; s/^/   /' "$SNAP/fixtures.out"
      # A manifest from a failed run is kept under a distinct name, never as the normal fixtures-manifest.json.
      extract_fixture_manifest "$SNAP/fixtures-manifest.FAILED.json" || true
      fail_changed "fixtures.py failed (see $SNAP/fixtures.out)"
    fi
    sed '/^@@MANIFEST@@/d; s/^/   /' "$SNAP/fixtures.out"
    extract_fixture_manifest "$SNAP/fixtures-manifest.json" || fail_changed "fixtures manifest line missing or not one line of valid JSON (see $SNAP/fixtures.out)"
    say "   manifest saved: $SNAP/fixtures-manifest.json"
  fi
else
  say "h) fixtures not requested (--with-fixtures)"
fi

# ---- i) n8n -------------------------------------------------------------------------------------------------------
if [ "$WITH_N8N" = 1 ]; then
  say "i) n8n: start with the override (pull_policy never; 127.0.0.1:5678 only; key reused from compose.env)"
  if ! act dc_run -f "$N8N_OVERRIDE" up -d --no-deps --wait n8n; then
    fail_changed "n8n did not start healthy (see docker compose logs n8n)"
  fi
  if [ "$DRY" = 0 ]; then
    if ! n8n_checks; then fail_changed "n8n checks failed (key or timezone)"; fi
  fi
else
  say "i) n8n not requested (--with-n8n)"
fi

# ---- j) final gate ------------------------------------------------------------------------------------------------
say "j) final gate: postcheck $FINAL_MODE, scheduler, then service health"
if [ "$DRY" = 1 ]; then
  printf '  [dry-run] postcheck MODE=%s (EXPECT_SHA=%s)\n' "$FINAL_MODE" "$FULL"
  printf '  [dry-run] scheduler status must report running; health gate on %s%s%s\n' "${HEALTH_SERVICES[*]}" "$([ "$WITH_N8N" = 1 ] && echo ' n8n' || true)" "$([ "$FLOW_LAYER" = 1 ] && echo ' flow-server' || true)"
  if [ "$FLOW_LAYER" = 1 ]; then printf '  [dry-run] Flow checks, then the pilot switch back to its previous value\n'; fi
else
  FINAL_OUT="$SNAP/postcheck-final.out"
  run_py "$FINAL_MODE" > "$FINAL_OUT" || true
  if ! verdict "$FINAL_OUT"; then fail_changed "final postcheck ($FINAL_MODE) failed (see $FINAL_OUT)"; fi
  say "   final $FINAL_MODE passed"
  if ! scheduler_check; then fail_changed "scheduler is not ON and running at the final gate"; fi
  GATE=("${HEALTH_SERVICES[@]}")
  if [ "$WITH_N8N" = 1 ]; then GATE+=(n8n); fi
  if [ "$FLOW_LAYER" = 1 ]; then GATE+=("$FLOW_SERVICE"); fi
  if ! health_gate "${GATE[@]}"; then fail_changed "service health gate failed"; fi
  say "   all services running and healthy"
  if [ "$FLOW_LAYER" = 1 ]; then
    # Flow checks (deploy/README.md section 14, verification), then the pilot switch back on. The pilot stays off on any failure.
    flow_checks || fail_changed "Flow checks failed (see the warnings above)"
    flow_resume
    FLOW_EVIDENCE="flow: layer present; manager $PRE_FLOW_MANAGER -> supervisor; url $FLOW_URL; callback migration and checks passed; pilot restored"
  fi
  dc_run ps --format '{{.Service}} {{.State}} {{.Status}}' > "$SNAP/ps-final.txt" 2>/dev/null || true
fi

# ---- k) baseline backup, after verification -----------------------------------------------------------------------
BASELINE_TS=$(date -u +%Y%m%dT%H%M%SZ)
BASELINE_DIR="$ACC/snapshots/baseline-$BASELINE_TS"
say "k) baseline backup after verification -> $BASELINE_DIR (taken before any API key exists)"
take_backup "$BASELINE_DIR"
# shellcheck disable=SC2034  # unused since before this change; kept as in the reviewed procedure
BASELINE_BASE="$LAST_BASE"

# ---- l) evidence --------------------------------------------------------------------------------------------------
say "l) evidence file"
if [ "$DRY" = 1 ]; then
  printf '  [dry-run] write %s/refresh-%s.txt (versions, image digests, check results, backup checksums; no secrets)\n' "$EVIDENCE_DIR" "$TS"
  say "dry-run finished: nothing was changed"
else
  write_evidence
  say "refresh of $FULL finished: baseline $BASELINE_DIR"
  cat <<EOF

NEXT (owner-attended, after the baseline; nothing here is automated):
  1. API keys, owner-supplied at run time (IDENTITY-MAPPING-DECISION-2026-12-08): SUP-A nod-feasibility-sup@example.test
     (existing key, or regenerated by the owner), SUP-B ai.supervisor@example.test, SUP-OUT ai.supervisor.b@example.test,
     MIS mis.mgr@example.test. ops.manager is a legacy fixture identity used only by postcheck (no key needed for SUP-A/MIS).
     Desk -> User -> API Access -> Generate Keys, then deliver by popup or secret file. Never print or paste into chat.
  2. n8n UI: owner account, three Data Tables, credentials (signing secret pasted by hand), error callback first, then
     the event router, both active. Keep delivery enabled = 0 until Group E is accepted.
EOF
fi
rollback_help
