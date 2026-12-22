#!/usr/bin/env bash
# Flow daemon cutover (S1-14; deploy/README.md section 14): moves a compose stack from a local Flow daemon to the
# flow-server service. Dry run by default; --apply makes the changes. Helpers: deploy/lib/flow_cutover.sh.
#
# Usage: deploy/flow-cutover.sh --dc <compose wrapper> --project <name> --site <site> [--apply] [--state-dir <dir>]
#   --dc          the compose wrapper (a dc.sh that runs `docker compose -p <name> ... "$@"`)
#   --project     the compose project name; must equal the wrapper's project
#   --site        the site name
#   --apply       make the changes. Without it: read-only checks run, every change is printed.
#   --state-dir   where outputs are saved (default ./flow-cutover-<UTC time>, mode 0700)
#
# Never runs down, never removes volumes, never edits a compose file, never kills a process.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

say()  { printf '[%s] %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf 'REFUSED: %s\n' "$*" >&2; exit 1; }
# Every change goes through act(): printed in a dry run, executed with --apply.
act()  { if [ "$DRY" = 1 ]; then printf '  [dry-run] %s\n' "$*"; else "$@"; fi; }
# A failure after the first change: print the Flow rollback (deploy/README.md section 14), then stop.
fail_changed() { flow_rollback_text; die "$@"; }

DC=""; PROJECT=""; SITE=""; DRY=1; STATE_DIR=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dc) DC="${2:?--dc needs a value}"; shift ;;
    --project) PROJECT="${2:?--project needs a value}"; shift ;;
    --site) SITE="${2:?--site needs a value}"; shift ;;
    --state-dir) STATE_DIR="${2:?--state-dir needs a value}"; shift ;;
    --apply) DRY=0 ;;
    -h|--help) sed -n '2,14p' "$0" >&2; exit 2 ;;
    *) die "unknown argument $1" ;;
  esac
  shift
done
[ -n "$DC" ] && [ -x "$DC" ] || die "--dc must name an executable compose wrapper"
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
# The Demo Wren edge overlay (deploy/README.md section 13): the frontend joins wren_edge so nginx reaches wren-demo.
# Same block as deploy/refresh.sh. The frontend recreate below goes through dc_run, so it must carry the overlay too.
WREN_EDGE_OVERLAY="$SCRIPT_DIR/compose/compose.wren-frontend.yaml"
if [ -f "$WREN_EDGE_OVERLAY" ]; then
  HDR_OVERLAY_ARGS+=(-f "$WREN_EDGE_OVERLAY")
  printf 'Wren edge overlay present (compose.wren-frontend.yaml): included in every compose call\n'
fi
# Every compose call goes through this wrapper, so the overlay (when present) is always in the file list.
dc_run() { "$DC" "${HDR_OVERLAY_ARGS[@]}" "$@"; }
[[ "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die "--project must match ^[a-z0-9][a-z0-9_-]*$"
[[ "$SITE" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || die "--site must be a site name (letters, digits, dots and dashes)"

# shellcheck source=lib/flow_cutover.sh
source "${SCRIPT_DIR}/lib/flow_cutover.sh"

TS=$(date -u +%Y%m%dT%H%M%SZ)
FLOW_STATE_DIR="${STATE_DIR:-./flow-cutover-$TS}"
mkdir -p -m 0700 "$FLOW_STATE_DIR"
FLOW_SAVE_IN_DRY=1  # a dry run writes its read-only outputs into the state directory the operator named (lib flow_save)
say "mode: $([ "$DRY" = 1 ] && echo DRY-RUN || echo APPLY) project=$PROJECT site=$SITE state=$FLOW_STATE_DIR"

mounts_ok() {  # every app service and flow-server mount the flow-runtime volume of this project
  local svc
  for svc in "${FLOW_APP_SERVICES[@]}" "$FLOW_SERVICE"; do
    [ "$(flow_mount_volume "$svc" "$FLOW_MOUNT")" = "${PROJECT}_flow-runtime" ] || return 1
  done
}

# ---- 0. preflight: read-only, before any change ---------------------------------------------------------------------
say "0) preflight (read-only)"
PROJECT_NOW=$(flow_project_name 2>/dev/null) || PROJECT_NOW=""
[ "$PROJECT_NOW" = "$PROJECT" ] || die "the wrapper runs compose project '${PROJECT_NOW:-unknown}', not '$PROJECT'"
flow_layer_present || die "the wrapper does not render the flow-server service (add compose/compose.flow-server.yaml to it first)"
FLOW_LAYER=1
flow_running backend || die "the backend container is not running"
dc_run exec -T backend test -d "/home/frappe/frappe-bench/sites/$SITE" || die "sites/$SITE does not exist in the backend"
flow_configurator_ok || die "the configurator has not exited 0"
flow_running redis-queue || die "redis-queue is not running"
flow_read_conf || die "cannot read the Flow settings from the site config"
PRE_FLOW_MANAGER="$FLOW_CONF_MANAGER"
PRE_FLOW_URL="$FLOW_CONF_URL"
flow_activity || die "cannot read the Flow activity"
PAUSED=$(flow_json_field "$FLOW_ACTIVITY" paused)
[ "$PAUSED" = 0 ] || die "$PAUSED Flow run(s) are Paused; answer or cancel them in Desk first (a paused approval does not survive the restart)"
flow_read_pilot || die "cannot read the Flow pilot switch"
flow_save pre.txt "$(flow_pre_text)"
say "   manager=$PRE_FLOW_MANAGER url=$PRE_FLOW_URL pilot=$PRE_PILOT"

if [ "$PRE_FLOW_MANAGER" = supervisor ] && flow_running_healthy "$FLOW_SERVICE" && mounts_ok; then
  say "already cut over: flow-server is healthy and every mount is in place; running the checks only"
  FLOW_SIDS=$(flow_query "$(flow_exec_json migrate "{\"apply\": False, \"target_url\": \"$FLOW_URL\"}")" migrate_sids)
  flow_checks || die "the cut-over checks failed; nothing was changed by this run"
  say "cut-over checks passed"
  exit 0
fi

# ---- 1 to 9: the cutover -----------------------------------------------------------------------------------------------
say "1) Flow pilot switch"
flow_pause
say "2) drain Running Flow runs (never aborts one)"
flow_drain
say "3) stop every local daemon (before the manager becomes supervisor)"
flow_stop_old_daemons
say "4) Flow settings"
flow_apply_settings
say "5) app services mount flow-runtime"
flow_recreate_app_services
say "6) callback migration of pre-cutover sessions"
flow_migrate
say "7) flow-server (after the configurator and the migration)"
flow_start
say "8) post-cutover checks"
flow_checks || fail_changed "the post-cutover checks failed"
flow_resume

flow_read_conf || true
flow_save post.txt "manager=${FLOW_CONF_MANAGER:-unknown}
url=${FLOW_CONF_URL:-unknown}
state=$([ "$DRY" = 1 ] && echo dry-run || echo applied)"
if [ "$DRY" = 1 ]; then
  say "dry run finished: nothing was changed. Review the lines above, then re-run with --apply"
else
  say "cutover of $SITE finished; state in $FLOW_STATE_DIR"
fi
