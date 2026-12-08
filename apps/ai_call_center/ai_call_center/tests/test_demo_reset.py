"""E2E-38 (app level): demo seed reset, repeated twice, with an out-of-namespace isolation sentinel.

Same isolation contract as ``TestAICallCenter`` in ``test_api.py``: ``Database.commit`` is patched
to a no-op and every test is rolled back in ``tearDown``, so nothing here is committed (the residue
check in CI stays clean). The demo opt-in is applied by patching ``frappe.local.conf`` only for the
duration of a test; the CI site itself is never marked as a demo site.
"""

import contextlib
import copy
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import boundary, seeding
from ai_call_center.tests.support import reset_ai_request_state

ABS = "Appointment Booking Settings"
STAFF = "reception.staff@example.test"
PATIENT_A = "Demo Clinic - Patient A"
DRAFT_ARTICLE = "Demo Clinic: Draft Seasonal Notice"


def _unique(prefix: str) -> str:
	return f"{prefix}-{frappe.generate_hash(length=10)}"


@contextlib.contextmanager
def _site_conf(**values):
	"""Temporarily set (value) or remove (None) site-config keys for the current site."""
	with patch.dict(frappe.local.conf):
		for key, value in values.items():
			if value is None:
				frappe.local.conf.pop(key, None)
			else:
				frappe.local.conf[key] = value
		yield


def _demo_site():
	return _site_conf(
		**{
			seeding.DEMO_MARKER_KEY: seeding.DEMO_MARKER_VALUE,
			seeding.DEMO_RESET_SITES_KEY: [frappe.local.site],
		}
	)


def _clear_caches() -> None:
	for record in seeding.reset_records():
		frappe.clear_document_cache(record["doctype"], seeding._record_name(record))
	frappe.clear_document_cache("Holiday List", seeding.HOLIDAY_LIST)


def _modified_stamps() -> dict[str, object]:
	stamps = {
		seeding._key(r): frappe.db.get_value(r["doctype"], seeding._record_name(r), "modified")
		for r in seeding.reset_records()
	}
	stamps["Holiday List"] = frappe.db.get_value("Holiday List", seeding.HOLIDAY_LIST, "modified")
	return stamps


def _raw_rows(table: str, column: str, value: str) -> list[dict]:
	"""Every stored column of the matching rows, straight from the table (no ORM casting)."""
	return frappe.db.sql(
		f"SELECT * FROM `tab{table}` WHERE `{column}` = %s ORDER BY name", (value,), as_dict=True
	)


def _modify_demo_fixtures() -> None:
	"""Simulate a demo run that changed or removed seeded records."""
	user = frappe.get_doc("User", STAFF)
	user.enabled = 0
	user.append("roles", {"role": "AI Receptionist"})
	user.save(ignore_permissions=True)
	frappe.db.set_value("Customer", PATIENT_A, "customer_type", "Company")
	frappe.db.set_value("Contact", "Alex Rivera", "first_name", "Changed")
	frappe.db.set_value("HD Article", DRAFT_ARTICLE, "status", "Published")
	frappe.db.set_value("Role", "AI Receptionist", "desk_access", 1)
	frappe.db.set_single_value(ABS, "advance_booking_days", 7)
	frappe.delete_doc("Contact", "Casey Kim", ignore_permissions=True, force=True)
	_clear_caches()


class TestDemoReset(FrappeTestCase):
	def setUp(self) -> None:
		frappe.set_user("Administrator")
		commit_patch = patch.object(type(frappe.local.db), "commit", lambda *args, **kwargs: None)
		commit_patch.start()
		self.addCleanup(commit_patch.stop)
		reset_ai_request_state()  # seeded saves run guard/hook code that reads request/denial state
		self.addCleanup(reset_ai_request_state)
		seeding.seed()
		_clear_caches()

	def tearDown(self) -> None:
		frappe.db.rollback()
		_clear_caches()
		frappe.set_user("Administrator")

	def _reset(self) -> dict[str, list[str]]:
		with _demo_site():
			result = seeding.reset_demo()
		_clear_caches()
		return result

	# --- (a) seed + reset twice: identical fixture state --------------------------------------------

	def test_seed_then_reset_twice_gives_identical_fixture_state(self) -> None:
		self._reset()
		first_state, first_stamps = seeding.fixture_state(), _modified_stamps()

		second = self._reset()

		self.assertEqual(second, {"inserted": [], "restored": []})
		self.assertEqual(seeding.fixture_state(), first_state)
		self.assertEqual(_modified_stamps(), first_stamps)
		self.assertEqual(first_state, seeding.expected_state())
		self.assertNotIn(None, first_state.values())

	# --- (b) out-of-namespace sentinel is untouched ----------------------------------------------------

	def test_out_of_namespace_sentinel_untouched_by_two_resets(self) -> None:
		sentinel_customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": _unique("Sentinel Customer"),
				"customer_type": "Individual",
			}
		).insert(ignore_permissions=True)
		# Also linked to a demo Customer, so restoring that Customer runs right next to it.
		sentinel_contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": _unique("Sentinel"),
				"email_ids": [{"email_id": f"{_unique('sentinel')}@example.test", "is_primary": 1}],
				"links": [
					{"link_doctype": "Customer", "link_name": sentinel_customer.name},
					{"link_doctype": "Customer", "link_name": PATIENT_A},
				],
			}
		).insert(ignore_permissions=True)
		audit_row = boundary.log_action(
			actor="Administrator",
			action=_unique("reset_sentinel"),
			target_doctype="Customer",
			target_name=PATIENT_A,
			result_code="ok",
			outcome="success",
		)

		def snapshot() -> dict[str, object]:
			return {
				"customer": _raw_rows("Customer", "name", sentinel_customer.name),
				"contact": _raw_rows("Contact", "name", sentinel_contact.name),
				"contact links": _raw_rows("Dynamic Link", "parent", sentinel_contact.name),
				"contact emails": _raw_rows("Contact Email", "parent", sentinel_contact.name),
				"links to sentinel customer": _raw_rows("Dynamic Link", "link_name", sentinel_customer.name),
				"audit row": _raw_rows("AI Action Log", "name", audit_row.name),
				"AI Action Log count": frappe.db.count("AI Action Log"),
				"AI Operation count": frappe.db.count("AI Operation"),
			}

		before = snapshot()
		self.assertEqual(len(before["customer"]), 1)
		self.assertEqual(len(before["contact links"]), 2)
		self.assertEqual(len(before["audit row"]), 1)

		_modify_demo_fixtures()  # so the resets really write demo records (incl. Patient A)
		first = self._reset()
		self.assertIn(f"Customer/{PATIENT_A}", first["restored"])
		self._reset()

		self.assertEqual(snapshot(), before)

	# --- (c) refusal without the demo opt-in ------------------------------------------------------------

	def test_reset_refuses_without_demo_site_opt_in(self) -> None:
		marker, sites, site = seeding.DEMO_MARKER_KEY, seeding.DEMO_RESET_SITES_KEY, frappe.local.site
		cases = {
			"no opt-in keys": {marker: None, sites: None},
			"marker only": {marker: "demo", sites: None},
			"allowlist only": {marker: None, sites: [site]},
			"wrong marker": {marker: "production", sites: [site]},
			"site not allowlisted": {marker: "demo", sites: [_unique("other-site")]},
			"allowlist not a list": {marker: "demo", sites: site},
		}
		_modify_demo_fixtures()
		changed_state = seeding.fixture_state()
		changed_stamps = _modified_stamps()
		self.assertNotEqual(changed_state, seeding.expected_state())

		for label, conf in cases.items():
			with self.subTest(label), _site_conf(**conf):
				with self.assertRaisesRegex(frappe.PermissionError, "Demo reset refused"):
					seeding.reset_demo()
				_clear_caches()
				self.assertEqual(seeding.fixture_state(), changed_state)
				self.assertEqual(_modified_stamps(), changed_stamps)
				self.assertFalse(frappe.db.exists("Contact", "Casey Kim"))

	def test_reset_is_not_a_whitelisted_method_or_hook(self) -> None:
		for name in ("reset_demo", "assert_demo_site"):
			self.assertNotIn(getattr(seeding, name), frappe.whitelisted, name)
		self.assertNotIn("ai_call_center.seeding.reset_demo", boundary.PUBLISHED_METHODS)
		self.assertNotIn("reset_demo", str(frappe.get_hooks(app_name="ai_call_center")))

	def test_reset_skips_ai_settings_and_leaves_pepper_untouched(self) -> None:
		self.assertTrue(seeding.pepper_is_stored())
		frappe.db.set_single_value(seeding.AI_SETTINGS, "challenge_ttl_minutes", 9)
		frappe.clear_document_cache(seeding.AI_SETTINGS, seeding.AI_SETTINGS)

		def ai_settings_snapshot() -> dict[str, object]:
			return {
				"singles": frappe.db.sql(
					"SELECT field, value FROM `tabSingles` WHERE doctype = %s ORDER BY field",
					(seeding.AI_SETTINGS,),
					as_dict=True,
				),
				"auth": frappe.db.sql(
					"SELECT doctype, name, fieldname, password, encrypted FROM `__Auth`"
					" WHERE doctype = %s ORDER BY name, fieldname",
					(seeding.AI_SETTINGS,),
					as_dict=True,
				),
			}

		before = ai_settings_snapshot()
		self.assertGreater(len(before["singles"]), 0)
		self.assertEqual(len(before["auth"]), 1)

		_modify_demo_fixtures()
		self._reset()
		self._reset()

		self.assertEqual(ai_settings_snapshot(), before)

	def test_reset_restores_custom_field_without_name_in_seed(self) -> None:
		cf_name = "Contact-contact_preference"
		frappe.db.set_value("Custom Field", cf_name, "label", "Changed Preference")
		frappe.clear_document_cache("Custom Field", cf_name)

		result = self._reset()

		self.assertEqual(result["restored"], [f"Custom Field/{cf_name}"])
		self.assertEqual(
			frappe.db.get_value("Custom Field", cf_name, "label"),
			"Contact Preference",
		)

	# --- (c2) AI Operations Manager: install metadata ignored, real drift restored ---------------------

	MANAGER_ROLE = "AI Operations Manager"
	MANAGER_USER = "mis.mgr@example.test"  # AI Operations Manager only (split 2026-12-08)

	def test_reset_ignores_role_is_custom_install_metadata(self) -> None:
		# Frappe auto-creates every role named in a DocType's DocPerms (here AI Operations Manager,
		# AI Operation / AI Action Log) with is_custom=0 while the DocTypes sync, before seed() runs;
		# seed() then leaves it alone although seed/01_role.json says is_custom=1. That is install
		# metadata, so the first reset of a fresh site must not report any role as restored.
		for record in seeding.reset_records():
			if record["doctype"] == "Role":
				frappe.db.set_value("Role", record["name"], "is_custom", 0)
		_clear_caches()

		first = self._reset()

		self.assertEqual(first, {"inserted": [], "restored": []})
		self.assertEqual(frappe.db.get_value("Role", self.MANAGER_ROLE, "is_custom"), 0)
		self.assertEqual(seeding.fixture_state(), seeding.expected_state())

	def test_reset_restores_tampered_manager_role_desk_access(self) -> None:
		frappe.db.set_value("Role", self.MANAGER_ROLE, "is_custom", 0)  # as Frappe auto-creates it
		frappe.db.set_value("Role", self.MANAGER_ROLE, "desk_access", 0)
		_clear_caches()

		first = self._reset()

		self.assertEqual(first["restored"], [f"Role/{self.MANAGER_ROLE}"])
		self.assertEqual(first["inserted"], [])
		self.assertNotIn("not_restored", first)
		self.assertEqual(frappe.db.get_value("Role", self.MANAGER_ROLE, "desk_access"), 1)
		self.assertEqual(self._reset(), {"inserted": [], "restored": []})

	def test_reset_restores_manager_user_without_the_manager_role(self) -> None:
		frappe.db.set_value("Role", self.MANAGER_ROLE, "is_custom", 0)  # as Frappe auto-creates it
		user = frappe.get_doc("User", self.MANAGER_USER)
		for row in list(user.roles):
			if row.role == self.MANAGER_ROLE:
				user.remove(row)
		user.save(ignore_permissions=True)
		_clear_caches()
		self.assertNotIn(
			self.MANAGER_ROLE, [row.role for row in frappe.get_doc("User", self.MANAGER_USER).roles]
		)

		first = self._reset()

		self.assertEqual(first["restored"], [f"User/{self.MANAGER_USER}"])
		self.assertEqual(first["inserted"], [])
		self.assertNotIn("not_restored", first)
		self.assertEqual(
			[row.role for row in frappe.get_doc("User", self.MANAGER_USER).roles],
			[self.MANAGER_ROLE],
		)
		self.assertEqual(self._reset(), {"inserted": [], "restored": []})

	# --- (d) modified demo fixtures are restored -------------------------------------------------------

	def test_reset_restores_modified_and_deleted_demo_fixtures(self) -> None:
		_modify_demo_fixtures()

		result = self._reset()

		self.assertEqual(result["inserted"], ["Contact/Casey Kim"])
		self.assertEqual(
			sorted(result["restored"]),
			sorted(
				[
					"Role/AI Receptionist",
					f"User/{STAFF}",
					f"{ABS}/{ABS}",
					f"Customer/{PATIENT_A}",
					"Contact/Alex Rivera",
					f"HD Article/{DRAFT_ARTICLE}",
				]
			),
		)
		self.assertEqual(seeding.fixture_state(), seeding.expected_state())
		user = frappe.get_doc("User", STAFF)
		self.assertEqual(user.enabled, 1)
		self.assertEqual([row.role for row in user.roles], ["Sales User"])
		self.assertEqual(frappe.db.get_value("Customer", PATIENT_A, "customer_type"), "Individual")
		self.assertEqual(frappe.db.get_value("Contact", "Alex Rivera", "first_name"), "Alex")
		self.assertEqual(frappe.db.get_value("HD Article", DRAFT_ARTICLE, "status"), "Draft")
		self.assertEqual(frappe.db.get_value("Role", "AI Receptionist", "desk_access"), 0)
		self.assertEqual(frappe.get_single(ABS).advance_booking_days, 14)
		contact = frappe.get_doc("Contact", "Casey Kim")
		self.assertIn("Demo Clinic - Patient C", [link.link_name for link in contact.links])

	def test_reset_does_not_mutate_the_seed_records(self) -> None:
		# Frappe's Document.update() writes "doctype" into the child-row dicts it is given; if those
		# were the seed's own rows, the post-save comparison would fail for every record with a
		# child table (User roles, Contact e-mails/phones/links, Booking Settings agents/slots).
		records = seeding.reset_records()
		pristine = copy.deepcopy(records)
		_modify_demo_fixtures()

		with _demo_site(), patch.object(seeding, "reset_records", return_value=records):
			result = seeding.reset_demo()
		_clear_caches()

		self.assertEqual(records, pristine)
		self.assertNotIn("not_restored", result)

	def test_reset_reports_user_with_role_profile_as_not_restored(self) -> None:
		rp_name = _unique("Demo Reset Profile")
		role_profile = frappe.get_doc(
			{
				"doctype": "Role Profile",
				"role_profile": rp_name,
				"roles": [{"role": "AI Receptionist"}],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.clear_document_cache, "Role Profile", role_profile.name)

		user = frappe.get_doc("User", STAFF)
		user.append("role_profiles", {"role_profile": role_profile.name})
		user.save(ignore_permissions=True)
		frappe.db.set_value("Customer", PATIENT_A, "customer_type", "Company")
		_clear_caches()

		result = self._reset()

		self.assertIn(f"User/{STAFF}: role profile assigned", result.get("not_restored", []))
		self.assertNotIn(f"User/{STAFF}", result["restored"])
		self.assertIn(f"Customer/{PATIENT_A}", result["restored"])
		self.assertEqual(frappe.db.get_value("Customer", PATIENT_A, "customer_type"), "Individual")
