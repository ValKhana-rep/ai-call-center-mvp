"""Health alarm for the Frappe Flow daemon (S1-14). It never starts anything.

The daemon runs in the ``flow-server`` Compose service (``FLOW_SERVER_MANAGER=supervisor``, see
deploy/compose/compose.flow-server.yaml and deploy/README.md section 12). Only that container may start it.
A scheduler container cannot do it: a daemon started there would live in the wrong container, and its socket
would be invisible to the backend. So this scheduler job only looks at the socket and records a problem.

:func:`check_flow_daemon` runs every five minutes (``scheduler_events`` in hooks.py):

* Flow is in use only when the pilot switch ``ai_call_center_flow_pilot_enabled`` is strictly true
  (:data:`ai_call_center.flow_pilot.ENABLED_KEY`). Otherwise the call does nothing.
* The daemon answers on its socket (``lifecycle.healthy``) -> ``running``; a stale alarm marker is cleared.
* It does not answer -> ``down``. One ``Error Log`` row is written per :data:`ALARM_WINDOW_SECONDS`, de-duplicated
  with a Redis marker (``SET NX EX``), so a long outage does not flood the log. The row names no paths or secrets.
* Any unexpected error in the check is treated as ``down`` and never raised, so the scheduler keeps running.
"""

from __future__ import annotations

import frappe
from frappe.flow.daemon import lifecycle

from ai_call_center import flow_pilot, nod_mcp

LOGGER = "ai_call_center.flow_watchdog"
ALARM_KEY = "ai_call_center:flow_watchdog:down_alarm"
ALARM_WINDOW_SECONDS = 3600
ALARM_TITLE = "ai_call_center: flow daemon not answering"
ALARM_MESSAGE = (
	"The Flow daemon does not answer on its socket. Check the flow-server service "
	"(docker compose ps flow-server; docker compose logs flow-server). This job does not start it."
)


def check_flow_daemon() -> str:
	"""``scheduler_events`` cron ``*/5 * * * *``. Returns ``idle`` (Flow not in use), ``running``, ``down`` or
	``failed``. It starts nothing. Never raises."""
	try:
		if not nod_mcp.flag_enabled(flow_pilot.ENABLED_KEY):
			return "idle"
		if _answering():
			frappe.cache.delete(ALARM_KEY)
			return "running"
		_alarm()
		return "down"
	except Exception:
		frappe.logger(LOGGER, allow_site=True).error("flow daemon health check failed")
		return "failed"


def _answering() -> bool:
	"""True only when the socket exists and the daemon answers its health probe. A failed probe is not a crash."""
	try:
		return bool(lifecycle.socket_path().exists()) and bool(lifecycle.healthy())
	except Exception:
		return False


def _alarm() -> None:
	"""Write one Error Log row unless one was written within the alarm window."""
	if not frappe.cache.set(ALARM_KEY, "1", nx=True, ex=ALARM_WINDOW_SECONDS):
		return
	try:
		frappe.log_error(title=ALARM_TITLE, message=ALARM_MESSAGE)
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		frappe.cache.delete(ALARM_KEY)  # the next run may try again; never a silent hour
		raise  # check_flow_daemon logs it and returns "failed"
