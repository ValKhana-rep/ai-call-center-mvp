#!/usr/bin/env bash
# TEMPLATE ONLY - not executed by CI or by any script in this repository.
#
# Gate B technical prep: serve the Desk site and the staff join page over HTTPS on the TAILNET ONLY,
# so browsers grant microphone and screen-share access (a secure context). Run by the operator on the
# host, after owner approval, and only after checking the exact `tailscale` syntax for the installed
# version (`tailscale serve --help`). Never use `tailscale funnel`: Funnel is public exposure.
#
# Placeholders (set in the operator's shell, never committed):
#   DESK_PORT   loopback port of the Frappe site (for example the bench web port)
#   JOIN_PORT   loopback port of the staff join page (agent/demo served on 127.0.0.1)
set -euo pipefail

: "${DESK_PORT:?set DESK_PORT to the loopback port of the Frappe site}"
: "${JOIN_PORT:?set JOIN_PORT to the loopback port of the staff join page}"

# Desk on the tailnet's HTTPS port 443 (tailnet certificate issued by Tailscale).
tailscale serve --bg --https=443 "http://127.0.0.1:${DESK_PORT}"

# Staff join page on a second HTTPS port. Its origin must equal HANDOFF_STAFF_ORIGIN exactly.
tailscale serve --bg --https=8443 "http://127.0.0.1:${JOIN_PORT}"

# Show what is served; confirm there is NO funnel (public) entry.
tailscale serve status
tailscale funnel status || true
