"""Insights security settings (deploy/README.md 5.1; Council D3; owner decisions 3 and 4).

* ``insights_security.violations``: each of settings 1 to 7 is refused on a snapshot that breaks it,
  and a compliant snapshot passes. These tests need no Insights content and no Frappe data.
* ``assert_compliant`` (the after_migrate entry point) is run over a fake site state: it does nothing without
  Insights, writes ``allow_download`` = 0 first, and fails the migrate on content that breaks another setting.
  The CI site does not install Insights and the CI gate refuses skipped tests, so there is no live-site test here;
  the live checks are OMEN rehearsal probes R-1 and R-11 (deploy/README.md 5.1).

Synthetic names only.
"""

from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import insights_security as sec
from ai_call_center.boundary import AUDITED_DOCTYPES

PROTECTED = frozenset(AUDITED_DOCTYPES)


def snap(**kwargs) -> sec.Snapshot:
	return sec.Snapshot(protected_tables=PROTECTED, **kwargs)


def messages(snapshot: sec.Snapshot) -> list[str]:
	return sec.violations(snapshot)


class InsightsSecurityRulesTests(FrappeTestCase):
	def test_compliant_snapshot_has_no_violations(self):
		clean = snap(
			tables=(sec.TableRow("T1", "Item", False), sec.TableRow("T2", "tabAI Session", False)),
			charts=(sec.ChartRow("C1", "Roles", False, "{}"),),
			dashboards=(sec.DashboardRow("D1", "Private", "[]"),),
			queries=(sec.QueryRow("Q1", "admin@example.test", False, False, "{}"),),
			admins=("admin@example.test",),
		)
		self.assertEqual(messages(clean), [])

	def test_setting_1_refuses_a_stored_protected_table(self):
		for table in ("tabAI Session", "Appointment", "HD Ticket", "TP Call Log", "AI Operation"):
			with self.subTest(table=table):
				found = messages(snap(tables=(sec.TableRow("T", table, True),)))
				self.assertEqual(len(found), 1)
				self.assertIn("Setting 1", found[0])

	def test_setting_1_allows_a_stored_table_outside_acc(self):
		self.assertEqual(messages(snap(tables=(sec.TableRow("T", "Item", True),))), [])

	def test_setting_2_refuses_ai_action_log_as_a_table_stored_or_not(self):
		for stored in (False, True):
			with self.subTest(stored=stored):
				found = messages(snap(tables=(sec.TableRow("T", "tabAI Action Log", stored),)))
				self.assertTrue(any("Setting 2" in m for m in found))

	def test_setting_2_refuses_ai_action_log_in_queries_charts_and_dashboards(self):
		for name, kwargs in (
			("query", {"queries": (sec.QueryRow("Q", "x", False, False, '{"table": "AI Action Log"}'),)}),
			("chart", {"charts": (sec.ChartRow("C", "Roles", False, "ai_action_log"),)}),
			("dashboard", {"dashboards": (sec.DashboardRow("D", "Roles", "AI Action Log"),)}),
		):
			with self.subTest(surface=name):
				found = messages(snap(**kwargs))
				self.assertEqual(len(found), 1)
				self.assertIn("Setting 2", found[0])

	def test_setting_3_refuses_public_and_everyone_visibility(self):
		for level in ("Public", "Everyone"):
			with self.subTest(level=level):
				self.assertTrue(
					messages(snap(charts=(sec.ChartRow("C", level, False),)))[0].startswith("Setting 3")
				)
				self.assertTrue(
					messages(snap(dashboards=(sec.DashboardRow("D", level),)))[0].startswith("Setting 3")
				)

	def test_setting_4_refuses_run_as_owner_on_a_chart(self):
		found = messages(snap(charts=(sec.ChartRow("C", "Roles", True),)))
		self.assertEqual(len(found), 1)
		self.assertIn("Setting 4", found[0])

	def test_setting_5_refuses_native_or_script_query_by_a_non_admin(self):
		native = snap(queries=(sec.QueryRow("Q", "reader@example.test", True, False),), admins=())
		script = snap(queries=(sec.QueryRow("Q", "reader@example.test", False, True),), admins=())
		for case in (native, script):
			found = messages(case)
			self.assertEqual(len(found), 1)
			self.assertIn("Setting 5", found[0])

	def test_setting_5_allows_native_query_owned_by_an_admin_or_administrator(self):
		admin_owned = snap(
			queries=(sec.QueryRow("Q", "ops@example.test", True, False),), admins=("ops@example.test",)
		)
		administrator = snap(queries=(sec.QueryRow("Q", "Administrator", True, False),))
		self.assertEqual(messages(admin_owned), [])
		self.assertEqual(messages(administrator), [])

	def test_setting_6_refuses_download_left_on(self):
		found = messages(snap(allow_download=True))
		self.assertEqual(len(found), 1)
		self.assertIn("Setting 6", found[0])

	def test_setting_7_refuses_an_insights_grant_on_an_ai_or_protected_doctype(self):
		found = messages(snap(insights_grants=("Insights Query v3", "AI Session", "HD Ticket")))
		self.assertEqual(len(found), 2)
		self.assertTrue(all("Setting 7" in m for m in found))
		self.assertEqual(messages(snap(insights_grants=("Insights Query v3", "Insights Chart v3"))), [])

	def test_setting_5_refuses_stored_procedure_execution_and_too_many_admins(self):
		found = messages(
			snap(
				stored_procedure_sources=("Site DB",),
				admins=("a@example.test", "b@example.test", "c@example.test", "Administrator"),
			)
		)
		self.assertEqual(len(found), 2)
		self.assertTrue(any("stored-procedure" in m for m in found))
		self.assertTrue(any("3 named Insights Admins" in m for m in found))


class FakeInsightsSite:
	"""Stands in for a site where Insights is installed. The CI site does not install Insights (ci.yml), and the CI gate
	refuses any skipped test, so ``assert_compliant`` is driven over a fake site state instead of a live one.
	Only ``Insights Settings.allow_download`` is mutable, as in the real code (``set_single_value``)."""

	def __init__(self, *, installed: bool, allow_download: bool, **content) -> None:
		self.installed = installed
		self.allow_download = allow_download
		self.content = content
		self.writes: list[tuple[str, str, int]] = []

	def set_single_value(self, doctype, field, value, *args, **kwargs):
		self.writes.append((doctype, field, value))
		if (doctype, field) == ("Insights Settings", "allow_download"):
			self.allow_download = bool(value)

	def snapshot(self) -> sec.Snapshot:
		return snap(allow_download=self.allow_download, **self.content)

	def patched(self):
		stack = ExitStack()
		stack.enter_context(patch.object(sec, "insights_installed", lambda: self.installed))
		stack.enter_context(patch.object(sec, "read_snapshot", self.snapshot))
		stack.enter_context(patch.object(frappe, "db", SimpleNamespace(set_single_value=self.set_single_value)))
		return stack


class InsightsAssertCompliantTests(FrappeTestCase):
	"""``after_migrate`` entry point over a fake site state. The same checks on a real Insights install are OMEN
	rehearsal probes R-1 and R-11 (deploy/README.md 5.1), because the CI site has no Insights."""

	def test_does_nothing_when_insights_is_not_installed(self):
		site = FakeInsightsSite(installed=False, allow_download=True)
		with site.patched():
			sec.assert_compliant()
		self.assertEqual(site.writes, [])
		self.assertTrue(site.allow_download)  # untouched: there is no Insights Settings to write

	def test_enforce_turns_download_off_and_a_compliant_site_passes(self):
		site = FakeInsightsSite(installed=True, allow_download=True)  # Insights ships allow_download on
		with site.patched():
			sec.assert_compliant()
		self.assertEqual(site.writes, [("Insights Settings", "allow_download", 0)])
		self.assertFalse(site.allow_download)
		self.assertEqual(sec.violations(site.snapshot()), [])

	def test_a_site_that_breaks_a_setting_fails_the_migrate_after_download_is_turned_off(self):
		site = FakeInsightsSite(
			installed=True,
			allow_download=True,
			dashboards=(sec.DashboardRow("D", "Public", "[]"),),
			insights_grants=("HD Ticket",),
		)
		with site.patched(), self.assertRaises(frappe.ValidationError) as caught:
			sec.assert_compliant()
		self.assertFalse(site.allow_download)  # setting 6 is written first, so it is never one of the reported problems
		message = str(caught.exception)
		self.assertIn("Setting 3", message)
		self.assertIn("Setting 7", message)
		self.assertNotIn("Setting 6", message)
