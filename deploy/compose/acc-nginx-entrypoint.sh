#!/bin/bash
# Repo-owned wrapper for the frontend (nginx) container. Installed as /usr/local/bin/nginx-entrypoint.sh,
# which is the frontend's `command` in frappe_docker's compose.yaml. The original frappe_docker script is
# kept byte-for-byte as /usr/local/bin/nginx-entrypoint.upstream.sh (Containerfile.ai-call-center).
#
# Why: the upstream script writes BACKEND and SOCKETIO (host:port; compose sets backend:8000 and
# websocket:9000) into static `server` lines of the nginx template, which has no resolver, so nginx
# resolves those names once, at start. When a rootless Docker host restores its containers it starts them
# in parallel and ignores depends_on; nginx then exited with
# `[emerg] host not found in upstream "websocket:9000"` and only the restart policy recovered it.
#
# What: take the host part of BACKEND and of SOCKETIO, the same variables nginx uses, and wait until each
# resolves with `getent ahosts` (a condition, polled every ACC_DNS_POLL_SECONDS, not a fixed sleep), under
# one shared deadline of ACC_DNS_WAIT_SECONDS. A value that is unset or empty, 0.0.0.0, localhost or an
# IPv4/IPv6 literal is not waited for; if nothing is left, the upstream script runs at once, as without this
# wrapper. On the deadline, exit 1 with a message so the restart policy still applies. Otherwise exec the
# original entrypoint with the same arguments. The nginx template is not touched and the upstream script is
# not edited.
#
# Environment (all optional):
#   BACKEND, SOCKETIO              read only, as the upstream script uses them (host:port, [ipv6]:port)
#   ACC_DNS_WAIT_SECONDS           deadline for all names together, non-negative integer (default 120)
#   ACC_DNS_POLL_SECONDS           poll interval, non-negative integer (default 1; 0 polls without
#                                  delay and is meant for tests)
#   ACC_NGINX_UPSTREAM_ENTRYPOINT  original entrypoint path (default /usr/local/bin/nginx-entrypoint.upstream.sh)
#   ACC_NGINX_LIMIT_DRY_RUN        "off" enforces the request limits; unset, empty or anything else keeps
#                                  the dry run (deploy/README.md section 15)
#   ACC_NGINX_LIMIT_MODE_FILE      include that holds the mode (default
#                                  /etc/nginx/snippets/acc_limits_mode.conf; written only if it exists)
set -eu

UPSTREAM_ENTRYPOINT="${ACC_NGINX_UPSTREAM_ENTRYPOINT:-/usr/local/bin/nginx-entrypoint.upstream.sh}"
DEFAULT_WAIT_SECONDS=120
DEFAULT_POLL_SECONDS=1

# Print a validated non-negative integer: the value of variable $1. Unset or empty means default $2;
# only a non-empty invalid value also produces a warning (and default $2).
# At most 9 digits, so the arithmetic below cannot overflow; 10# keeps a leading zero from meaning octal.
seconds_setting() {
  local name="$1" default="$2" value
  value="${!name:-$default}"
  case "$value" in
    *[!0-9]*)
      echo "nginx-entrypoint: warning: $name='$value' is not a non-negative integer; using $default" >&2
      value="$default"
      ;;
  esac
  if [ "${#value}" -gt 9 ]; then
    echo "nginx-entrypoint: warning: $name='$value' is too large; using $default" >&2
    value="$default"
  fi
  echo $((10#$value))
}

# Print the host part of a host:port value. [v6]:port gives v6; a bare IPv6 literal is printed whole.
host_part() {
  local value="$1"
  case "$value" in
    \[*) value="${value#\[}"; value="${value%%\]*}" ;;
    *:*:*) ;;
    *) value="${value%%:*}" ;;
  esac
  printf '%s' "$value"
}

# Succeed when a host needs no DNS wait: empty, 0.0.0.0, localhost, or an IP literal.
no_wait_needed() {
  local host="$1"
  case "$host" in
    '' | 0.0.0.0 | localhost) return 0 ;;
    *:*) return 0 ;; # IPv6 literal (a DNS name never contains a colon)
  esac
  [[ "$host" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

WAIT_SECONDS="$(seconds_setting ACC_DNS_WAIT_SECONDS "$DEFAULT_WAIT_SECONDS")"
POLL_SECONDS="$(seconds_setting ACC_DNS_POLL_SECONDS "$DEFAULT_POLL_SECONDS")"

if [ ! -f "$UPSTREAM_ENTRYPOINT" ] || [ ! -x "$UPSTREAM_ENTRYPOINT" ]; then
  echo "nginx-entrypoint: upstream entrypoint '$UPSTREAM_ENTRYPOINT' is missing or not executable; exiting 1" >&2
  exit 1
fi

# Request-limit mode (nginx-acc-limits.conf), written before nginx reads it. Only "off" enforces.
LIMIT_MODE_FILE="${ACC_NGINX_LIMIT_MODE_FILE:-/etc/nginx/snippets/acc_limits_mode.conf}"
if [ -f "$LIMIT_MODE_FILE" ]; then
  case "${ACC_NGINX_LIMIT_DRY_RUN:-on}" in
    on) dry_run=on ;;
    off) dry_run=off ;;
    *)
      echo "nginx-entrypoint: warning: ACC_NGINX_LIMIT_DRY_RUN is not 'on' or 'off'; using on" >&2
      dry_run=on
      ;;
  esac
  printf 'limit_req_dry_run %s;\n' "$dry_run" >"$LIMIT_MODE_FILE"
  echo "nginx-entrypoint: request limit dry run is $dry_run"
fi

wait_hosts=()
for var in BACKEND SOCKETIO; do
  host="$(host_part "${!var:-}")"
  if no_wait_needed "$host"; then
    continue
  fi
  case " ${wait_hosts[*]-} " in
    *" $host "*) ;;
    *) wait_hosts+=("$host") ;;
  esac
done

if [ "${#wait_hosts[@]}" -eq 0 ]; then
  exec "$UPSTREAM_ENTRYPOINT" "$@"
fi

echo "nginx-entrypoint: waiting up to ${WAIT_SECONDS}s for: ${wait_hosts[*]}" >&2
deadline=$(($(date +%s) + WAIT_SECONDS))
for host in "${wait_hosts[@]}"; do
  until getent ahosts "$host" >/dev/null 2>&1; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "nginx-entrypoint: '$host' did not resolve within ${WAIT_SECONDS}s; exiting 1 so the restart policy applies" >&2
      exit 1
    fi
    sleep "$POLL_SECONDS"
  done
  echo "nginx-entrypoint: '$host' resolves"
done

exec "$UPSTREAM_ENTRYPOINT" "$@"
