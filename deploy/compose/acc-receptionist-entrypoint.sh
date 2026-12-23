#!/bin/sh
# Image ENTRYPOINT of the voice worker (Containerfile.receptionist). It loads each known credential
# from a read-only file under $RECEPTIONIST_SECRETS_DIR (default /run/secrets, a bind mount of the
# host's secrets directory; one file per variable, named exactly like the variable) into the process
# environment, then execs the worker. No value is printed. A missing file is simply not loaded, so
# the worker's own configuration check names any variable that is still absent. An unreadable file
# stops the start (set -e), so a half-configured worker never runs.
set -eu

SECRETS_DIR="${RECEPTIONIST_SECRETS_DIR:-/run/secrets}"

# Not in this list on purpose: the worker reads its call-action key file itself (deploy/README.md section 16).

for name in \
  LIVEKIT_API_KEY \
  LIVEKIT_API_SECRET \
  GOOGLE_API_KEY \
  OPENROUTER_API_KEY \
  FRAPPE_RECEPTIONIST_API_KEY \
  FRAPPE_RECEPTIONIST_API_SECRET \
  FRAPPE_TRUSTED_RUNTIME_API_KEY \
  FRAPPE_TRUSTED_RUNTIME_API_SECRET \
  ACC_CALL_ADMISSION_KEY
do
  file="${SECRETS_DIR}/${name}"
  if [ -f "$file" ]; then
    value="$(cat "$file")"
    export "${name}=${value}"
  fi
done
unset name file value

exec "$@"
