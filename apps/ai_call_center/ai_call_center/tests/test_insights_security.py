"""Insights security settings (deploy/README.md 5.1; Council D3) and the shipped dashboard specification.

* ``insights_security.violations``: each of settings 1 to 7 is refused on a snapshot that breaks it,
  and a compliant snapshot passes. These tests need no Insights content and no Frappe data.
* The shipped specification (``insights_dashboards.json``) validates, and its sources match the
  protected DocType list (``boundary.AUDITED_DOCTYPES``): AI Action Log is never a source.
* On a site where Insights is installed, ``assert_compliant`` enforces setting 6 (download off) and
  passes against the live content. Only ``Insights Settings.allow_download`` is written, and the
  test database rolls it back.

Synthetic names only.
"""

from __future__ import annotations

from frappe.tests.utils import FrappeTestCase

from ai_call_center import insights_security as sec
from ai_call_center import insights_specs as specs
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


class InsightsSpecificationTests(FrappeTestCase):
	def test_shipped_specification_validates(self):
		self.assertEqual(specs.validate(specs.load()), [])

	def test_sources_are_protected_doctypes_or_known_native_doctypes_and_never_action_log(self):
		self.assertNotIn("AI Action Log", specs.SOURCE_FIELDS)
		for source in specs.SOURCE_FIELDS:
			with self.subTest(source=source):
				self.assertTrue(
					source in PROTECTED or source in ("HD Ticket", "Appointment"),
					f"{source} is neither a protected ACC DocType nor a reviewed native source",
				)

	def test_known_protected_doctypes_are_never_spec_sources(self):
		for name in ("AI Action Log", "AI Settings", "TP Call Log"):
			with self.subTest(name=name):
				self.assertNotIn(name, specs.SOURCE_FIELDS)


class InsightsLiveSiteTests(FrappeTestCase):
	def test_live_site_is_compliant_when_insights_is_installed(self):
		if not sec.insights_installed():
			self.skipTest("Insights is not installed on this site")
		sec.assert_compliant()
		self.assertEqual(sec.violations(sec.read_snapshot()), [])

	def test_enforce_turns_download_off_on_a_live_site(self):
		if not sec.insights_installed():
			self.skipTest("Insights is not installed on this site")
		sec.enforce_download_off()
		self.assertFalse(sec.read_snapshot().allow_download)
