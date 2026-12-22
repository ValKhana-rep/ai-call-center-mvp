#!/usr/bin/env bash
set -euo pipefail

# Create (or resume) the Frappe site and install the pinned apps, idempotently.
#
# Credentials: deploy/compose/.env is the ONE file given to both this script and Docker Compose
# (`--env-file`). deploy/lib/envfile.py accepts only the dotenv subset on which both parsers agree
# and rejects anything else (inline comments, interpolation, escapes, duplicates, multi-line) and
# any CHANGE_ME* placeholder for DB_PASSWORD, ADMIN_PASSWORD and N8N_ENCRYPTION_KEY. Passwords go
# to `bench new-site` over stdin, never as CLI arguments.
#
# Site states (see deploy/README.md §4):
#   (i)   sites/<site> absent                   -> bench new-site, then install apps
#   (ii)  sites/<site> present, not bootstrapped -> STOP with recovery instructions (never deletes)
#   (iii) site bootstrapped                     -> skip new-site; install only missing apps
# Then `bench migrate` and `bench version` run every time.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${ENV_FILE:-${REPO_ROOT}/deploy/compose/.env}"
FRAPPE_DOCKER_DIR="${FRAPPE_DOCKER_DIR:-/opt/frappe_docker}"
SITE_NAME="${SITE_NAME:-demo-clinic.localhost}"
# Compose project the stack runs under (dc.sh uses acc-demo, Preview acc-preview). Default: the historical name.
COMPOSE_PROJECT="${COMPOSE_PROJECT:-frappe}"
if ! [[ "${COMPOSE_PROJECT}" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
  echo "Error: COMPOSE_PROJECT must match ^[a-z0-9][a-z0-9_-]*\$ (got a value that does not)" >&2
  exit 1
fi
# MariaDB host scope for the site's DB user. Must cover the backend containers' addresses on the
# Compose network; the default matches Docker's default bridge pools (172.17.0.0/16-172.31.0.0/16).
DB_USER_HOST_SCOPE="${DB_USER_HOST_SCOPE:-172.%.%.%}"
APPS_IN_ORDER=(telephony erpnext crm helpdesk insights ai_call_center)

ENVFILE=(python3 "${REPO_ROOT}/deploy/lib/envfile.py")

echo "=== Preflight: ${ENV_FILE} (strict dotenv subset, no placeholders) ==="
"${ENVFILE[@]}" check "${ENV_FILE}"

echo "=== Preflight: frappe_docker checkout used by Compose ==="
python3 "${REPO_ROOT}/deploy/lib/pins.py" verify-frappe-docker "${FRAPPE_DOCKER_DIR}"

FRAPPE_COMPOSE=(
  docker compose -p "${COMPOSE_PROJECT}"
  --env-file "${ENV_FILE}"
  -f "${FRAPPE_DOCKER_DIR}/compose.yaml"
  -f "${FRAPPE_DOCKER_DIR}/overrides/compose.mariadb.yaml"
  -f "${FRAPPE_DOCKER_DIR}/overrides/compose.redis.yaml"
  -f "${REPO_ROOT}/deploy/compose/compose.pins.yaml"
  -f "${REPO_ROOT}/deploy/compose/compose.flow-server.yaml"
  -f "${REPO_ROOT}/deploy/compose/compose.noproxy-local.yaml"
)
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
FRAPPE_COMPOSE+=("${HDR_OVERLAY_ARGS[@]}")
# The Demo Wren edge overlay (deploy/README.md section 13): the frontend joins wren_edge so nginx reaches wren-demo.
# This script builds its own compose list (not through dc.sh), so it takes an explicit opt-in. Demo only: never set
# it for another stack. The file is tracked, so its presence decides nothing.
if [ "${WREN_FRONTEND_OVERLAY:-0}" = "1" ]; then
  FRAPPE_COMPOSE+=(-f "${REPO_ROOT}/deploy/compose/compose.wren-frontend.yaml")
  printf 'Wren edge overlay requested (WREN_FRONTEND_OVERLAY=1): included in every compose call\n'
fi
backend() { "${FRAPPE_COMPOSE[@]}" exec -T backend "$@"; }

echo "=== Preflight: compose project ${COMPOSE_PROJECT} (COMPOSE_PROJECT) ==="
if [ -z "$("${FRAPPE_COMPOSE[@]}" ps -q backend)" ]; then
  echo "Error: no running backend in compose project ${COMPOSE_PROJECT}; set COMPOSE_PROJECT" >&2
  exit 1
fi

echo "=== Preflight: common_site_config.json must not pre-answer new-site prompts ==="
backend cat sites/common_site_config.json | python3 -c '
import json, sys
conf = json.load(sys.stdin)
bad = sorted(k for k in ("root_password", "mariadb_root_password", "admin_password") if k in conf)
if bad:
    sys.exit("Error: sites/common_site_config.json sets " + ", ".join(bad) +
             "; remove them (bench new-site would skip its stdin prompts and misread the input)")
'

site_state() {
  if ! backend test -d "sites/${SITE_NAME}"; then
    echo absent
  elif backend test -f "sites/${SITE_NAME}/site_config.json" \
    && backend bench --site "${SITE_NAME}" list-apps >/dev/null 2>&1; then
    echo bootstrapped
  else
    echo partial
  fi
}

state="$(site_state)"
echo "Site ${SITE_NAME}: ${state}"
case "${state}" in
  absent)
    DB_PASSWORD="$("${ENVFILE[@]}" get "${ENV_FILE}" DB_PASSWORD)"
    ADMIN_PASSWORD="$("${ENVFILE[@]}" get "${ENV_FILE}" ADMIN_PASSWORD)"
    # frappe v16.56.0 prompts exactly twice with no TTY (`exec -T`), reading stdin in this order:
    #   1. frappe/database/mariadb/setup_db.py  getpass("MySQL root password: ")
    #   2. frappe/utils/install.py              getpass("Set Administrator password: ")
    # (only when common_site_config has no root_password / admin_password, checked above).
    printf '%s\n%s\n' "${DB_PASSWORD}" "${ADMIN_PASSWORD}" | \
      backend bench new-site "${SITE_NAME}" --mariadb-user-host-login-scope="${DB_USER_HOST_SCOPE}"
    unset DB_PASSWORD ADMIN_PASSWORD
    ;;
  bootstrapped)
    echo "Site already bootstrapped; skipping bench new-site."
    ;;
  partial)
    cat >&2 <<EOF
Error: sites/${SITE_NAME} exists but the site is not bootstrapped (missing site_config.json or
\`bench --site ${SITE_NAME} list-apps\` cannot connect). This script never deletes a site.
Safe recovery (deploy/README.md §4):
  1. Inspect: $(printf "%q " "${FRAPPE_COMPOSE[@]}") exec backend ls -la sites/${SITE_NAME}
     and the db_name in sites/${SITE_NAME}/site_config.json (if present).
  2. If it is a failed first creation with no data to keep, drop it explicitly:
     $(printf "%q " "${FRAPPE_COMPOSE[@]}") exec backend bench drop-site ${SITE_NAME} --no-backup --force
     (prompts for the MariaDB root password), or move sites/${SITE_NAME} aside and drop its
     database manually.
  3. Re-run this script.
EOF
    exit 1
    ;;
esac

# Persist the site's encryption_key before anything stores a secret (deploy/README.md §4). Frappe
# v16.56.0 generates it lazily on first use (frappe.utils.password.get_encryption_key) and request-
# serving processes cache site_config.json for up to 60 s; a process whose cached config predates the
# key generates a different one and overwrites site_config.json, so secrets (e.g. API secrets)
# encrypted under the first key can no longer be decrypted. Idempotent; output discarded (never
# print the key).
backend bench --site "${SITE_NAME}" execute frappe.utils.password.get_encryption_key >/dev/null

installed="$(backend bench --site "${SITE_NAME}" list-apps)"
echo "Installed apps:"
echo "${installed}"
for app in "${APPS_IN_ORDER[@]}"; do
  if awk '{print $1}' <<<"${installed}" | grep -qx "${app}"; then
    echo "${app}: already installed, skipping"
  else
    backend bench --site "${SITE_NAME}" install-app "${app}"
  fi
done

# Realtime (socket.io) settings, idempotent (deploy/README.md section 11). deploy/lib/realtime_conf.py
# prints only the settings that differ (nothing when current); the config files are piped to it and
# are never written to the host.
#   common_site_config.json: webserver_host=backend, webserver_port=8000. The websocket service
#     authenticates each socket by calling the backend; without them it calls the Origin, which
#     nginx sets to the site name, and that name does not reach the backend from inside it.
#   the site's site_config.json: socketio_port = HTTP_PUBLISH_PORT. frappe-ui pages opened on a URL
#     with a port dial that port; the websocket keeps listening on 9000, because it reads
#     socketio_port from the common config only. Not set for 80 or 443. Written before
#     `bench migrate`, which clears the cached boot info.
echo "=== Realtime (socket.io) settings ==="
REALTIME=(python3 "${REPO_ROOT}/deploy/lib/realtime_conf.py")
HTTP_PUBLISH_PORT="$("${ENVFILE[@]}" get "${ENV_FILE}" HTTP_PUBLISH_PORT 2>/dev/null || true)"
HTTP_PUBLISH_PORT="${HTTP_PUBLISH_PORT:-8080}" # the default of compose/compose.noproxy-local.yaml
common_plan="$(backend cat sites/common_site_config.json | "${REALTIME[@]}" plan-common)"
if [ -n "${common_plan}" ]; then
  while read -r scope key value; do
    case "${scope} ${key}" in
      "common webserver_host") backend bench set-config -g "${key}" "${value}" ;;
      "common webserver_port") backend bench set-config -gp "${key}" "${value}" ;;
      *)
        echo "Error: unexpected realtime setting ${scope} ${key}" >&2
        exit 1
        ;;
    esac
  done <<<"${common_plan}"
  common_after="$(backend cat sites/common_site_config.json | "${REALTIME[@]}" plan-common)"
  if [ -n "${common_after}" ]; then
    echo "Error: realtime settings did not persist (deploy/README.md section 11)" >&2
    exit 1
  fi
  # The websocket reads common_site_config.json only at its start, and nginx resolves the websocket
  # only at its own start, so restart the websocket first, then the frontend. Only the re-read above
  # runs between the write and the restart. If the script stops in between, a retry finds nothing to
  # change and does not restart: then restart websocket and frontend by hand.
  "${FRAPPE_COMPOSE[@]}" restart websocket
  "${FRAPPE_COMPOSE[@]}" restart frontend
fi
site_plan="$(backend cat "sites/${SITE_NAME}/site_config.json" | "${REALTIME[@]}" plan-site "${HTTP_PUBLISH_PORT}")"
if [ -n "${site_plan}" ]; then
  read -r scope key value <<<"${site_plan}"
  if [ "${scope} ${key}" != "site socketio_port" ]; then
    echo "Error: unexpected realtime setting ${scope} ${key}" >&2
    exit 1
  fi
  backend bench --site "${SITE_NAME}" set-config -p socketio_port "${value}"
fi
site_after="$(backend cat "sites/${SITE_NAME}/site_config.json" | "${REALTIME[@]}" plan-site "${HTTP_PUBLISH_PORT}")"
if [ -n "${site_after}" ]; then
  echo "Error: realtime settings did not persist (deploy/README.md section 11)" >&2
  exit 1
fi
if [ -n "${common_plan}" ]; then rt_common_state=updated; else rt_common_state=unchanged; fi
if [ -n "${site_plan}" ]; then rt_site_state=updated; else rt_site_state=unchanged; fi
echo "Realtime settings: common ${rt_common_state}, site socketio_port ${rt_site_state}"

# Flow daemon settings (deploy/README.md section 14). The daemon runs in the flow-server service only, so every
# other container must treat it as supervised (no local start). Its callback goes to the backend service.
# Preflight first: a local daemon that answers is never handed over here (flow-cutover.sh does that, with a drain
# and a callback migration). The backend must mount the flow-runtime volume (it comes from the flow-server layer).
echo "=== Flow daemon settings (flow-server service) ==="
flow_status_out="$(backend bench flow-server status 2>/dev/null || true)"
# key=value lines with sentinels, so an unset key is still a line (a bare command substitution would lose it)
flow_conf="$(backend cat sites/common_site_config.json | python3 -c '
import json, sys
conf = json.load(sys.stdin)
print("manager=" + str(conf.get("flow_server_manager") or "unset"))
print("url=" + str(conf.get("flow_server_url") or "unset"))
')"
flow_manager="$(sed -n 's/^manager=//p' <<<"${flow_conf}")"
flow_url="$(sed -n 's/^url=//p' <<<"${flow_conf}")"
if [[ "${flow_status_out}" == "flow server running on "* ]] && [ "${flow_manager}" != supervisor ]; then
  echo "Error: a local Flow daemon is running; run deploy/flow-cutover.sh (deploy/README.md section 14) instead" >&2
  exit 1
fi
backend_cid="$("${FRAPPE_COMPOSE[@]}" ps -q backend)"
flow_mount="$(docker inspect "${backend_cid}" --format '{{range .Mounts}}{{if eq .Destination "/home/frappe/frappe-bench/flow-server"}}{{.Name}}{{end}}{{end}}')"
if [ "${flow_mount}" != "${COMPOSE_PROJECT}_flow-runtime" ]; then
  echo "Error: the backend does not mount ${COMPOSE_PROJECT}_flow-runtime; recreate the app services with compose.flow-server.yaml first" >&2
  exit 1
fi
if [ "${flow_manager}" != supervisor ]; then backend bench set-config -g flow_server_manager supervisor; fi
if [ "${flow_url}" != "http://backend:8000" ]; then backend bench set-config -g flow_server_url http://backend:8000; fi
# flow-server depends on the configurator and redis-queue; with them in place it starts here, before the migrate.
"${FRAPPE_COMPOSE[@]}" up -d --wait flow-server

backend bench --site "${SITE_NAME}" migrate
backend bench --site "${SITE_NAME}" version
