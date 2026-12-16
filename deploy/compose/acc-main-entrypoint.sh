#!/bin/bash
# Repo-owned replacement for frappe_docker's resources/core/main-entrypoint.sh (v4.2.0), the image
# ENTRYPOINT of the backend, queue and scheduler services. Installed as /usr/local/bin/entrypoint.sh
# (Containerfile.ai-call-center, backend stage). Behaviour is unchanged except that the asset link is
# idempotent.
#
# Why: backend and scheduler start in parallel on the same `sites` volume and both run this script.
# The upstream script does `rm -rf sites/assets; ln -s <baked> sites/assets`. When one container has
# already created the link, the other `ln -s` lands inside the linked directory and fails with
# `File exists` (observed on the scheduler after a host reboot), so the scheduler exits.
set -e

umask 0002

ASSETS_PATH="${ACC_ASSETS_PATH:-/home/frappe/frappe-bench/sites/assets}"
BAKED_PATH="${ACC_BAKED_PATH:-/home/frappe/frappe-bench/assets}"

echo "Linking fresh assets to volume..."
# A real directory (not a link) is removed, as upstream does. An existing link is left for ln -sfn to replace.
if [ -d "$ASSETS_PATH" ] && [ ! -L "$ASSETS_PATH" ]; then
  rm -rf "$ASSETS_PATH"
fi
mkdir -p "$(dirname "$ASSETS_PATH")"
# -n: a link to a directory is replaced, not followed (without it ln creates the link inside the directory).
# -f: an existing link is replaced. If another container wins the race between the two steps, accept the
# same end state and fail on anything else.
if ! ln -sfn "$BAKED_PATH" "$ASSETS_PATH" 2>/dev/null; then
  if [ "$(readlink "$ASSETS_PATH" 2>/dev/null || true)" != "$BAKED_PATH" ]; then
    echo "Could not link $ASSETS_PATH to $BAKED_PATH" >&2
    exit 1
  fi
fi

exec "$@"
