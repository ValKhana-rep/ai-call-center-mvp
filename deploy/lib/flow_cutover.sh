# shellcheck shell=bash
# Flow daemon cutover helpers (S1-14; deploy/README.md section 14). Sourced by deploy/flow-cutover.sh and, as a copy,
# by deploy/refresh.sh (ACC_REFRESH_DIR/flow_cutover.sh). Defines variables and functions only; nothing runs when sourced.
#
# The caller defines:
#   DC           the compose wrapper; every helper calls it through dc_run (refresh.sh: adds the Hub header overlay)
#   dc_run, HDR_OVERLAY_ARGS  defined by the caller (a plain "$DC" "$@" wrapper when there is no overlay)
#   SITE         the site name;  PROJECT  the compose project name
#   DRY          1 for a dry run (read-only checks run, every change is printed)
#   act, say, warn, fail_changed (prints the rollback and exits non-zero)
#   FLOW_STATE_DIR  where JSON outputs are saved (not written in a dry run)
#   PRE_FLOW_MANAGER, PRE_FLOW_URL, FLOW_LAYER  (set by the caller's preflight)
#
# Output names services, states, counts and sha256 comparisons only. Nothing here prints a compose config, an env
# value, a callback token or a session meta file. Destructive compose verbs (down, volume removal) are never used.

FLOW_SERVICE=flow-server
FLOW_URL=http://backend:8000
FLOW_APP_SERVICES=(backend queue-short queue-long scheduler)
FLOW_MOUNT=/home/frappe/frappe-bench/flow-server
FLOW_SITES_MOUNT=/home/frappe/frappe-bench/sites
FLOW_CONF=/home/frappe/frappe-bench/sites/common_site_config.json
FLOW_DRAIN_MAX_SECONDS=${FLOW_DRAIN_MAX_SECONDS:-600}
FLOW_DRAIN_INTERVAL=${FLOW_DRAIN_INTERVAL:-10}
FLOW_SIDS=""      # space-separated session ids the checks verify (set by flow_migrate)
FLOW_MANIFEST=""  # container path of the migration manifest the rollback names
PRE_PILOT=0       # 1 when the Flow pilot switch was on before the cutover
FLOW_ACTIVITY=""  # the last activity() JSON line

# ---- reads (never change anything) ----------------------------------------------------------------------------------

flow_layer_present() {  # 0 when the rendered compose config contains the flow-server service
  local services
  services=$(dc_run config --services 2>/dev/null) || return 1
  grep -qx "$FLOW_SERVICE" <<<"$services"
}

flow_project_name() {  # the compose project name the wrapper runs under (the config itself is never printed: it has interpolated env)
  dc_run config --format json | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["name"])'
}

flow_conf_read() {  # prints manager=<local|supervisor|unset|other> and url=<value|unset> from the backend's site config
  dc_run exec -T backend cat "$FLOW_CONF" | python3 -I -c '
import json, sys
conf = json.load(sys.stdin)
manager = conf.get("flow_server_manager")
shown = manager if manager in ("local", "supervisor") else ("unset" if manager is None else "other")
print("manager=" + shown)
print("url=" + str(conf.get("flow_server_url") or "unset"))
'
}

flow_read_conf() {  # sets FLOW_CONF_MANAGER and FLOW_CONF_URL; fails when they cannot be read
  local out
  out=$(flow_conf_read) || return 1
  FLOW_CONF_MANAGER=$(sed -n 's/^manager=//p' <<<"$out")
  FLOW_CONF_URL=$(sed -n 's/^url=//p' <<<"$out")
  [ -n "$FLOW_CONF_MANAGER" ] && [ -n "$FLOW_CONF_URL" ]
}

flow_json_field() {  # flow_json_field <json> <key>: one top-level value (a list is space-separated); empty when absent
  printf '%s' "$1" | python3 -I -c '
import json, sys
try:
    doc = json.load(sys.stdin)
except ValueError:
    doc = {}
value = doc.get(sys.argv[1]) if isinstance(doc, dict) else None
if isinstance(value, list):
    value = " ".join(str(item) for item in value)
print("" if value is None else value)
' "$2" 2>/dev/null || true
}

flow_query() {  # flow_query <json> <name> [arg]: a fixed query over the JSON, selected by name (no eval); prints the result
  printf '%s' "$1" | python3 -I -c '
import json, sys
name, arg = sys.argv[1], sys.argv[2]
doc = json.load(sys.stdin)
if name == "migrate_sids":
    result = [item["sid"] for item in doc.get("to_rewrite", [])] + list(doc.get("current", []))
elif name == "rewrite_sids":
    result = [item["sid"] for item in doc.get("to_rewrite", [])]
elif name == "count":
    result = len(doc.get(arg, []))
elif name == "verify_ok":
    sessions = doc.get("sessions", {})
    result = doc.get("status") == "checked" and bool(sessions) and all(
        v.get("load") == "loaded" and v.get("callback_host") == arg for v in sessions.values()
    )
else:
    raise SystemExit("unknown query")
print(" ".join(str(item) for item in result) if isinstance(result, list) else result)
' "$2" "${3:-}" 2>/dev/null || true
}

flow_exec_json() {  # flow_exec_json <function> <kwargs literal>: the function's JSON line from bench execute (empty on failure)
  local out
  out=$(dc_run exec -T backend bench --site "$SITE" execute "ai_call_center.flow_cutover.$1" --kwargs "$2") || return 0
  sed -n '/^{.*}$/p' <<<"$out" | tail -n 1
}

flow_container() {  # the container id of a service, stopped ones included; empty when absent
  local out
  out=$(dc_run ps -a -q "$1" 2>/dev/null) || true
  head -n 1 <<<"$out" | tr -d '\r'
}

flow_running() {  # 0 when the service's container is running
  local cid st
  cid=$(flow_container "$1")
  [ -n "$cid" ] || return 1
  st=$(docker inspect "$cid" --format '{{.State.Status}}' 2>/dev/null) || return 1
  [ "$st" = running ]
}

flow_running_healthy() {  # 0 when the service's container is running and reports healthy
  local cid st
  cid=$(flow_container "$1")
  [ -n "$cid" ] || return 1
  st=$(docker inspect "$cid" --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' 2>/dev/null) || return 1
  [ "$st" = "running healthy" ]
}

flow_configurator_ok() {  # 0 when the one-shot configurator ran to completion (stopped, exit code 0)
  local cid st
  cid=$(flow_container configurator)
  [ -n "$cid" ] || return 1
  st=$(docker inspect "$cid" --format '{{.State.Status}} {{.State.ExitCode}}' 2>/dev/null) || return 1
  [ "$st" = "exited 0" ]
}

flow_mount_volume() {  # flow_mount_volume <service> <destination>: the volume name mounted there; empty when none
  local cid
  cid=$(flow_container "$1")
  [ -n "$cid" ] || return 0
  docker inspect "$cid" --format '{{range .Mounts}}{{if eq .Destination "'"$2"'"}}{{.Name}}{{end}}{{end}}' 2>/dev/null || true
}

flow_image_id() {  # the image ID a service's container runs; empty when absent
  local cid
  cid=$(flow_container "$1")
  [ -n "$cid" ] || return 0
  docker inspect "$cid" --format '{{.Image}}' 2>/dev/null || true
}

flow_status_out() {  # the raw output of bench flow-server status in a service (empty when it cannot run)
  dc_run exec -T "$1" bench flow-server status 2>/dev/null || true
}

flow_status() {  # running | stopped: whether a daemon answers in this container (the socket is per container)
  case "$(flow_status_out "$1")" in
    "flow server running on "*) echo running ;;
    *) echo stopped ;;
  esac
}

flow_activity() {  # refreshes FLOW_ACTIVITY (the Flow Run counts, daemon state and pilot switch); fails when unreadable
  FLOW_ACTIVITY=$(flow_exec_json activity '{}')
  [ -n "$FLOW_ACTIVITY" ]
}

flow_read_pilot() {  # sets PRE_PILOT (1 when the pilot switch is on); read-only
  flow_activity || return 1
  case "$(flow_json_field "$FLOW_ACTIVITY" pilot)" in
    True) PRE_PILOT=1 ;;
    *) PRE_PILOT=0 ;;
  esac
}

flow_latest_manifest() {  # the newest callback-migration manifest of the site, as a container path; empty when none
  dc_run exec -T backend sh -c "ls -1d /home/frappe/frappe-bench/sites/$SITE/private/backups/flow-callback-migration-*/manifest.json 2>/dev/null | tail -n 1" 2>/dev/null || true
}

flow_sids_literal() {  # a Python list literal of FLOW_SIDS (ids are restricted to [A-Za-z0-9_-] by the server)
  local -a sids=()
  read -r -a sids <<<"$FLOW_SIDS"
  python3 -I -c 'import sys; print(repr(sys.argv[1:]))' "${sids[@]+"${sids[@]}"}"
}

# ---- writes (every change goes through act) -------------------------------------------------------------------------

flow_save() {  # flow_save <name> <text>: a read-only output in FLOW_STATE_DIR. A dry run writes it only when FLOW_SAVE_IN_DRY=1
  # (flow-cutover.sh sets that: its state directory is the operator's own output; refresh.sh dry runs write no files).
  if [ "$DRY" = 1 ] && [ "${FLOW_SAVE_IN_DRY:-0}" != 1 ]; then
    say "   [dry-run] would save $FLOW_STATE_DIR/$1"
  else
    mkdir -p "$FLOW_STATE_DIR"
    printf '%s\n' "$2" > "$FLOW_STATE_DIR/$1"
  fi
}

flow_pre_text() {  # the Flow state before any change; no secrets
  printf 'manager=%s\nurl=%s\npilot=%s\nlayer=%s\nproject=%s\n' \
    "$PRE_FLOW_MANAGER" "$PRE_FLOW_URL" "$PRE_PILOT" "$FLOW_LAYER" "$PROJECT"
}

flow_pause() {  # step 1: the pilot switch off, only when it was on (PRE_PILOT, read before)
  if [ "$PRE_PILOT" = 1 ]; then
    act dc_run exec -T backend bench --site "$SITE" set-config ai_call_center_flow_pilot_enabled 0 || fail_changed "could not switch the Flow pilot off"
    say "   Flow pilot switched off for the cutover (restored at the end)"
  else
    say "   Flow pilot already off"
  fi
}

flow_resume() {  # last step: the pilot switch back on, only when it was on before
  if [ "$PRE_PILOT" = 1 ]; then
    act dc_run exec -T backend bench --site "$SITE" set-config ai_call_center_flow_pilot_enabled 1 || fail_changed "could not restore the Flow pilot switch (set it to 1 by hand)"
    say "   Flow pilot restored"
  fi
}

flow_drain() {  # step 2: wait until no Flow Run is Running, or the daemon is down (its runs cannot advance); never aborts a run
  local start json running daemon
  start=$(date +%s)
  while :; do
    json=$(flow_exec_json activity '{}')
    if [ -z "$json" ]; then
      if [ "$DRY" = 1 ]; then warn "cannot read the Flow activity; a real run would stop here"; return 0; fi
      fail_changed "cannot read the Flow activity while draining"
    fi
    running=$(flow_json_field "$json" running)
    daemon=$(flow_json_field "$json" daemon)
    if [ "${running:-0}" = 0 ] || [ "$daemon" = down ]; then
      say "   drained: running=${running:-0} daemon=${daemon:-unknown}"
      return 0
    fi
    if [ "$DRY" = 1 ]; then
      say "   [dry-run] would wait for $running Running Flow run(s) while the daemon answers (not waited in a dry run)"
      return 0
    fi
    if [ $(( $(date +%s) - start )) -ge "$FLOW_DRAIN_MAX_SECONDS" ]; then
      warn "Running Flow runs still open: $(flow_json_field "$json" running_runs)"
      fail_changed "Flow drain timed out with $running Running run(s) while the daemon answers. The pilot stays off. Finish or stop those runs in Desk (Stop), then re-run. Nothing was aborted"
    fi
    sleep "$FLOW_DRAIN_INTERVAL"
  done
}

flow_stop_old_daemons() {  # step 3: every local daemon stops BEFORE the manager becomes supervisor (bench flow-server stop refuses in supervisor mode)
  local svc
  if [ "$PRE_FLOW_MANAGER" = supervisor ]; then
    # A re-run: the supervised daemon lives in flow-server. Stop that service; step 7 starts it again.
    if [ -n "$(flow_container "$FLOW_SERVICE")" ]; then
      act dc_run stop "$FLOW_SERVICE" || fail_changed "could not stop $FLOW_SERVICE"
    fi
    if [ "$DRY" = 0 ] && [ "$(flow_status backend)" != stopped ]; then
      fail_changed "a daemon still answers in backend after the $FLOW_SERVICE stop"
    fi
    return 0
  fi
  for svc in "${FLOW_APP_SERVICES[@]}"; do
    if [ "$(flow_status "$svc")" = running ]; then
      act dc_run exec -T "$svc" bench flow-server stop || fail_changed "bench flow-server stop failed in $svc"
      if [ "$DRY" = 0 ] && [ "$(flow_status "$svc")" != stopped ]; then
        fail_changed "old daemon in $svc did not stop"
      fi
    fi
  done
}

flow_apply_settings() {  # step 4: the two Flow settings, only the keys that differ; read back on a real run
  flow_read_conf || fail_changed "cannot read the Flow settings before writing them"
  if [ "$FLOW_CONF_MANAGER" != supervisor ]; then
    act dc_run exec -T backend bench set-config -g flow_server_manager supervisor || fail_changed "bench set-config -g flow_server_manager failed"
  fi
  if [ "$FLOW_CONF_URL" != "$FLOW_URL" ]; then
    act dc_run exec -T backend bench set-config -g flow_server_url "$FLOW_URL" || fail_changed "bench set-config -g flow_server_url failed"
  fi
  if [ "$DRY" = 0 ]; then
    flow_read_conf || fail_changed "cannot read the Flow settings back"
    if [ "$FLOW_CONF_MANAGER" != supervisor ] || [ "$FLOW_CONF_URL" != "$FLOW_URL" ]; then
      fail_changed "the Flow settings did not persist (manager=$FLOW_CONF_MANAGER)"
    fi
    say "   Flow settings: flow_server_manager=supervisor, flow_server_url=$FLOW_URL"
  fi
}

flow_frontend_gate() {  # bounded: /api/method/ping through the published frontend port, 6 tries, 2 s apart
  local hp base code try
  for try in 1 2 3 4 5 6; do
    hp=$(timeout 30 "$DC" "${HDR_OVERLAY_ARGS[@]}" port frontend 8080 2>/dev/null | head -n 1 | tr -d '\r') || hp=""
    if [ -n "$hp" ]; then
      base="http://${hp/0.0.0.0/127.0.0.1}"
      code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 4 "$base/api/method/ping") || code=""
      if [ "$code" = 200 ]; then return 0; fi
    fi
    sleep 2
  done
  return 1
}

flow_recreate_app_services() {  # step 5 (flow-cutover.sh): the app services mount flow-runtime; nginx resolves backend only at its start
  local svc missing=0
  for svc in "${FLOW_APP_SERVICES[@]}"; do
    [ "$(flow_mount_volume "$svc" "$FLOW_MOUNT")" = "${PROJECT}_flow-runtime" ] || missing=1
  done
  if [ "$missing" = 0 ]; then
    say "   app services already mount ${PROJECT}_flow-runtime"
    return 0
  fi
  act dc_run up -d --no-deps --force-recreate --wait backend queue-short queue-long scheduler || fail_changed "app services recreate failed"
  act dc_run up -d --no-deps --force-recreate --wait frontend || fail_changed "frontend recreate failed"
  if [ "$DRY" = 0 ] && ! flow_frontend_gate; then
    fail_changed "the frontend does not answer /api/method/ping after its recreate"
  fi
}

flow_migrate() {  # step 6: the callback migration, a dry run first, then the apply; sets FLOW_MANIFEST and FLOW_SIDS
  local json status
  json=$(flow_exec_json migrate "{\"apply\": False, \"target_url\": \"$FLOW_URL\"}")  # inventory: read-only, refuses nothing
  if [ -z "$json" ]; then
    if [ "$DRY" = 1 ]; then warn "the callback migration dry run gave no result"; return 0; fi
    fail_changed "the callback migration dry run gave no result"
  fi
  flow_save migrate-dry-run.json "$json"
  status=$(flow_json_field "$json" status)
  if [ "$status" != dry_run ]; then
    if [ "$DRY" = 1 ]; then warn "callback migration dry run: status $status (a real run would refuse)"; return 0; fi
    fail_changed "callback migration dry run: status $status"
  fi
  FLOW_SIDS=$(flow_query "$json" migrate_sids)
  say "   would rewrite: $(flow_query "$json" rewrite_sids)"
  say "   callback migration dry run: to rewrite $(flow_query "$json" count to_rewrite), already current $(flow_query "$json" count current), other host $(flow_query "$json" count other_host), unreadable $(flow_query "$json" count unreadable)"
  if [ "$DRY" = 1 ]; then
    printf '  [dry-run] %s exec -T backend bench --site %s execute ai_call_center.flow_cutover.migrate --kwargs %s\n' "$DC" "$SITE" "'{\"apply\": True}'"
    return 0
  fi
  json=$(flow_exec_json migrate '{"apply": True}')
  status=$(flow_json_field "$json" status)
  flow_save migrate-apply.json "$json"
  case "$status" in
    applied) FLOW_MANIFEST="/home/frappe/frappe-bench/sites/$SITE/$(flow_json_field "$json" manifest)" ;;
    nothing_to_do) FLOW_MANIFEST=$(flow_latest_manifest) ;;
    partial)
      FLOW_MANIFEST="/home/frappe/frappe-bench/sites/$SITE/$(flow_json_field "$json" manifest)"
      fail_changed "callback migration partial: some files rewritten; manifest $FLOW_MANIFEST" ;;
    *) fail_changed "callback migration apply: status ${status:-none} (see $FLOW_STATE_DIR/migrate-apply.json)" ;;
  esac
  say "   callback migration: $status"
}

flow_start() {  # step 7: flow-server, after the configurator and the migration; --no-deps because both are verified here
  if [ "$DRY" = 0 ] && ! flow_configurator_ok; then
    fail_changed "the configurator has not exited 0; flow-server needs redis_queue in the site config"
  fi
  act dc_run up -d --no-deps --force-recreate --wait "$FLOW_SERVICE" || fail_changed "$FLOW_SERVICE did not become healthy (docker logs show why)"
}

# ---- checks (read-only) ---------------------------------------------------------------------------------------------

flow_checks() {  # steps 1 to 7 of the post-cutover checks. Returns 1 on any miss; a dry run warns and returns 0
  local -a miss=()
  local svc out img_b img_f sites_b sites_f pid want got json ok m
  local want_vol="${PROJECT}_flow-runtime"

  flow_running_healthy "$FLOW_SERVICE" || miss+=("$FLOW_SERVICE is not running healthy")                        # 1
  for svc in backend queue-short; do                                                                             # 2
    out=$(flow_status_out "$svc")
    case "$out" in
      "flow server running on "*"$SITE"*) ;;
      *) miss+=("$svc: no daemon answers for $SITE") ;;
    esac
  done
  for svc in backend queue-short queue-long scheduler "$FLOW_SERVICE"; do                                        # 3
    [ "$(flow_mount_volume "$svc" "$FLOW_MOUNT")" = "$want_vol" ] || miss+=("$svc does not mount $want_vol at $FLOW_MOUNT")
  done
  sites_b=$(flow_mount_volume backend "$FLOW_SITES_MOUNT")
  sites_f=$(flow_mount_volume "$FLOW_SERVICE" "$FLOW_SITES_MOUNT")
  if [ -z "$sites_b" ] || [ "$sites_b" != "$sites_f" ] || [ "$sites_b" != "${PROJECT}_sites" ]; then
    miss+=("$FLOW_SERVICE and backend do not share the ${PROJECT}_sites volume")
  fi
  img_b=$(flow_image_id backend)                                                                                 # 4
  img_f=$(flow_image_id "$FLOW_SERVICE")
  if [ -z "$img_b" ] || [ "$img_b" != "$img_f" ]; then miss+=("$FLOW_SERVICE runs a different image from backend"); fi
  if flow_read_conf && [ "$FLOW_CONF_MANAGER" = supervisor ] && [ "$FLOW_CONF_URL" = "$FLOW_URL" ]; then             # 5
    say "   config: flow_server_manager=supervisor, flow_server_url=$FLOW_URL"
  else
    miss+=("the site config is not flow_server_manager=supervisor and flow_server_url=$FLOW_URL")
  fi
  pid=$(dc_run exec -T "$FLOW_SERVICE" cat "$FLOW_MOUNT/daemon.pid" 2>/dev/null | tr -d '[:space:]') || pid=""     # 6
  case "$pid" in
    ''|*[!0-9]*) miss+=("no daemon pid in $FLOW_SERVICE") ;;
    *)
      # Both sides hash the same text: "FLOW_REDIS_URL=" + redis_queue, with no newline. Only the verdict is printed.
      want=$(dc_run exec -T backend cat "$FLOW_CONF" | python3 -I -c 'import hashlib, json, sys
conf = json.load(sys.stdin)
print(hashlib.sha256(("FLOW_REDIS_URL=" + str(conf.get("redis_queue", ""))).encode()).hexdigest())' 2>/dev/null) || want=""
      got=$(dc_run exec -T "$FLOW_SERVICE" sh -c "tr '\\0' '\\n' < /proc/$pid/environ | grep '^FLOW_REDIS_URL=' | head -n 1 | tr -d '\\n' | sha256sum | cut -d ' ' -f 1" 2>/dev/null) || got=""
      if [ -n "$want" ] && [ "$want" = "$got" ]; then
        say "   daemon Redis URL: same as redis_queue"
      else
        miss+=("the daemon's Redis URL differs from redis_queue (or is missing)")
      fi
      ;;
  esac
  if [ -n "$FLOW_SIDS" ] && [ "$DRY" = 1 ]; then                                                                 # 7
    say "   [dry-run] would verify sessions: $FLOW_SIDS (verify_sessions saves Flow Session rows, so a dry run skips it)"
  elif [ -n "$FLOW_SIDS" ]; then
    json=$(flow_exec_json verify_sessions "{\"sids\": $(flow_sids_literal)}")
    ok=$(flow_query "$json" verify_ok "${FLOW_URL#http://}")
    if [ "$ok" = True ]; then
      say "   sessions: every checked session loads at ${FLOW_URL#http://}"
    else
      miss+=("a checked session does not load at ${FLOW_URL#http://} (see verify_sessions)")
    fi
    [ -z "$json" ] || flow_save verify-sessions.json "$json"
  fi

  if [ "${#miss[@]}" -eq 0 ]; then return 0; fi
  for m in "${miss[@]}"; do warn "Flow check failed: $m"; done
  if [ "$DRY" = 1 ]; then warn "dry run: these checks would fail on a real run"; return 0; fi
  return 1
}

# ---- rollback text (printed by fail_changed and refresh.sh's rollback_help when the layer is in use) -----------------

flow_rollback_text() {  # the Flow part of the rollback (deploy/README.md section 14); run these before the overlay steps
  cat <<EOF
FLOW (the flow-server layer is in use). Run these steps first:
0. Flow stays paused (pilot switch off) until the last step. Pilot value before the change: ${PRE_PILOT:-unknown}.
1. "$DC" rm -s -f $FLOW_SERVICE      # while dc.sh still has the layer; the container only, no volume is removed
2. "$DC" exec -T backend bench set-config -g flow_server_manager ${PRE_FLOW_MANAGER:-local}
   Keep flow_server_url = $FLOW_URL: a local daemon in backend calls back to itself under that name, and migrated sessions stay valid.
   Only if the owner wants the loopback callback back, before any daemon starts:
   "$DC" exec -T backend bench --site $SITE execute ai_call_center.flow_cutover.revert --kwargs '{"manifest": "${FLOW_MANIFEST:-<no migration manifest>}", "apply": True}'
   then set flow_server_url back to ${PRE_FLOW_URL:-<the previous value>}.
3. the overlay restore block below (recreates the configurator, the app services and the frontend)
4. if the previous manager was local: "$DC" exec -T backend bench flow-server start
5. "$DC" exec -T backend bench --site $SITE set-config ai_call_center_flow_pilot_enabled ${PRE_PILOT:-0}
6. Only after step 1: the layer may be removed from dc.sh. Removed earlier, the running flow-server becomes an orphan that Docker keeps restarting.
   After a rollback to local mode, do not run a plain "up -d" while the layer is still present: flow-server would write supervisor again.
EOF
}
