"""Insights security settings (deploy/README.md 5.1; Council D3; owner decisions 3 and 4).

* ``insights_security.violations``: each of settings 1 to 7 is refused on a snapshot that breaks it,
  and a compliant snapshot passes. These tests need no Insights content and no Frappe data.
* ``assert_compliant`` (the after_migrate entry point) is run over a fake site state: it does nothing without
  Insights, writes ``allow_download`` = 0 first and commits it, deletes the unstored AI Action Log table rows that
  Insights lists on its own (final OMEN rehearsal F-1: Insights installed after this app, as on the Hub), and fails
  the migrate on content that is still non-compliant. The two doc events (``purge_action_log_tables`` on an Insights
  Data Source save, ``refuse_action_log_table`` on an Insights Table write) are run over the same kind of fake.
  The CI site does not install Insights and the CI gate refuses skipped tests, so there is no live-site test here;
  the live checks are OMEN rehearsal probes R-1 and R-11 (deploy/README.md 5.1).
* ``refuse_protected_import_job`` (``before_job`` hook, setting 1 at run time): Insights' Data Store import job is
  refused for a protected table and passes for any other table or job; a test pins that Frappe runs the hook before
  the job method, so the import never starts.

Synthetic names only.
"""

from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import background_jobs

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
	``Insights Settings.allow_download`` and the ``Insights Table v3`` rows are mutable, as in the real code
	(``set_single_value``, ``db.delete``). ``events`` records the order of writes and commits; ``committed_download`` is
	``allow_download`` as of the last commit, which is what survives a throw (Frappe rolls the open transaction back).
	``delete_works`` False models a remediation that cannot remove the row."""

	def __init__(
		self, *, installed: bool, allow_download: bool, delete_works: bool = True, **content
	) -> None:
		self.installed = installed
		self.allow_download = allow_download
		self.committed_download = allow_download
		self.delete_works = delete_works
		self.tables: list[sec.TableRow] = list(content.pop("tables", ()))
		self.content = content
		self.writes: list[tuple[str, str, int]] = []
		self.events: list[tuple] = []

	def set_single_value(self, doctype, field, value, *args, **kwargs):
		self.writes.append((doctype, field, value))
		self.events.append(("set", doctype, field, value))
		if (doctype, field) == ("Insights Settings", "allow_download"):
			self.allow_download = bool(value)

	def commit(self):
		self.events.append(("commit",))
		self.committed_download = self.allow_download

	def delete(self, doctype, filters):
		self.events.append(("delete", doctype, tuple(filters["name"][1])))
		if self.delete_works:
			gone = set(filters["name"][1])
			self.tables = [row for row in self.tables if row.name not in gone]

	def snapshot(self) -> sec.Snapshot:
		return snap(allow_download=self.allow_download, tables=tuple(self.tables), **self.content)

	def patched(self):
		stack = ExitStack()
		stack.enter_context(patch.object(sec, "insights_installed", lambda: self.installed))
		stack.enter_context(patch.object(sec, "read_snapshot", self.snapshot))
		stack.enter_context(
			patch.object(
				frappe,
				"db",
				SimpleNamespace(
					set_single_value=self.set_single_value, commit=self.commit, delete=self.delete
				),
			)
		)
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
		self.assertEqual(
			site.writes,
			[("Insights Settings", "allow_download", 0), ("Insights Settings", "enable_data_store", 0)],
		)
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
		self.assertFalse(
			site.allow_download
		)  # setting 6 is written first, so it is never one of the reported problems
		message = str(caught.exception)
		self.assertIn("Setting 3", message)
		self.assertIn("Setting 7", message)
		self.assertNotIn("Setting 6", message)

	def test_hub_order_the_action_log_listing_is_removed_and_the_migrate_passes(self):
		"""Final OMEN rehearsal F-1: ai_call_center first, ``install-app insights`` second. Insights lists every site
		table, ``tabAI Action Log`` included, and ships ``allow_download`` on. The migrate after the install must pass."""
		site = FakeInsightsSite(
			installed=True,
			allow_download=True,
			tables=(
				sec.TableRow("caf7403814", "tabAI Action Log", False),
				sec.TableRow(
					"s2", "tabAI Session", False
				),  # other AI tables are listed, not removed (no setting forbids it)
				sec.TableRow("s3", "tabItem", False),
			),
		)
		with site.patched():
			sec.assert_compliant()  # does not raise
		self.assertEqual([row.name for row in site.tables], ["s2", "s3"])
		self.assertFalse(site.allow_download)
		self.assertFalse(site.committed_download)
		self.assertEqual(
			site.writes,
			[("Insights Settings", "allow_download", 0), ("Insights Settings", "enable_data_store", 0)],
		)
		self.assertEqual(
			site.events,
			[
				("set", "Insights Settings", "allow_download", 0),
				("set", "Insights Settings", "enable_data_store", 0),
				("commit",),  # setting 6 is durable before anything can throw
				("delete", "Insights Table v3", ("caf7403814",)),
				("commit",),
			],
		)
		self.assertEqual(sec.violations(site.snapshot()), [])

	def test_both_spellings_of_the_action_log_listing_are_removed(self):
		site = FakeInsightsSite(
			installed=True,
			allow_download=False,
			tables=(sec.TableRow("a", "tabAI Action Log", False), sec.TableRow("b", "AI Action Log", False)),
		)
		with site.patched():
			sec.assert_compliant()
		self.assertEqual(site.tables, [])

	def test_a_compliant_site_with_no_action_log_listing_deletes_nothing(self):
		site = FakeInsightsSite(
			installed=True, allow_download=False, tables=(sec.TableRow("s3", "tabItem", False),)
		)
		with site.patched():
			sec.assert_compliant()
		self.assertEqual([event[0] for event in site.events], ["set", "set", "commit"])

	def test_a_stored_action_log_copy_is_never_deleted_and_fails_the_migrate(self):
		"""Fails closed: a Data Store copy of the log is data, not a listing. Download is still off and committed."""
		site = FakeInsightsSite(
			installed=True,
			allow_download=True,
			tables=(sec.TableRow("caf7403814", "tabAI Action Log", True),),
		)
		with site.patched(), self.assertRaises(frappe.ValidationError) as caught:
			sec.assert_compliant()
		message = str(caught.exception)
		self.assertIn("Setting 1", message)
		self.assertIn("Setting 2", message)
		self.assertEqual([row.name for row in site.tables], ["caf7403814"])
		self.assertFalse(site.committed_download)
		self.assertNotIn("delete", [event[0] for event in site.events])

	def test_a_remediation_that_cannot_remove_the_listing_fails_the_migrate(self):
		"""Fails closed: the rows are re-read after the delete, so a delete that did nothing is still reported."""
		site = FakeInsightsSite(
			installed=True,
			allow_download=True,
			delete_works=False,
			tables=(sec.TableRow("caf7403814", "tabAI Action Log", False),),
		)
		with site.patched(), self.assertRaises(frappe.ValidationError) as caught:
			sec.assert_compliant()
		self.assertIn("Setting 2: Insights table caf7403814 reads AI Action Log", str(caught.exception))
		self.assertIn(("delete", "Insights Table v3", ("caf7403814",)), site.events)
		self.assertFalse(site.committed_download)  # still off and durable although the migrate failed

	def test_the_listing_is_removed_even_when_another_setting_still_fails_the_migrate(self):
		site = FakeInsightsSite(
			installed=True,
			allow_download=True,
			tables=(sec.TableRow("caf7403814", "tabAI Action Log", False),),
			dashboards=(sec.DashboardRow("D", "Public", "[]"),),
		)
		with site.patched(), self.assertRaises(frappe.ValidationError) as caught:
			sec.assert_compliant()
		message = str(caught.exception)
		self.assertIn("Setting 3", message)
		self.assertNotIn("Setting 2", message)
		self.assertEqual(site.tables, [])
		self.assertFalse(site.committed_download)

	def test_a_query_that_names_the_action_log_is_not_remediated(self):
		site = FakeInsightsSite(
			installed=True,
			allow_download=False,
			queries=(sec.QueryRow("Q", "Administrator", False, False, '{"table": "AI Action Log"}'),),
		)
		with site.patched(), self.assertRaises(frappe.ValidationError) as caught:
			sec.assert_compliant()
		self.assertIn("Setting 2: Insights query Q", str(caught.exception))
		self.assertNotIn("delete", [event[0] for event in site.events])

	def test_removable_action_log_tables_lists_only_unstored_action_log_rows(self):
		snapshot = snap(
			tables=(
				sec.TableRow("a", "tabAI Action Log", False),
				sec.TableRow("b", "AI Action Log", False),
				sec.TableRow("c", "tabAI Action Log", True),
				sec.TableRow("d", "tabAI Session", False),
				sec.TableRow("e", "tabItem", False),
			)
		)
		self.assertEqual(sec.removable_action_log_tables(snapshot), ("a", "b"))


class InsightsDocEventTests(FrappeTestCase):
	"""The two doc events that keep the AI Action Log listing from coming back at run time (hooks.py ``doc_events``)."""

	def test_a_data_source_save_deletes_the_unstored_action_log_listing(self):
		site = FakeInsightsSite(
			installed=True,
			allow_download=False,
			tables=(sec.TableRow("a", "tabAI Action Log", False), sec.TableRow("e", "tabItem", False)),
		)

		def get_all(doctype, filters=None, pluck=None, **kwargs):
			self.assertEqual(doctype, "Insights Table v3")
			self.assertEqual(pluck, "name")
			self.assertEqual(filters["stored"], 0)
			spellings = set(filters["table"][1])
			self.assertEqual(spellings, {"AI Action Log", "tabAI Action Log"})
			return [row.name for row in site.tables if row.table in spellings and not row.stored]

		with site.patched(), patch.object(frappe, "get_all", get_all):
			sec.purge_action_log_tables(SimpleNamespace(), "on_update")
		self.assertEqual([row.name for row in site.tables], ["e"])
		self.assertEqual(site.events, [("delete", "Insights Table v3", ("a",))])

	def test_a_data_source_save_with_nothing_to_remove_deletes_nothing(self):
		site = FakeInsightsSite(
			installed=True, allow_download=False, tables=(sec.TableRow("e", "tabItem", False),)
		)
		with site.patched(), patch.object(frappe, "get_all", lambda *args, **kwargs: []):
			sec.purge_action_log_tables()
		self.assertEqual(site.events, [])

	def test_a_new_action_log_table_row_is_refused(self):
		for table in ("tabAI Action Log", "AI Action Log"):
			with self.subTest(table=table), self.assertRaises(frappe.PermissionError):
				sec.refuse_action_log_table(SimpleNamespace(table=table, is_new=lambda: True), "validate")

	def test_a_save_of_an_existing_action_log_row_is_never_refused(self):
		"""PR #71 review B-1: Insights' own import ends with a save of the existing row (``stored = 1``). Refusing it
		would orphan a Data Store copy with no ``stored`` flag; the migrate must see the row and fail on settings 1 and 2."""
		for table in ("tabAI Action Log", "AI Action Log"):
			for stored in (0, 1):
				with self.subTest(table=table, stored=stored):
					doc = SimpleNamespace(table=table, stored=stored, is_new=lambda: False)
					sec.refuse_action_log_table(doc, "validate")  # does not raise
		problems = sec.violations(snap(tables=(sec.TableRow("caf7403814", "tabAI Action Log", True),)))
		self.assertTrue(any(p.startswith("Setting 1:") for p in problems), problems)
		self.assertTrue(any(p.startswith("Setting 2:") for p in problems), problems)

	def test_a_new_row_for_any_other_table_is_allowed(self):
		for table in ("tabItem", "tabAI Session", "tabHD Ticket", "", None):
			with self.subTest(table=table):
				doc = SimpleNamespace(table=table, is_new=lambda: True)
				sec.refuse_action_log_table(doc, "validate")  # does not raise


class InsightsImportLogTests(FrappeTestCase):
	"""PR #71 review B-1 (c): an ``Insights Table Import Log`` entry for AI Action Log, of any status, is a breach of
	settings 1 and 2, so an orphaned Data Store copy is caught whatever left it behind."""

	def test_an_import_log_for_the_action_log_is_a_violation_of_any_status(self):
		for table in ("tabAI Action Log", "AI Action Log"):
			for status in ("Failed", "Completed", "In Progress", ""):
				with self.subTest(table=table, status=status):
					problems = sec.violations(snap(import_logs=(sec.ImportLogRow("log1", table, status),)))
					self.assertEqual(len(problems), 1, problems)
					self.assertTrue(problems[0].startswith("Setting 1 and 2:"), problems)
					self.assertIn("log1", problems[0])

	def test_an_import_log_for_another_table_is_not_a_violation(self):
		logs = (sec.ImportLogRow("a", "tabItem", "Completed"), sec.ImportLogRow("b", "tabAI Session", ""))
		self.assertEqual(sec.violations(snap(import_logs=logs)), [])

	def test_an_import_log_for_the_action_log_fails_the_migrate_even_with_no_table_row(self):
		site = FakeInsightsSite(
			installed=True,
			allow_download=True,
			tables=(sec.TableRow("s3", "tabItem", False),),
			import_logs=(sec.ImportLogRow("log1", "tabAI Action Log", "Failed"),),
		)
		with site.patched(), self.assertRaises(frappe.ValidationError) as caught:
			sec.assert_compliant()
		self.assertIn("Setting 1 and 2: Insights Table Import Log log1", str(caught.exception))
		self.assertFalse(site.committed_download)


class InsightsDataStoreImportGuardTests(FrappeTestCase):
	"""Setting 1 at run time: the ``before_job`` hook refuses Insights' Data Store import job for a protected table."""

	HOOK = "ai_call_center.insights_security.refuse_protected_import_job"
	OTHER_AI_TABLES = (
		"tabAI Confirmation",
		"tabAI Event Delivery",
		"tabAI Handoff Grant",
		"tabAI Management Proposal",
		"tabAI Operation",
		"tabAI Operation Event",
		"tabAI Session",
		"tabAI Verification Challenge",
	)

	def run_hook(self, method, kwargs):
		return frappe.call(self.HOOK, method=method, kwargs=kwargs, transaction_type="job")

	def test_the_guard_is_a_before_job_hook(self):
		self.assertIn(self.HOOK, frappe.get_hooks("before_job"))
		self.assertEqual(sec.acc_protected_tables(), frozenset(AUDITED_DOCTYPES))

	def test_a_data_store_import_of_a_protected_table_is_refused(self):
		tables = (
			"tabHD Ticket",
			"HD Ticket",
			"tabAppointment",
			"tabContact",
			"tabTP Call Log",
			"tabHD Article",
			"tabAI Action Log",
			*self.OTHER_AI_TABLES,
			"public.tabHD Ticket",
			"",
			None,
		)
		for table in tables:
			with self.subTest(table=table):
				with self.assertRaises(frappe.PermissionError) as caught:
					self.run_hook(
						sec.DATA_STORE_IMPORT_JOB, {"data_source": "Site DB", "table_name": table}
					)
				self.assertIn("setting 1", str(caught.exception))
		for kwargs in ({}, {"data_source": "Site DB"}, None):
			with self.subTest(kwargs=kwargs):
				with self.assertRaises(frappe.PermissionError):
					self.run_hook(sec.DATA_STORE_IMPORT_JOB, kwargs)

	def test_other_tables_and_other_jobs_are_not_refused(self):
		for table in ("tabItem", "Item", "tabSales Invoice", "tabInsights Query v3"):
			with self.subTest(table=table):
				self.run_hook(sec.DATA_STORE_IMPORT_JOB, {"data_source": "Site DB", "table_name": table})
		protected = {"data_source": "Site DB", "table_name": "tabHD Ticket"}
		for method in (
			"frappe.sessions.clear_expired_sessions",
			"insights.api.data_store.sync_tables",
			"insights.insights.doctype.insights_table_import_job.insights_table_import_job.execute_table_import_job",
			"",
			None,
		):
			with self.subTest(method=method):
				self.run_hook(method, protected)

	def test_frappe_runs_the_guard_before_the_import_job_and_the_import_never_starts(self):
		"""Pins the Frappe 16.65 ordering the guard depends on: ``before_job`` hooks run before the job method."""
		ran: list[dict] = []

		def execute_warehouse_table_import(data_source, table_name):
			ran.append({"data_source": data_source, "table_name": table_name})

		module, _dot, name = sec.DATA_STORE_IMPORT_JOB.rpartition(".")
		execute_warehouse_table_import.__module__ = module
		execute_warehouse_table_import.__qualname__ = name
		with self.assertRaises(frappe.PermissionError):
			background_jobs.execute_job(
				frappe.local.site,
				execute_warehouse_table_import,
				None,
				None,
				{"data_source": "Site DB", "table_name": "tabHD Ticket"},
				user=frappe.session.user,
				is_async=False,
			)
		self.assertEqual(ran, [])
