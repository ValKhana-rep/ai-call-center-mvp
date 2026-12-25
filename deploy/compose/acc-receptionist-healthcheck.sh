#!/bin/sh
# Container healthcheck of the voice worker (Containerfile.receptionist).
#
# 1. The worker's own health endpoint (livekit-agents, path /, production port below) must answer 200. It
#    answers 503 at once before the first registration with LiveKit; after a lost connection it answers 503
#    once the SDK's 30 s grace has passed. It also answers 503 when the inference process is gone. It does not
#    look at the drain state: a draining worker answers 200 as long as it is connected.
# 2. Only with the handoff endpoint on: its listener must accept a TCP connection.
#
# Each probe runs under `timeout 2`, so a server that accepts and sends nothing cannot hold it longer. The
# probes do not follow proxy variables. Docker does not restart an unhealthy container by itself
# (deploy/README.md section 12).
set -eu

health_port=8081

# http.client talks to 127.0.0.1 directly: it reads no proxy variable, and a non-200 status (a redirect too) is unhealthy.
timeout 2 python -I -c '
import http.client, sys
conn = http.client.HTTPConnection("127.0.0.1", int(sys.argv[1]), timeout=2)
try:
    conn.request("GET", "/")
    sys.exit(0 if conn.getresponse().status == 200 else 1)
except Exception:
    sys.exit(1)
finally:
    conn.close()
' "$health_port" || { echo "unhealthy: the worker health endpoint did not answer 200"; exit 1; }

if [ "${HANDOFF_ENDPOINT_ENABLED:-false}" != "true" ]; then
  exit 0
fi

timeout 2 python -I -c '
import os, socket, sys
try:
    socket.create_connection((os.environ["HANDOFF_ENDPOINT_HOST"], int(os.environ["HANDOFF_ENDPOINT_PORT"])), 2).close()
except Exception:
    sys.exit(1)
' || { echo "unhealthy: the handoff listener does not accept a connection"; exit 1; }
