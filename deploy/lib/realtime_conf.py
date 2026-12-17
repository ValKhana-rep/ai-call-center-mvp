"""Realtime (socket.io) settings of the frappe_docker stack (deploy/README.md section 11).

Used by deploy/create-site.sh and deploy/refresh.sh. Each command reads one Frappe config file
as JSON on stdin and prints only the settings that differ from the wanted values, one
"<scope> <key> <value>" line each. It prints nothing when they are already set, so a re-run
changes nothing. It never prints any other key or value of the file (a site_config.json holds
the database password and the encryption key), and its error messages never contain input.

plan-common  (stdin: sites/common_site_config.json)
    webserver_host = backend and webserver_port = 8000. The websocket service (Frappe
    realtime/utils.js get_url) calls the backend at this address to authenticate each socket.
    Without them it calls the request's Origin, which the frappe_docker nginx template sets to
    FRAPPE_SITE_NAME_HEADER; inside the websocket container that name does not reach the
    backend ("fetch failed").
plan-site PORT  (stdin: sites/<site>/site_config.json; PORT: the published HTTP port)
    socketio_port = PORT, at site level only. frappe-ui pages (Flow chat, CRM, Insights) dial
    host:<socketio_port> whenever the page URL has a port, and their boot gives them
    frappe.conf.socketio_port, the websocket's internal 9000 unless the site overrides it. The
    websocket server reads socketio_port from common_site_config.json only, so it keeps
    listening on 9000, where nginx sends /socket.io. Nothing is planned for port 80 or 443:
    the page URL then has no port and frappe-ui uses the page origin.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

WEBSERVER_HOST = "backend"
WEBSERVER_PORT = 8000
DEFAULT_HTTP_PORTS = frozenset({80, 443})
PORT_RE = re.compile(r"[0-9]{1,5}")
USAGE = (
    "usage: realtime_conf.py plan-common < common_site_config.json\n"
    "       realtime_conf.py plan-site PORT < site_config.json"
)


class RealtimeConfError(Exception):
    """An input the plan cannot use. The message never contains a configuration value."""


def parse_port(text: str) -> int:
    """The published HTTP port: ASCII digits only, 1 to 65535."""
    value = text.strip()
    if not PORT_RE.fullmatch(value) or not 1 <= int(value) <= 65535:
        raise RealtimeConfError("the published HTTP port must be a number from 1 to 65535")
    return int(value)


def wanted_site_port(public_port: int) -> int | None:
    """The site socketio_port the pages need, or None on 80 and 443 (no port in the URL)."""
    return None if public_port in DEFAULT_HTTP_PORTS else public_port


def _same(current: object, wanted: object) -> bool:
    # bench set-config -p stores an int, a hand-set value may be a string: 8090 == "8090" here.
    if current is None or isinstance(current, bool):
        return False
    return str(current) == str(wanted)


def plan_common(common: dict[str, Any]) -> list[tuple[str, str, str]]:
    changes: list[tuple[str, str, str]] = []
    if not _same(common.get("webserver_host"), WEBSERVER_HOST):
        changes.append(("common", "webserver_host", WEBSERVER_HOST))
    if not _same(common.get("webserver_port"), WEBSERVER_PORT):
        changes.append(("common", "webserver_port", str(WEBSERVER_PORT)))
    return changes


def plan_site(site: dict[str, Any], public_port: int) -> list[tuple[str, str, str]]:
    wanted = wanted_site_port(public_port)
    if wanted is None or _same(site.get("socketio_port"), wanted):
        return []
    return [("site", "socketio_port", str(wanted))]


def read_object(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except ValueError:
        raise RealtimeConfError("stdin is not valid JSON") from None
    if not isinstance(value, dict):
        raise RealtimeConfError("stdin is not a JSON object")
    return value


def main(argv: list[str]) -> int:
    try:
        if argv == ["plan-common"]:
            changes = plan_common(read_object(sys.stdin.read()))
        elif len(argv) == 2 and argv[0] == "plan-site":
            port = parse_port(argv[1])
            changes = plan_site(read_object(sys.stdin.read()), port)
        else:
            print(USAGE, file=sys.stderr)
            return 2
    except RealtimeConfError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    for scope, key, value in changes:
        print(f"{scope} {key} {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
