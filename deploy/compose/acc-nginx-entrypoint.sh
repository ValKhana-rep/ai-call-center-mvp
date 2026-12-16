#!/bin/bash
# Repo-owned wrapper for the frontend (nginx) container. Installed as /usr/local/bin/nginx-entrypoint.sh,
# which is the frontend's `command` in frappe_docker's compose.yaml. The original frappe_docker script is
# kept byte-for-byte as /usr/local/bin/nginx-entrypoint.upstream.sh (Containerfile.ai-call-center).
#
# Why: the stock template declares static upstreams (`server backend:8000;`, `server websocket:9000;`) and
# has no resolver, so nginx resolves both names once, at start. When a rootless Docker host restores its
# containers it starts them in parallel and ignores depends_on; nginx then exited with
# `[emerg] host not found in upstream "websocket:9000"` and only the restart policy recovered it.
#
# What: wait until both names resolve (a condition, polled every ACC_DNS_POLL_SECONDS, not a fixed sleep),
# bounded by ACC_DNS_WAIT_SECONDS (default 120). On the deadline, exit 1 with a message so the restart policy
# still applies. Otherwise exec the original entrypoint with the same arguments. The nginx template is not
# touched and the upstream script is not edited.
#
# Environment (all optional):
#   ACC_DNS_WAIT_SECONDS           deadline for both names together (default 120)
#   ACC_DNS_POLL_SECONDS           poll interval (default 1)
#   ACC_NGINX_UPSTREAM_ENTRYPOINT  original entrypoint path (default /usr/local/bin/nginx-entrypoint.upstream.sh)
set -eu

UPSTREAM_ENTRYPOINT="${ACC_NGINX_UPSTREAM_ENTRYPOINT:-/usr/local/bin/nginx-entrypoint.upstream.sh}"
WAIT_SECONDS="${ACC_DNS_WAIT_SECONDS:-120}"
POLL_SECONDS="${ACC_DNS_POLL_SECONDS:-1}"
# The static nginx upstreams: compose sets BACKEND=backend:8000 and SOCKETIO=websocket:9000.
WAIT_HOSTS="backend websocket"

deadline=$(($(date +%s) + WAIT_SECONDS))
for host in $WAIT_HOSTS; do
  until getent hosts "$host" >/dev/null 2>&1; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "nginx-entrypoint: '$host' did not resolve within ${WAIT_SECONDS}s; exiting 1 so the restart policy applies" >&2
      exit 1
    fi
    sleep "$POLL_SECONDS"
  done
  echo "nginx-entrypoint: '$host' resolves"
done

exec "$UPSTREAM_ENTRYPOINT" "$@"
