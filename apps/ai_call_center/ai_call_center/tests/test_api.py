"""ai_call_center tests (run by WF-02 CI on a fresh pinned site, then a SECOND time on the same site).

Isolation contract (re-runnable on a persistent site, leaves nothing behind):

* ``TestAICallCenter`` (in-process): ``Database.commit`` is patched to a no-op for every test and
  each test is rolled back in ``tearDown`` (plus the cached Holiday List / booking settings are
  evicted), so nothing these tests write - including the AI Action Log rows that ``ping()`` and
  the append-only tests insert - is ever committed. Identity fields, user e-mails, role names and
  the appointment slot are unique per run (``frappe.generate_hash``) or searched free.
* ``TestPingOverHTTP`` and the FND-02 modules ``test_boundary`` / ``test_journal`` commit, because
  each HTTP request runs on its own DB connection (``tests/support.py``). They remove everything
  they committed: users (deleted permanently, plus Contact / Version / ``__Auth`` / Sessions rows),
  notes, operations and the AI Action Log rows they caused. Audit rows are undeletable through the
  ORM by design (``AIActionLog.on_trash`` throws), so test cleanup removes them with raw SQL
  (test-only; raw SQL by trusted server code is the accepted residual risk in docs/12 §1.3).
"""

import datetime
import os
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from ai_call_center import seeding
from ai_call_center.api import ping
from ai_call_center.boundary import actor_type_for, trusted_write
from ai_call_center.tests.support import Residue, http, reset_ai_request_state

ERPNEXT_ABS_GETDATE = "erpnext.crm.doctype.appointment_booking_settings.appointment_booking_settings.getdate"
ABS = "Appointment Booking Settings"


def _unique(prefix: str) -> str:
	return f"{prefix}-{frappe.generate_hash(length=10)}"


def _make_user(email: str, roles: list[str]) -> frappe.model.document.Document:
	user = frappe.get_doc(
		{
			"doctype": "User",
			"email": email,
			"first_name": "Test",
			"last_name": "User",
			"send_welcome_email": 0,
		}
	)
	for role in roles:
		user.append("roles", {"role": role})
	return user.insert(ignore_permissions=True)


def _clock(day: datetime.date):
	"""Patch both clocks the Holiday List policy depends on: ours and ERPNext's validation."""
	return (
		patch.object(seeding, "today", return_value=day),
		patch(ERPNEXT_ABS_GETDATE, return_value=day),
	)


class TestAICallCenter(FrappeTestCase):
	def setUp(self) -> None:
		frappe.set_user("Administrator")
		reset_ai_request_state()  # these tests call ping() in-process, which leaves its request behind
		self.addCleanup(reset_ai_request_state)
		commit_patch = patch.object(type(frappe.local.db), "commit", lambda *args, **kwargs: None)
		commit_patch.start()
		self.addCleanup(commit_patch.stop)
		# These tests exercise the controllers' own rules (append-only, immutability, renames) on
		# the app's trusted server-side write path; untrusted writes are refused before those rules
		# run and are proven over HTTP in test_boundary.TestProtectedRecords.
		trusted = trusted_write()
		trusted.__enter__()
		self.addCleanup(trusted.__exit__, None, None, None)

	def tearDown(self) -> None:
		frappe.db.rollback()
		frappe.clear_document_cache("Holiday List", seeding.HOLIDAY_LIST)
		frappe.clear_document_cache(ABS, ABS)
		frappe.set_user("Administrator")

	# --- ping / policy boundary -------------------------------------------------------------

	def test_ping_denies_guest(self) -> None:
		frappe.set_user("Guest")
		with self.assertRaises(frappe.AuthenticationError):
			ping()

	def test_ping_denies_user_without_role(self) -> None:
		user = _make_user(f"{_unique('no-role')}@example.test", roles=[])
		frappe.set_user(user.name)
		with self.assertRaises(frappe.PermissionError):
			ping()

	def test_ping_allows_ai_receptionist_and_logs_action(self) -> None:
		user = _make_user(f"{_unique('ai-receptionist')}@example.test", roles=["AI Receptionist"])
		frappe.set_user(user.name)

		before = frappe.db.count("AI Action Log", {"actor": user.name, "action": "ping"})
		result = ping()
		frappe.set_user("Administrator")
		rows = frappe.get_all(
			"AI Action Log", filters={"actor": user.name, "action": "ping"}, fields=["actor_type"]
		)

		self.assertEqual(result["status"], "ok")
		self.assertEqual(result["data"], {"service": "ai_call_center"})
		self.assertTrue(result["correlation_id"])
		self.assertEqual(len(rows), before + 1)
		self.assertEqual(rows[0].actor_type, actor_type_for(user.name))
		self.assertTrue(rows[0].actor_type)

	# --- seed ---------------------------------------------------------------------------------

	def test_seed_has_no_fixtures_export_path_and_numbered_files_only(self) -> None:
		self.assertEqual(frappe.get_hooks("fixtures", app_name="ai_call_center"), [])
		self.assertFalse(os.path.isdir(frappe.get_app_path("ai_call_center", "fixtures")))
		self.assertEqual(
			[p.name for p in seeding.seed_files()],
			[
				"01_role.json",
				"02_user.json",
				"03_appointment_booking_settings.json",
				"04_customer.json",
				"05_contact.json",
				"06_hd_article.json",
				"07_ai_automation.json",
				"07_ai_settings.json",
				"08_contact_protection.json",
			],
		)

	def test_seed_creates_contacts_with_customer_links(self) -> None:
		expected_links = {
			"Alex Rivera": "Demo Clinic - Patient A",
			"Jordan Lee": "Demo Clinic - Patient B",
			"Sam Patel": "Demo Clinic - Patient C",
			"Casey Kim": "Demo Clinic - Patient C",
		}
		for contact_name in expected_links:
			if frappe.db.exists("Contact", contact_name):
				frappe.delete_doc("Contact", contact_name, ignore_permissions=True, force=True)
		for customer_name in set(expected_links.values()):
			if frappe.db.exists("Customer", customer_name):
				frappe.delete_doc("Customer", customer_name, ignore_permissions=True, force=True)

		seeding.seed()

		for contact_name, customer_name in expected_links.items():
			self.assertTrue(frappe.db.exists("Customer", customer_name), f"Missing Customer {customer_name}")
			contact = frappe.get_doc("Contact", contact_name)
			customer_links = [link.link_name for link in contact.links if link.link_doctype == "Customer"]
			self.assertIn(customer_name, customer_links)

	def test_seed_users_remain_system_users(self) -> None:
		seeding.seed()
		for email in (
			"reception.staff@example.test",
			"clinic.manager@example.test",
			"agent.one@example.test",
			"mis.mgr@example.test",
		):
			self.assertEqual(frappe.db.get_value("User", email, "user_type"), "System User", email)

	def test_seed_split_clinic_manager_sales_only_and_mis_mgr_ai_only(self) -> None:
		# Owner decision 2026-12-08: clinic.manager keeps Sales User only; mis.mgr holds
		# AI Operations Manager only, so MIS/Nod read checks run on a principal with only the AI role.
		seeding.seed()
		roles = {
			email: sorted(
				frappe.get_all(
					"Has Role", filters={"parent": email, "parenttype": "User"}, pluck="role"
				)
			)
			for email in ("clinic.manager@example.test", "mis.mgr@example.test")
		}
		self.assertEqual(roles["clinic.manager@example.test"], ["Sales User"])
		self.assertNotIn("AI Operations Manager", roles["clinic.manager@example.test"])
		self.assertEqual(roles["mis.mgr@example.test"], ["AI Operations Manager"])

	def test_seed_never_modifies_or_recreates_existing_records(self) -> None:
		# What after_install / after_migrate run; existing seed records must survive untouched.
		seeding.seed()
		staff = "reception.staff@example.test"
		patient = "Demo Clinic - Patient A"
		user = frappe.get_doc("User", staff)
		user.enabled = 0
		user.append("roles", {"role": "AI Receptionist"})
		user.save(ignore_permissions=True)
		frappe.db.set_value("Customer", patient, "customer_type", "Company")
		frappe.db.set_single_value(ABS, "advance_booking_days", 7)
		frappe.delete_doc("Contact", "Casey Kim", ignore_permissions=True, force=True)
		before = {
			"User": frappe.db.get_value("User", staff, ["creation", "modified"]),
			"Customer": frappe.db.get_value("Customer", patient, ["creation", "modified"]),
		}

		seeding.seed()
		frappe.clear_document_cache("User", staff)
		frappe.clear_document_cache(ABS, ABS)

		user = frappe.get_doc("User", staff)
		self.assertEqual(user.enabled, 0)
		self.assertIn("AI Receptionist", [row.role for row in user.roles])
		self.assertEqual(frappe.db.get_value("Customer", patient, "customer_type"), "Company")
		self.assertEqual(frappe.db.get_value("User", staff, ["creation", "modified"]), before["User"])
		self.assertEqual(
			frappe.db.get_value("Customer", patient, ["creation", "modified"]), before["Customer"]
		)
		self.assertEqual(frappe.get_single(ABS).advance_booking_days, 7)
		contact = frappe.get_doc("Contact", "Casey Kim")  # deleted seed record is re-inserted
		self.assertIn("Demo Clinic - Patient C", [link.link_name for link in contact.links])

	def test_seed_populates_booking_settings_only_when_unconfigured(self) -> None:
		seeding.seed()
		agent_table = frappe.get_meta(ABS).get_field("agent_list").options
		frappe.db.delete(agent_table, {"parent": ABS, "parenttype": ABS})
		frappe.clear_document_cache(ABS, ABS)
		self.assertEqual(frappe.get_single(ABS).agent_list, [])

		seeding.seed()
		frappe.clear_document_cache(ABS, ABS)
		settings = frappe.get_single(ABS)
		self.assertEqual([row.user for row in settings.agent_list], ["agent.one@example.test"])
		self.assertEqual(settings.holiday_list, seeding.HOLIDAY_LIST)

	# --- Holiday List policy (no wall-clock expiry) ---------------------------------------------

	def test_holiday_window_policy_and_year_boundary(self) -> None:
		window = seeding.holiday_window
		self.assertEqual(
			window(datetime.date(2028, 12, 31)), (datetime.date(2028, 1, 1), datetime.date(2029, 12, 31))
		)
		self.assertEqual(
			window(datetime.date(2029, 1, 1)), (datetime.date(2029, 1, 1), datetime.date(2030, 12, 31))
		)

	def test_seed_beyond_old_fixed_end_date(self) -> None:
		# The removed static fixture ended 2028-12-31; seeding on a later date must still succeed.
		day = datetime.date(2029, 6, 15)
		ours, erpnext = _clock(day)
		with ours, erpnext:
			seeding.seed()
			frappe.clear_document_cache("Holiday List", seeding.HOLIDAY_LIST)
			holiday_list = frappe.get_doc("Holiday List", seeding.HOLIDAY_LIST)
			self.assertLessEqual(holiday_list.from_date, day)
			self.assertEqual(str(holiday_list.to_date), "2030-12-31")
			settings = frappe.get_single(ABS)
			self.assertEqual(settings.holiday_list, seeding.HOLIDAY_LIST)
			settings.save(ignore_permissions=True)

	def test_holiday_list_refresh_at_year_boundary(self) -> None:
		seeding.seed()
		frappe.db.set_value(
			"Holiday List",
			seeding.HOLIDAY_LIST,
			{"from_date": "2028-01-01", "to_date": "2028-12-31"},
		)
		frappe.clear_document_cache("Holiday List", seeding.HOLIDAY_LIST)

		ours, erpnext = _clock(datetime.date(2028, 12, 31))
		with ours, erpnext:
			frappe.get_single(ABS).save(ignore_permissions=True)  # last covered day: valid

		ours, erpnext = _clock(datetime.date(2029, 1, 1))
		with ours, erpnext:
			with self.assertRaisesRegex(frappe.ValidationError, "not valid for current date"):
				frappe.get_single(ABS).save(ignore_permissions=True)
			seeding.ensure_holiday_list()  # what after_migrate and the daily scheduler run
			frappe.clear_document_cache("Holiday List", seeding.HOLIDAY_LIST)
			self.assertEqual(
				str(frappe.db.get_value("Holiday List", seeding.HOLIDAY_LIST, "to_date")), "2030-12-31"
			)
			frappe.get_single(ABS).save(ignore_permissions=True)

	# --- booking capacity ------------------------------------------------------------------------

	def test_appointment_booking_capacity_one_rejects_overlap(self) -> None:
		seeding.seed()
		settings = frappe.get_single(ABS)
		self.assertEqual(settings.number_of_agents, 1)
		self.assertEqual([row.user for row in settings.agent_list], ["agent.one@example.test"])

		slot_dt = self._free_weekday_slot()
		first = frappe.get_doc(
			{
				"doctype": "Appointment",
				"appointment_with": "Customer",
				"party": "Demo Clinic - Patient A",
				"customer_name": "Demo Clinic - Patient A",
				"customer_email": "patient.a@example.test",
				"scheduled_time": slot_dt,
				"status": "Open",
			}
		).insert(ignore_permissions=True)
		self.assertTrue(first.name)

		second = frappe.get_doc(
			{
				"doctype": "Appointment",
				"appointment_with": "Customer",
				"party": "Demo Clinic - Patient B",
				"customer_name": "Demo Clinic - Patient B",
				"customer_email": "patient.b@example.test",
				"scheduled_time": slot_dt,
				"status": "Open",
			}
		)
		# ERPNext Appointment.validate_available_time_slot: booked >= number_of_agents.
		with self.assertRaisesRegex(frappe.ValidationError, "Time slot is not available"):
			second.insert(ignore_permissions=True)

	@staticmethod
	def _free_weekday_slot() -> str:
		start = now_datetime().date()
		for offset in range(1, 14):
			day = start + datetime.timedelta(days=offset)
			if day.weekday() >= 5:
				continue
			for minutes in range(9 * 60, 17 * 60, 30):
				slot = datetime.datetime.combine(day, datetime.time(minutes // 60, minutes % 60))
				value = slot.strftime("%Y-%m-%d %H:%M:%S")
				if not frappe.db.exists("Appointment", {"scheduled_time": value}):
					return value
		raise AssertionError("no free appointment slot in the booking window")

	# --- audit log / operation journal -----------------------------------------------------------

	def test_ai_action_log_is_append_only(self) -> None:
		log = frappe.get_doc(
			{
				"doctype": "AI Action Log",
				"actor": "Administrator",
				"actor_type": "system",
				"action": _unique("test_append_only"),
				"result_code": "ok",
			}
		).insert(ignore_permissions=True)

		log.reason = "attempted edit"
		with self.assertRaises(frappe.ValidationError):
			log.save(ignore_permissions=True)

		with self.assertRaises(frappe.ValidationError):
			log.delete(ignore_permissions=True)

		with self.assertRaises(frappe.ValidationError):
			frappe.rename_doc("AI Action Log", log.name, _unique("renamed-log"), force=True)

	def test_ai_action_log_reference_not_mutated_on_target_rename(self) -> None:
		old_role, new_role = _unique("Rename Role Before"), _unique("Rename Role After")
		frappe.get_doc({"doctype": "Role", "role_name": old_role, "is_custom": 1}).insert(
			ignore_permissions=True
		)
		log = frappe.get_doc(
			{
				"doctype": "AI Action Log",
				"actor": "Administrator",
				"actor_type": "system",
				"action": "test_rename_immutability",
				"target_doctype": "Role",
				"target_name": old_role,
				"result_code": "ok",
			}
		).insert(ignore_permissions=True)

		frappe.rename_doc("Role", old_role, new_role, force=True)
		log.reload()
		self.assertEqual(log.target_doctype, "Role")
		self.assertEqual(log.target_name, old_role)

	def test_ai_action_log_operation_snapshot_survives_forced_rename_attempt(self) -> None:
		meta = frappe.get_meta("AI Action Log")
		self.assertEqual(meta.get_field("operation").fieldtype, "Data")
		self.assertEqual(
			[f.fieldname for f in meta.fields if f.fieldtype in ("Link", "Dynamic Link")],
			[],
			"AI Action Log must hold no Link fields that a rename could rewrite",
		)

		op = self._make_operation()
		log = frappe.get_doc(
			{
				"doctype": "AI Action Log",
				"actor": "Administrator",
				"actor_type": "system",
				"action": "test_operation_snapshot",
				"operation": op.name,
				"result_code": "ok",
			}
		).insert(ignore_permissions=True)

		with self.assertRaisesRegex(frappe.ValidationError, "cannot be renamed"):
			frappe.rename_doc("AI Operation", op.name, _unique("renamed-op"), force=True)

		log.reload()
		self.assertEqual(log.operation, op.name)
		self.assertTrue(frappe.db.exists("AI Operation", op.name))

	def test_ai_operation_unique_identity_key(self) -> None:
		values = self._operation_values()
		doc1 = frappe.get_doc({"doctype": "AI Operation", **values}).insert(ignore_permissions=True)
		self.assertTrue(doc1.identity_key)

		doc2 = frappe.get_doc({"doctype": "AI Operation", **values})
		with self.assertRaises(frappe.UniqueValidationError):
			doc2.insert(ignore_permissions=True)

	def test_ai_operation_identity_fields_immutable_after_insert(self) -> None:
		op = self._make_operation()

		# Non-identity status/result fields stay updatable while the operation is not terminal.
		op.status = "unknown"
		op.attempt_count = 1
		op.save(ignore_permissions=True)

		for field in (
			"principal_id",
			"session_id",
			"kind",
			"idempotency_key",
			"identity_key",
			"request_fingerprint",
		):
			op.reload()
			setattr(op, field, f"mutated-{field}")
			with self.assertRaises(frappe.ValidationError):
				op.save(ignore_permissions=True)

	@staticmethod
	def _operation_values() -> dict[str, str]:
		return {
			"session_id": _unique("sess"),
			"kind": "book_appointment",
			"idempotency_key": _unique("idem"),
			"request_fingerprint": _unique("hash"),
			"status": "pending",
		}

	def _make_operation(self) -> frappe.model.document.Document:
		return frappe.get_doc({"doctype": "AI Operation", **self._operation_values()}).insert(
			ignore_permissions=True
		)


class TestPingOverHTTP(FrappeTestCase):
	"""Committing test; see the module docstring for its cleanup contract."""

	def setUp(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		self.residue = Residue()
		self.addCleanup(self.residue.cleanup)

	def test_ping_http_get_commits_audit_row(self) -> None:
		ai = self.residue.user("ai-http", ["AI Receptionist"])
		self.assertEqual(frappe.db.count("AI Action Log", {"actor": ai.user}), 0)
		response = http("GET", "/api/method/ai_call_center.api.ping", headers=ai.auth)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["status"], "ok")
		# Committed by the request on its own connection, visible to this independent one.
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("AI Action Log", {"actor": ai.user, "action": "ping"}), 1)

	def test_seeded_service_user_has_only_ai_receptionist_and_no_keys(self) -> None:
		user = "ai-receptionist@example.test"
		self.assertTrue(frappe.db.exists("User", user))
		roles = frappe.get_all("Has Role", filters={"parent": user, "parenttype": "User"}, pluck="role")
		self.assertEqual(roles, ["AI Receptionist"])
		seed = [
			r
			for r in seeding.json.loads((seeding.SEED_DIR / "02_user.json").read_text())
			if r["name"] == user
		]
		self.assertEqual(len(seed), 1)
		self.assertFalse({"api_key", "api_secret"} & set(seed[0]))
		self.assertEqual(frappe.db.get_value("Role", "AI Receptionist", "desk_access"), 0)
