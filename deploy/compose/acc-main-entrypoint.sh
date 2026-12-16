#!/bin/bash
# Repo-owned replacement for frappe_docker's resources/core/main-entrypoint.sh (v4.2.0), the image
# ENTRYPOINT. Installed as /usr/local/bin/entrypoint.sh (Containerfile.ai-call-center, backend stage).
# Every long-running service of the image runs it on start: backend, queue-short, queue-long, scheduler,
# websocket and frontend (the frontend runs it before nginx-entrypoint.sh). Behaviour is unchanged except
# that the asset link is idempotent and safe when several of them run it at once.
#
# Derived from frappe_docker v4.2.0 resources/core/main-entrypoint.sh (MIT, Copyright (c) 2017 Frappe
# Technologies Pvt. Ltd.; notice in deploy/compose/LICENSE.frappe_docker).
#
# Why: those services start in parallel on the same `sites` volume. The upstream script does
# `rm -rf sites/assets; ln -s <baked> sites/assets`. When one container has already created the link, the
# next `ln -s` lands inside the linked directory and fails with `File exists` (observed on the scheduler
# after a host reboot), so that container exits.
#
# ACC_ASSETS_PATH and ACC_BAKED_PATH exist only so tests can point the script at temporary directories;
# deployments do not set them.
set -e

umask 0002

ASSETS_PATH="${ACC_ASSETS_PATH:-/home/frappe/frappe-bench/sites/assets}"
BAKED_PATH="${ACC_BAKED_PATH:-/home/frappe/frappe-bench/assets}"

echo "Linking fresh assets to volume..."
# A real directory (not a link) is removed, as upstream does. An existing link is left for ln to replace.
# Another container may be removing the same directory at the same time, so a failure here is ignored: the
# ln and readlink check below decide the outcome.
rm_err=""
if [ -d "$ASSETS_PATH" ] && [ ! -L "$ASSETS_PATH" ]; then
  rm_err=$(rm -rf "$ASSETS_PATH" 2>&1) || true
fi
mkdir -p "$(dirname "$ASSETS_PATH")"
# -T: the link name is never treated as a directory to link into, so a nested sites/assets/assets link is
# never created (ln fails instead). -n: same for an existing link to a directory. -f: an existing link is
# replaced. If another container wins the race, accept the same end state and fail on anything else.
if ! ln_error="$(ln -sfnT "$BAKED_PATH" "$ASSETS_PATH" 2>&1)"; then
  if [ "$(readlink "$ASSETS_PATH" 2>/dev/null || true)" != "$BAKED_PATH" ]; then
    echo "Could not link $ASSETS_PATH to $BAKED_PATH: ${ln_error:-ln failed with no message}${rm_err:+ (earlier rm: $rm_err)}" >&2
    exit 1
  fi
fi

exec "$@"
