"""Flow daemon health alarm (S1-14, flow_watchdog.py): it reads the daemon's health and never starts anything.

Every call to ``frappe.flow.daemon.lifecycle`` is a mock, and so are the Redis marker, the database commit and the
error log, so no daemon is started, no row is written and no process is spawned. ``subprocess.Popen`` is patched
as well, and a source check fails the build if the module ever calls a start or restart function.
"""

from __future__ import annotations

import ast
import inspect
from typing import Any
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import flow_pilot, flow_watchdog, nod_mcp

# The only lifecycle attributes the health alarm may touch. Anything else (start, restart, ensure_running, _start,
# Popen-based helpers) would spawn or restart a daemon and is refused by the tests below.
ALLOWED_LIFECYCLE_CALLS = {"healthy", "socket_path"}


class _Harness:
	"""Patches the daemon, the Redis marker, the database and the error log for one test."""

	def __init__(self, testcase: FrappeTestCase, *, enabled: bool = True, answering: bool = True) -> None:
		self.lifecycle = MagicMock(name="lifecycle")
		self.lifecycle.healthy.return_value = answering
		self.lifecycle.socket_path.return_value.exists.return_value = answering
		self.cache = MagicMock(name="cache")
		self.cache.set.return_value = True
		self.db = MagicMock(name="db")
		self.log_error = MagicMock(name="log_error")
		self.popen = MagicMock(name="Popen")
		self.enabled = enabled
		self._patches: list[Any] = [
			patch.object(flow_watchdog, "lifecycle", self.lifecycle),
			patch.object(frappe, "cache", self.cache),
			patch.object(frappe, "db", self.db),
			patch.object(frappe, "log_error", self.log_error),
			patch("subprocess.Popen", self.popen),
			patch.object(nod_mcp, "flag_enabled", side_effect=self._flag),
		]
		for item in self._patches:
			item.start()
			testcase.addCleanup(item.stop)

	def _flag(self, key: str) -> bool:
		return self.enabled and key == flow_pilot.ENABLED_KEY

	def lifecycle_calls(self) -> set[str]:
		# mock_calls names look like "socket_path().exists"; keep the lifecycle attribute only.
		return {str(call[0]).split("(")[0] for call in self.lifecycle.mock_calls if call[0]}


class TestCheckFlowDaemon(FrappeTestCase):
	def test_flow_not_enabled_does_nothing(self) -> None:
		harness = _Harness(self, enabled=False, answering=False)

		outcome = flow_watchdog.check_flow_daemon()

		self.assertEqual(outcome, "idle")
		self.assertEqual(harness.lifecycle_calls(), set())
		harness.cache.set.assert_not_called()
		harness.log_error.assert_not_called()

	def test_an_answering_daemon_is_reported_running_and_no_row_is_written(self) -> None:
		harness = _Harness(self, answering=True)

		outcome = flow_watchdog.check_flow_daemon()

		self.assertEqual(outcome, "running")
		harness.log_error.assert_not_called()
		harness.cache.set.assert_not_called()
		harness.cache.delete.assert_called_once_with(flow_watchdog.ALARM_KEY)

	def test_a_missing_socket_is_reported_down_with_one_error_log_row(self) -> None:
		harness = _Harness(self, answering=False)

		outcome = flow_watchdog.check_flow_daemon()

		self.assertEqual(outcome, "down")
		harness.log_error.assert_called_once_with(
			title=flow_watchdog.ALARM_TITLE, message=flow_watchdog.ALARM_MESSAGE
		)
		harness.db.commit.assert_called_once_with()

	def test_repeated_down_checks_in_the_window_write_one_row(self) -> None:
		harness = _Harness(self, answering=False)
		# The first check takes the marker; the next checks find it held and write nothing.
		harness.cache.set.side_effect = [True, None, None]

		outcomes = [flow_watchdog.check_flow_daemon() for _ in range(3)]

		self.assertEqual(outcomes, ["down", "down", "down"])
		self.assertEqual(harness.log_error.call_count, 1)
		harness.cache.set.assert_called_with(
			flow_watchdog.ALARM_KEY, "1", nx=True, ex=flow_watchdog.ALARM_WINDOW_SECONDS
		)

	def test_a_probe_that_raises_counts_as_down_and_is_not_raised(self) -> None:
		harness = _Harness(self, answering=True)
		harness.lifecycle.healthy.side_effect = RuntimeError("socket refused")

		outcome = flow_watchdog.check_flow_daemon()

		self.assertEqual(outcome, "down")
		harness.log_error.assert_called_once()
		self.assertNotIn("socket refused", harness.log_error.call_args.kwargs["message"])

	def test_an_unexpected_failure_is_not_raised(self) -> None:
		harness = _Harness(self, answering=False)
		harness.log_error.side_effect = RuntimeError("error log unavailable")

		outcome = flow_watchdog.check_flow_daemon()

		self.assertEqual(outcome, "failed")


class TestAlarmRelease(FrappeTestCase):
	"""A failed alarm write releases the window marker, so the next run tries again instead of staying silent."""

	def test_a_failed_log_error_releases_the_marker_and_the_next_run_writes_the_row(self) -> None:
		harness = _Harness(self, answering=False)
		harness.log_error.side_effect = [RuntimeError("error log unavailable"), None]
		harness.cache.set.side_effect = [True, True]

		first = flow_watchdog.check_flow_daemon()
		second = flow_watchdog.check_flow_daemon()

		self.assertEqual(first, "failed")
		harness.cache.delete.assert_called_once_with(flow_watchdog.ALARM_KEY)
		harness.db.rollback.assert_called_once_with()
		self.assertEqual(second, "down")
		self.assertEqual(harness.log_error.call_count, 2)
		harness.db.commit.assert_called_once_with()

	def test_a_failed_commit_releases_the_marker_and_the_next_run_writes_the_row(self) -> None:
		harness = _Harness(self, answering=False)
		harness.db.commit.side_effect = [RuntimeError("commit refused"), None]
		harness.cache.set.side_effect = [True, True]

		first = flow_watchdog.check_flow_daemon()
		second = flow_watchdog.check_flow_daemon()

		self.assertEqual(first, "failed")
		harness.db.rollback.assert_called_once_with()
		harness.cache.delete.assert_called_once_with(flow_watchdog.ALARM_KEY)
		self.assertEqual(second, "down")
		self.assertEqual(harness.log_error.call_count, 2)
		self.assertEqual(harness.db.commit.call_count, 2)


class TestNothingIsSpawned(FrappeTestCase):
	def test_a_down_daemon_is_not_started(self) -> None:
		harness = _Harness(self, answering=False)

		flow_watchdog.check_flow_daemon()

		harness.popen.assert_not_called()
		self.assertTrue(harness.lifecycle_calls() <= ALLOWED_LIFECYCLE_CALLS, harness.lifecycle_calls())
		for name in ("start", "restart", "ensure_running", "stop", "serve", "_start", "_restart"):
			self.assertNotIn(name, harness.lifecycle_calls())

	def test_a_failed_check_does_not_start_anything_either(self) -> None:
		harness = _Harness(self, answering=True)
		harness.lifecycle.healthy.side_effect = RuntimeError("probe broke")

		flow_watchdog.check_flow_daemon()

		harness.popen.assert_not_called()
		self.assertTrue(harness.lifecycle_calls() <= ALLOWED_LIFECYCLE_CALLS, harness.lifecycle_calls())

	def test_the_module_only_reads_lifecycle_health_and_path(self) -> None:
		tree = ast.parse(inspect.getsource(flow_watchdog))
		used = {
			node.attr
			for node in ast.walk(tree)
			if isinstance(node, ast.Attribute)
			and isinstance(node.value, ast.Name)
			and node.value.id == "lifecycle"
		}

		self.assertTrue(used <= ALLOWED_LIFECYCLE_CALLS, used)
		self.assertEqual(used, ALLOWED_LIFECYCLE_CALLS)

	def test_the_module_never_spawns_a_process(self) -> None:
		source = inspect.getsource(flow_watchdog)
		for token in ("Popen", "subprocess", "os.exec", "os.spawn", "ensure_running", "start_new_session"):
			self.assertNotIn(token, source)
