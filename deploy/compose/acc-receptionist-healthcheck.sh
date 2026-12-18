#!/bin/sh
# Container healthcheck of the voice worker (Containerfile.receptionist). With the handoff endpoint
# off there is no listener to probe, so the check passes while the container runs. With it on, the
# always-on listener must accept a TCP connection on HANDOFF_ENDPOINT_HOST:HANDOFF_ENDPOINT_PORT.
set -eu

if [ "${HANDOFF_ENDPOINT_ENABLED:-false}" != "true" ]; then
  exit 0
fi

exec python -c "import os, socket; socket.create_connection((os.environ['HANDOFF_ENDPOINT_HOST'], int(os.environ['HANDOFF_ENDPOINT_PORT'])), 3).close()"
