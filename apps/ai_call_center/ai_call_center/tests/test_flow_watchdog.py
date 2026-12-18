"""Flow daemon watchdog (S1-14, flow_watchdog.py): a stopped daemon is restarted once, nothing else.

Every call to ``frappe.flow.daemon.lifecycle`` is a mock, and so are the cache lock, the database commit and
the logging, so no row is written and no daemon is started. The CI residue check sees nothing from these
tests.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import ANY, MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import boundary, flow_pilot, flow_watchdog, nod_mcp

ANSWERING_RACE = "a flow server already answers on /run/flow.sock; stop it by hand"


class _Harness:
	"""Patches the daemon, the Redis lock, the database and the log writers for one test."""

	def __init__(self, testcase: FrappeTestCase, *, enabled: bool = True, restarted: bool = True) -> None:
		self.lifecycle = MagicMock(name="lifecycle")
		self.lifecycle.supervised.return_value = False
		self.lifecycle.ensure_running.return_value = restarted
		self.cache = MagicMock(name="cache")
		self.cache.set.return_value = True
		self.db = MagicMock(name="db")
		self.log_action = MagicMock(name="log_action")
		self.log_error = MagicMock(name="log_error")
		self.enabled = enabled
		self._patches: list[Any] = [
			patch.object(flow_watchdog, "lifecycle", self.lifecycle),
			patch.object(frappe, "cache", self.cache),
			patch.object(frappe, "db", self.db),
			patch.object(frappe, "log_error", self.log_error),
			patch.object(boundary, "log_action", self.log_action),
			patch.object(nod_mcp, "flag_enabled", side_effect=self._flag),
		]
		for item in self._patches:
			item.start()
			testcase.addCleanup(item.stop)

	def _flag(self, key: str) -> bool:
		return self.enabled and key == flow_pilot.ENABLED_KEY


class TestEnsureFlowDaemon(FrappeTestCase):
	def test_a_running_daemon_is_not_started(self) -> None:
		harness = _Harness(self, restarted=False)

		outcome = flow_watchdog.ensure_flow_daemon()

		self.assertEqual(outcome, "running")
		harness.lifecycle.ensure_running.assert_called_once_with()
		harness.lifecycle.start.assert_not_called()
		harness.log_action.assert_not_called()

	def test_a_stopped_daemon_is_restarted_once_and_logged_once(self) -> None:
		harness = _Harness(self, restarted=True)

		outcome = flow_watchdog.ensure_flow_daemon()

		self.assertEqual(outcome, "started")
		harness.lifecycle.ensure_running.assert_called_once_with()
		harness.lifecycle.start.assert_not_called()
		harness.log_action.assert_called_once_with(
			action=flow_watchdog.RESTART_ACTION, result_code="restarted", outcome="success"
		)
		harness.db.commit.assert_called()

	def test_flow_not_enabled_does_nothing(self) -> None:
		harness = _Harness(self, enabled=False)

		outcome = flow_watchdog.ensure_flow_daemon()

		self.assertEqual(outcome, "idle")
		harness.cache.set.assert_not_called()
		harness.lifecycle.ensure_running.assert_not_called()
		harness.lifecycle.start.assert_not_called()
		harness.log_action.assert_not_called()

	def test_the_lock_is_taken_with_set_nx_and_a_ttl(self) -> None:
		harness = _Harness(self, restarted=False)

		flow_watchdog.ensure_flow_daemon()

		harness.cache.set.assert_called_once_with(
			flow_watchdog.LOCK_KEY, ANY, nx=True, ex=flow_watchdog.LOCK_TTL_SECONDS
		)
		self.assertEqual(flow_watchdog.LOCK_TTL_SECONDS, 120)

	def test_a_call_that_finds_the_lock_held_does_nothing(self) -> None:
		harness = _Harness(self, restarted=True)
		harness.cache.set.return_value = None  # another worker holds the lock

		outcome = flow_watchdog.ensure_flow_daemon()

		self.assertEqual(outcome, "locked")
		harness.lifecycle.ensure_running.assert_not_called()
		harness.lifecycle.start.assert_not_called()
		harness.cache.eval.assert_not_called()  # a lock this call did not take is not released here

	def test_the_lock_is_released_only_with_the_owner_value_it_stored(self) -> None:
		harness = _Harness(self, restarted=False)

		flow_watchdog.ensure_flow_daemon()

		owner = harness.cache.set.call_args.args[1]
		self.assertIsInstance(owner, str)
		self.assertTrue(owner)
		harness.cache.eval.assert_called_once_with(
			flow_watchdog._RELEASE_SCRIPT, 1, flow_watchdog.LOCK_KEY, owner
		)
		self.assertIn("redis.call('get', KEYS[1]) == ARGV[1]", flow_watchdog._RELEASE_SCRIPT)
		harness.cache.delete.assert_not_called()

	def test_each_call_takes_the_lock_with_a_new_owner_value(self) -> None:
		harness = _Harness(self, restarted=False)

		flow_watchdog.ensure_flow_daemon()
		flow_watchdog.ensure_flow_daemon()

		first, second = (call.args[1] for call in harness.cache.set.call_args_list)
		self.assertNotEqual(first, second)

	def test_two_calls_in_a_row_start_the_daemon_once(self) -> None:
		harness = _Harness(self, restarted=True)
		# The first call restarts the daemon; the second, after the lock is released, finds it answering.
		harness.lifecycle.ensure_running.side_effect = [True, False]

		first = flow_watchdog.ensure_flow_daemon()
		second = flow_watchdog.ensure_flow_daemon()

		self.assertEqual((first, second), ("started", "running"))
		self.assertEqual(harness.lifecycle.ensure_running.call_count, 2)
		self.assertEqual(harness.log_action.call_count, 1)

	def test_a_supervised_daemon_is_left_to_its_manager(self) -> None:
		harness = _Harness(self, restarted=True)
		harness.lifecycle.supervised.return_value = True

		outcome = flow_watchdog.ensure_flow_daemon()

		self.assertEqual(outcome, "supervised")
		harness.lifecycle.ensure_running.assert_not_called()
		harness.lifecycle.start.assert_not_called()
		harness.log_action.assert_not_called()

	def test_a_daemon_that_already_answers_at_start_is_not_a_failure(self) -> None:
		harness = _Harness(self, restarted=True)
		harness.lifecycle.ensure_running.side_effect = RuntimeError(ANSWERING_RACE)

		outcome = flow_watchdog.ensure_flow_daemon()

		self.assertEqual(outcome, "running")
		harness.log_error.assert_not_called()
		harness.log_action.assert_not_called()
		harness.cache.eval.assert_called_once()

	def test_an_exception_is_logged_and_not_raised(self) -> None:
		harness = _Harness(self, restarted=True)
		harness.lifecycle.ensure_running.side_effect = RuntimeError("socket refused")

		outcome = flow_watchdog.ensure_flow_daemon()

		self.assertEqual(outcome, "failed")
		harness.log_error.assert_called_once()
		self.assertEqual(
			harness.log_error.call_args.kwargs["title"], "ai_call_center: flow daemon watchdog failed"
		)
		self.assertNotIn("socket refused", harness.log_error.call_args.kwargs["message"])
		harness.cache.eval.assert_called_once()
