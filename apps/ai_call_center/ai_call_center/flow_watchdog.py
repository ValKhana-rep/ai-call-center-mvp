"""Scheduler watchdog for the Frappe Flow daemon (S1-14).

``frappe.flow.daemon.lifecycle.start()`` launches the Flow daemon detached. Nothing restarts it after a
backend container is recreated, so Flow pilot sessions stop answering until someone starts it again.
:func:`ensure_flow_daemon` runs every five minutes (``scheduler_events`` in hooks.py) and restarts it:

* Flow is in use only when the pilot switch ``ai_call_center_flow_pilot_enabled`` is strictly true
  (:data:`ai_call_center.flow_pilot.ENABLED_KEY`). Otherwise the call does nothing.
* A supervised daemon (``flow_server_manager`` = ``supervisor``) is restarted by its process manager,
  so the call leaves it.
* The health check and the restart are :func:`frappe.flow.daemon.lifecycle.ensure_running`, which holds its
  own file lock and restarts a daemon that does not answer. The call returns True only when it started one.
* The whole call runs under a short Redis lock (``SET NX EX``, :data:`LOCK_TTL_SECONDS`) that holds a
  unique owner value. A call that finds the lock held does nothing, so two workers that run at once
  check the daemon once. The lock is released only by the call that took it (compare-and-delete).
* A restart writes one ``AI Action Log`` row (:data:`RESTART_ACTION`, names only). A failure is written to
  ``Error Log`` with a sanitized traceback and is never raised, so the scheduler keeps running.
* A start that finds a daemon already answering (a race with another starter) is not a failure.
"""

from __future__ import annotations

import uuid

import frappe
from frappe.flow.daemon import lifecycle

from ai_call_center import boundary, flow_pilot, nod_mcp

LOGGER = "ai_call_center.flow_watchdog"
RESTART_ACTION = "flow_daemon_restart"
LOCK_KEY = "ai_call_center:flow_watchdog:lock"
# Shorter than the 5-minute schedule. The lock is also released at the end of each call.
LOCK_TTL_SECONDS = 120
ALREADY_ANSWERS = "already answers"
# Delete the lock only while it still holds this call's owner value (compare-and-delete, one atomic step).
_RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
	return redis.call('del', KEYS[1])
end
return 0
"""


def ensure_flow_daemon() -> str:
	"""``scheduler_events`` cron ``*/5 * * * *``. Returns the outcome: ``idle`` (Flow not in use),
	``locked`` (another worker is checking), ``running``, ``supervised``, ``started`` or ``failed``.
	Never raises."""
	try:
		if not nod_mcp.flag_enabled(flow_pilot.ENABLED_KEY):
			return "idle"
		owner = _acquire()
		if owner is None:
			return "locked"
		try:
			return _ensure_locked()
		finally:
			_release(owner)
	except Exception as exc:
		_log_failure(exc)
		return "failed"


def _acquire() -> str | None:
	"""A fresh owner value when this call takes the lock, else None."""
	owner = uuid.uuid4().hex
	if frappe.cache.set(LOCK_KEY, owner, nx=True, ex=LOCK_TTL_SECONDS):
		return owner
	return None


def _release(owner: str) -> None:
	frappe.cache.eval(_RELEASE_SCRIPT, 1, LOCK_KEY, owner)


def _ensure_locked() -> str:
	if lifecycle.supervised():
		return "supervised"
	try:
		restarted = lifecycle.ensure_running()
	except RuntimeError as exc:
		if ALREADY_ANSWERS in str(exc):
			return "running"
		raise
	if not restarted:
		return "running"
	boundary.log_action(action=RESTART_ACTION, result_code="restarted", outcome="success")
	frappe.db.commit()
	return "started"


def _log_failure(exc: BaseException) -> None:
	"""Exception type and frames only (:func:`boundary.sanitized_traceback`): no message, locals or paths."""
	try:
		frappe.db.rollback()
		frappe.log_error(
			title="ai_call_center: flow daemon watchdog failed",
			message=boundary.sanitized_traceback(exc),
		)
		frappe.db.commit()
	except Exception:
		frappe.logger(LOGGER, allow_site=True).error("flow daemon watchdog could not record its failure")
