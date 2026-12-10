"""SEC-02d staff session revocation (OC-11, OC-15; docs/12 §1.7) over Frappe's real WSGI application.

Committing tests (HTTP requests run on their own connections, see tests/support.py). Everything a
test commits is removed in cleanup; the CI residue check asserts nothing is left behind (revocation
audit rows target the test users and are removed by ``_remove_revocation_rows``).
"""

import json
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import add_to_date, now_datetime
from frappe.utils.password import update_password

from ai_call_center import boundary, management, staff_sessions
from ai_call_center.session_ids import stored_sid
from ai_call_center.tests.support import (
	assert_native_mcp_refused,
	cached_session,
	http,
	in_new_connection,
	recache_session,
	session_data,
	unique,
)
from ai_call_center.tests.test_boundary import BoundaryTestCase

SEARCH = "ai_call_center.api.kb.search_kb"
UP = "frappe.core.doctype.user_permission.user_permission"
PATIENT_A, PATIENT_B = "Demo Clinic - Patient A", "Demo Clinic - Patient B"


def user_roles(user: str) -> list[str]:
	"""Role rows in the database (Frappe's Redis role cache can hold uncommitted values)."""
	frappe.db.rollback()
	return frappe.get_all("Has Role", filters={"parent": user, "parenttype": "User"}, pluck="role")


class StaffSessionTestCase(BoundaryTestCase):
	def setUp(self) -> None:
		# Registered first, so it runs last (after Residue.cleanup has deleted the test users).
		self.addCleanup(self._remove_revocation_rows)
		super().setUp()

	def _remove_revocation_rows(self) -> None:
		frappe.db.rollback()
		users = tuple(self.residue.users) or ("",)
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE action = %s AND target_name IN %s",
			(staff_sessions.ACTION, users),
		)
		frappe.db.sql(
			"DELETE FROM `tabDefaultValue` WHERE defkey = %s AND parent IN %s",
			(staff_sessions.PENDING_KEY, users),
		)
		frappe.db.commit()

	# --- helpers -------------------------------------------------------------------------------

	def staff(self, label: str, roles: list[str]):
		"""A staff user with an API key and a logged-in Desk (cookie) session."""
		password = frappe.generate_hash(length=24)
		principal = self.residue.user(label, roles, password=password)
		login = http("POST", "/api/method/login", data={"usr": principal.user, "pwd": password})
		self.assertEqual(login.status, 200, login.body)
		sid = login.cookies["sid"]
		self.assertTrue(cached_session(sid))  # cached by Session.start
		return principal, {"Cookie": f"sid={sid}"}, sid

	def search(self, headers: dict[str, str]):
		# Always correlated: denial rows of rejected requests (actor Guest) are then removed by cleanup.
		headers = {**self.residue.correlation("search"), **headers}
		return http("GET", f"/api/method/{SEARCH}", headers=headers, query={"query": "Demo"})

	def assertSessionValid(self, principal, cookie) -> None:
		self.assertEqual(self.search(cookie).status, 200)
		self.assertEqual(self.search(principal.auth).status, 200)  # API key still authenticates

	def assertRevoked(self, principal, cookie) -> None:
		"""OC-11: the pre-change Desk session and API key are rejected, nothing is written, and each
		refusal leaves its durable denial row (read back from a separate connection)."""
		corr = self.residue.correlation("revoked")
		self.assertError(self.search({**cookie, **corr}), 401, "session_expired")
		rows = in_new_connection(
			lambda: frappe.get_all(
				"AI Action Log",
				filters={"correlation_id": corr["X-Correlation-ID"]},
				fields=["actor", "reason", "outcome"],
			)
		)
		self.assertEqual(
			[(r.actor, r.reason, r.outcome) for r in rows], [("Guest", "session_expired", "denied")]
		)

		operations = frappe.db.count("AI Operation")
		corr = self.residue.correlation("revoked-doc")
		response = http(
			"POST",
			"/api/resource/AI Operation",
			headers={**cookie, **corr},
			json_body={"kind": "x", "idempotency_key": unique("k"), "request_fingerprint": "f"},
		)
		self.assertEqual(response.status, 403, response.body)
		self.assertOneDenialRow(
			corr["X-Correlation-ID"], actor="Guest", result_code="permission_denied", outcome="denied"
		)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("AI Operation"), operations)  # no mutation

		self.assertError(self.search(principal.auth), 401, "unauthenticated")
		self.assertFalse(frappe.db.get_value("User", principal.user, "api_key"))
		self.assertFalse(
			frappe.db.exists("__Auth", {"doctype": "User", "name": principal.user, "fieldname": "api_secret"})
		)
		self.assertEqual(frappe.db.count("Sessions", {"user": principal.user}), 0)

	def revocation_rows(self, user: str) -> list:
		frappe.db.rollback()
		return frappe.get_all(
			"AI Action Log",
			filters={"action": staff_sessions.ACTION, "target_name": user},
			fields=["*"],
			order_by="creation asc",
		)

	def assertOneRevocation(self, user: str, reason: str, **details) -> dict:
		rows = self.revocation_rows(user)
		self.assertEqual(len(rows), 1, rows)
		row = rows[0]
		self.assertIn(reason, row.reason.split(","), row)
		self.assertEqual(
			(row.target_doctype, row.result_code, row.outcome),
			("User", staff_sessions.RESULT_CODE, "success"),
		)
		# A completed revocation leaves no marker.
		self.assertFalse(staff_sessions.has_pending_revocation(user))
		recorded = json.loads(row.details)
		self.assertEqual(set(recorded) - {"recovered"}, {"sessions_revoked", "api_key_revoked", "reasons"})
		for key, value in details.items():
			self.assertEqual(recorded[key], value, (key, recorded))
		return row

	def save_roles(self, user: str, roles: list[str]) -> None:
		doc = frappe.get_doc("User", user)
		doc.set("roles", [{"role": role} for role in roles])
		doc.save(ignore_permissions=True)


class TestRevocationTriggers(StaffSessionTestCase):
	def test_oc11_role_removed_by_user_save_revokes_session_and_key(self) -> None:
		"""Administrator removes a role (User save): old sid 401 on a covered method, 403 on a
		protected DocType, API key rejected, one audit row without secrets."""
		staff, cookie, sid = self.staff("oc11", ["Agent", "Sales User"])
		secret = staff.api_secret
		self.assertSessionValid(staff, cookie)

		self.save_roles(staff.user, ["Agent"])  # still allowed on search_kb: only revocation refuses
		frappe.db.commit()

		self.assertRevoked(staff, cookie)
		row = self.assertOneRevocation(
			staff.user, staff_sessions.ROLE_CHANGED, sessions_revoked=1, api_key_revoked=True
		)
		self.assertEqual(row.actor, "Administrator")
		self.assertEqual(row.action, staff_sessions.ACTION)
		serialized = json.dumps(row, default=str)
		for material in (sid, staff.api_key, secret):
			self.assertNotIn(material, serialized)
		self.assertIsNone(cached_session(sid))

	def test_role_added_also_revokes(self) -> None:
		staff, cookie, _sid = self.staff("upgrade", ["Agent"])
		self.save_roles(staff.user, ["Agent", "Sales User"])
		frappe.db.commit()
		self.assertRevoked(staff, cookie)
		self.assertOneRevocation(staff.user, staff_sessions.ROLE_CHANGED, sessions_revoked=1)

	def test_oc15_standalone_user_permission_removal_revokes(self) -> None:
		staff = self.residue.user("oc15", ["Agent"], keys=False)
		permission = frappe.get_doc(
			{"doctype": "User Permission", "user": staff.user, "allow": "Customer", "for_value": PATIENT_A}
		).insert(ignore_permissions=True)
		frappe.db.commit()  # the grant itself is an authorization change (user had no credential yet)
		self.assertOneRevocation(staff.user, "user_permission_changed", sessions_revoked=0)
		self._remove_revocation_rows()

		password = frappe.generate_hash(length=24)
		update_password(staff.user, password)
		frappe.db.commit()
		login = http("POST", "/api/method/login", data={"usr": staff.user, "pwd": password})
		cookie = {"Cookie": f"sid={login.cookies['sid']}"}
		self.assertEqual(self.search(cookie).status, 200)

		response = http(
			"DELETE", f"/api/resource/User Permission/{permission.name}", headers=self.admin_auth()
		)
		self.assertEqual(response.status, 202, response.body)
		frappe.db.rollback()
		self.assertEqual(user_roles(staff.user), ["Agent"])  # no role change
		corr = self.residue.correlation("oc15")
		self.assertError(self.search({**cookie, **corr}), 401, "session_expired")
		self.assertOneRevocation(staff.user, "user_permission_changed", sessions_revoked=1)

	def test_has_role_child_rows_changed_without_user_save(self) -> None:
		"""v1 REST DELETE of a Has Role row (frappe.delete_doc on the child) and a direct child insert."""
		deleted, deleted_cookie, _ = self.staff("hasrole-del", ["Agent", "Sales User"])
		inserted, inserted_cookie, _ = self.staff("hasrole-ins", ["Agent"])
		modified = frappe.db.get_value("User", deleted.user, "modified")
		row = frappe.db.get_value("Has Role", {"parent": deleted.user, "role": "Sales User"}, "name")

		response = http("DELETE", f"/api/resource/Has Role/{row}", headers=self.admin_auth())
		self.assertEqual(response.status, 202, response.body)
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Has Role", row))
		self.assertEqual(frappe.db.get_value("User", deleted.user, "modified"), modified)  # no User save
		self.assertRevoked(deleted, deleted_cookie)
		self.assertOneRevocation(deleted.user, staff_sessions.ROLE_CHANGED, sessions_revoked=1)

		frappe.get_doc(
			{
				"doctype": "Has Role",
				"parenttype": "User",
				"parentfield": "roles",
				"parent": inserted.user,
				"role": "Sales User",
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.assertRevoked(inserted, inserted_cookie)
		self.assertOneRevocation(inserted.user, staff_sessions.ROLE_CHANGED, sessions_revoked=1)

	def test_has_role_delete_evicts_the_cached_effective_roles(self) -> None:
		"""A native child delete never clears Frappe's per-user ``roles`` cache. The revocation must evict
		it (whatever the API key), so the removed role is gone from ``frappe.get_roles`` at once - with
		no login and no User save in between."""
		victim, cookie, _ = self.staff("hasrole-cache", ["Agent", "Sales User"])
		frappe.db.rollback()
		self.assertIn("Sales User", frappe.get_roles(victim.user))  # populates the Redis roles hash
		self.assertTrue(frappe.cache.hget("roles", victim.user))
		row = frappe.db.get_value("Has Role", {"parent": victim.user, "role": "Sales User"}, "name")
		response = http("DELETE", f"/api/resource/Has Role/{row}", headers=self.admin_auth())
		self.assertEqual(response.status, 202, response.body)
		frappe.local.cache.pop(frappe.cache.make_key("roles"), None)
		self.assertIsNone(frappe.cache.hget("roles", victim.user))
		roles = in_new_connection(lambda: frappe.get_roles(victim.user))
		self.assertNotIn("Sales User", roles)
		self.assertIn("Agent", roles)
		self.assertRevoked(victim, cookie)

	def test_has_role_row_moved_out_of_user_or_to_another_parent_revokes_the_old_user(self) -> None:
		"""Sibling cases: ``parenttype`` moved away from ``User`` (or ``parent`` re-pointed) on a direct child
		write: the user the row LEFT loses the sessions too."""
		old, old_cookie, _ = self.staff("hasrole-old", ["Agent", "Sales User"])
		new, new_cookie, _ = self.staff("hasrole-new", ["Agent"])
		row = frappe.db.get_value("Has Role", {"parent": old.user, "role": "Sales User"}, "name")
		response = http(
			"PUT", f"/api/resource/Has Role/{row}", headers=self.admin_auth(), json_body={"parent": new.user}
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertRevoked(old, old_cookie)
		self.assertRevoked(new, new_cookie)

		# parenttype moved away from User: only the BEFORE image names the user (unit: a REST write of
		# an orphan row is refused by Frappe itself).
		third, _cookie, _ = self.staff("hasrole-third", ["Agent", "Sales User"])
		before = frappe.get_doc(
			"Has Role", frappe.db.get_value("Has Role", {"parent": third.user, "role": "Sales User"}, "name")
		)
		moved = frappe.get_doc("Has Role", before.name)
		moved.parenttype = "Role"
		moved.get_doc_before_save = lambda: before
		with patch.object(staff_sessions, "schedule_revocation") as schedule:
			staff_sessions._has_role_change(moved, "on_update")
		schedule.assert_called_once_with(third.user, staff_sessions.ROLE_CHANGED)

	def test_role_disabled_and_desk_access_changed(self) -> None:
		disabled_role = self._role(desk_access=1)
		desk_role = self._role(desk_access=1)
		holder, holder_cookie, _ = self.staff("role-disabled", ["Agent", disabled_role])
		desk, desk_cookie, _ = self.staff("role-desk", ["Agent", desk_role])
		bystander, bystander_cookie, _ = self.staff("role-other", ["Agent"])

		role = frappe.get_doc("Role", disabled_role)
		role.disabled = 1
		role.save(ignore_permissions=True)
		frappe.db.commit()
		self.assertFalse(frappe.db.exists("Has Role", {"role": disabled_role}))  # natively raw-deleted
		self.assertRevoked(holder, holder_cookie)
		self.assertOneRevocation(holder.user, staff_sessions.ROLE_DISABLED, sessions_revoked=1)

		role = frappe.get_doc("Role", desk_role)
		role.desk_access = 0
		role.save(ignore_permissions=True)
		frappe.db.commit()
		self.assertRevoked(desk, desk_cookie)
		self.assertOneRevocation(desk.user, staff_sessions.ROLE_DESK_ACCESS_CHANGED, sessions_revoked=1)

		self.assertSessionValid(bystander, bystander_cookie)
		self.assertEqual(self.revocation_rows(bystander.user), [])

	def test_user_type_change_revokes_users_of_that_type(self) -> None:
		role = self._role(desk_access=0)
		user_type = f"SEC02d Type {unique('ut')}"
		# Native User Type saves copy standard DocPerms into Custom DocPerm (File): restore exactly.
		self.addCleanup(
			self._remove_user_type, user_type, set(frappe.get_all("Custom DocPerm", pluck="name"))
		)
		frappe.get_doc({"doctype": "User Type", "name": user_type, "role": role}).insert(
			ignore_permissions=True
		)
		frappe.db.commit()
		member, member_cookie, _ = self.staff("usertype", ["Agent"])
		other, other_cookie, _ = self.staff("usertype-other", ["Agent"])
		frappe.db.set_value("User", member.user, "user_type", user_type)  # raw: no User save
		frappe.db.commit()

		doc = frappe.get_doc("User Type", user_type)
		doc.save(ignore_permissions=True)  # unchanged definition: nobody is revoked
		frappe.db.commit()
		self.assertEqual(self.revocation_rows(member.user), [])

		doc.apply_user_permission_on = "Customer"
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		self.assertRevoked(member, member_cookie)
		self.assertOneRevocation(member.user, staff_sessions.USER_TYPE_CHANGED, sessions_revoked=1)
		self.assertSessionValid(other, other_cookie)
		self.assertEqual(self.revocation_rows(other.user), [])

	def test_disable_and_own_role_change_revoke(self) -> None:
		"""Disabling (idempotent with Frappe's native logout) and a user changing their OWN roles
		over their own Desk session (no keep_current)."""
		disabled, disabled_cookie, _ = self.staff("disabled", ["Agent"])
		response = http(
			"PUT", f"/api/resource/User/{disabled.user}", headers=self.admin_auth(), json_body={"enabled": 0}
		)
		self.assertEqual(response.status, 200, response.body)
		corr = self.residue.correlation("disabled")
		self.assertError(self.search({**disabled_cookie, **corr}), 401, "session_expired")
		self.assertError(self.search(disabled.auth), 401, "unauthenticated")
		self.assertOneRevocation(disabled.user, staff_sessions.USER_DISABLED, api_key_revoked=True)

		manager, cookie, sid = self.staff("self", ["System Manager", "Agent"])
		roles = [{"role": r} for r in ("System Manager", "Agent", "Sales User")]
		csrf = (session_data(cached_session(sid)) or {}).get("csrf_token")
		response = http(
			"PUT",
			f"/api/resource/User/{manager.user}",
			headers={**cookie, **({"X-Frappe-CSRF-Token": csrf} if csrf else {})},
			json_body={"roles": roles},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertRevoked(manager, cookie)
		row = self.assertOneRevocation(manager.user, staff_sessions.ROLE_CHANGED, sessions_revoked=1)
		self.assertEqual(row.actor, manager.user)

	def test_bulk_user_permission_methods_keep_native_effect_and_revoke(self) -> None:
		cleared, cleared_cookie, _ = self.staff("bulk-clear", ["Agent"])
		narrowed, narrowed_cookie, _ = self.staff("bulk-narrow", ["Agent"])
		for value in (PATIENT_A, PATIENT_B):
			self._raw_permission(cleared.user, value)
		for applicable in ("Sales Order", "Sales Invoice"):
			self._raw_permission(narrowed.user, PATIENT_A, applicable_for=applicable)
		frappe.db.commit()
		admin = self.admin_auth()

		response = http(
			"POST",
			f"/api/method/{UP}.clear_user_permissions",
			headers=admin,
			data={"user": cleared.user, "for_doctype": "Customer"},
		)
		self.assertEqual((response.status, response.message), (200, 2), response.body)  # native result
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("User Permission", {"user": cleared.user}), 0)
		self.assertRevoked(cleared, cleared_cookie)
		self.assertOneRevocation(cleared.user, staff_sessions.BULK_USER_PERMISSION_CHANGE, sessions_revoked=1)

		# add_user_permissions, delete-only branch: keep Sales Order, drop Sales Invoice (raw delete).
		data = {
			"user": narrowed.user,
			"doctype": "Customer",
			"docname": PATIENT_A,
			"apply_to_all_doctypes": 0,
			"applicable_doctypes": ["Sales Order"],
			"is_default": 0,
			"hide_descendants": 0,
		}
		response = http(
			"POST", f"/api/method/{UP}.add_user_permissions", headers=admin, data={"data": json.dumps(data)}
		)
		self.assertEqual((response.status, response.message), (200, 1), response.body)
		frappe.db.rollback()
		self.assertEqual(
			frappe.get_all("User Permission", filters={"user": narrowed.user}, pluck="applicable_for"),
			["Sales Order"],
		)
		self.assertRevoked(narrowed, narrowed_cookie)
		self.assertOneRevocation(
			narrowed.user, staff_sessions.BULK_USER_PERMISSION_CHANGE, sessions_revoked=1
		)

		# Native authorization unchanged: a non-System Manager is refused (403), nothing revoked.
		agent, agent_cookie, _ = self.staff("bulk-agent", ["Agent"])
		response = http(
			"POST",
			f"/api/method/{UP}.clear_user_permissions",
			headers=agent.auth,
			data={"user": agent.user, "for_doctype": "Customer"},
		)
		self.assertEqual(response.status, 403, response.body)
		self.assertSessionValid(agent, agent_cookie)
		self.assertEqual(self.revocation_rows(agent.user), [])

	def test_mcp_update_document_of_user_roles_revokes(self) -> None:
		"""A role change of a User saves it (User.save -> User on_update) and revokes the staff sessions. Over native
		MCP (update_document) the same change is refused for a System Manager without a Nod role (I3)."""
		manager = self.residue.user("mcp-admin", ["System Manager"])
		staff, cookie, _ = self.staff("mcp-target", ["Agent", "Sales User"])
		previous = frappe.db.get_single_value("System Settings", "enable_mcp")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("System Settings", "enable_mcp", previous)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()
		# I3: the native MCP document tool is closed to a System Manager (no Nod role): refused before the write.
		corr = self.residue.correlation("roles-mcp")
		refused = http(
			"POST",
			"/api/v2/mcp",
			headers={**manager.auth, **corr, "Accept": "application/json"},
			json_body={
				"jsonrpc": "2.0",
				"id": 1,
				"method": "tools/call",
				"params": {
					"name": "update_document",
					"arguments": {
						"doctype": "User",
						"name": staff.user,
						"data": {"roles": [{"role": "Agent"}]},
					},
				},
			},
		)
		assert_native_mcp_refused(self, refused, corr["X-Correlation-ID"], manager.user)
		self.assertEqual(self.revocation_rows(staff.user), [])
		# The same role change over REST still runs User.save, so the revocation it must cause is unchanged.
		response = http(
			"PUT",
			f"/api/resource/User/{staff.user}",
			headers={**manager.auth, "Accept": "application/json"},
			json_body={"roles": [{"role": "Agent"}]},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertRevoked(staff, cookie)
		row = self.assertOneRevocation(staff.user, staff_sessions.ROLE_CHANGED, sessions_revoked=1)
		self.assertEqual(row.actor, manager.user)

	def test_import_flag_path_revokes_without_a_request(self) -> None:
		"""Background/import saves (Role Profile re-save, Data Import) run outside a request: the
		after-commit revocation does not depend on after_request."""
		staff, cookie, _ = self.staff("import", ["Agent", "Sales User"])
		frappe.flags.in_import = True
		try:
			self.save_roles(staff.user, ["Agent"])
			frappe.db.commit()
		finally:
			frappe.flags.in_import = False
		self.assertRevoked(staff, cookie)
		self.assertOneRevocation(staff.user, staff_sessions.ROLE_CHANGED, sessions_revoked=1)

	# --- fixtures ------------------------------------------------------------------------------

	def _role(self, *, desk_access: int) -> str:
		name = f"Rename Role {unique('sec02d')}"  # matched by the CI residue check
		frappe.get_doc({"doctype": "Role", "role_name": name, "desk_access": desk_access}).insert(
			ignore_permissions=True
		)
		frappe.db.commit()
		self.addCleanup(self._remove_role, name)
		return name

	def _remove_role(self, role: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("Has Role", {"role": role})
		frappe.db.delete("Custom DocPerm", {"role": role})
		frappe.db.delete("Role", {"name": role})
		frappe.db.commit()
		frappe.clear_cache()

	def _remove_user_type(self, user_type: str, custom_docperms: set[str]) -> None:
		frappe.db.rollback()
		for name in set(frappe.get_all("Custom DocPerm", pluck="name")) - custom_docperms:
			frappe.db.delete("Custom DocPerm", {"name": name})
		for child in ("User Document Type", "User Select Document Type", "User Type Module"):
			frappe.db.delete(child, {"parent": user_type, "parenttype": "User Type"})
		frappe.db.delete("User Type", {"name": user_type})
		frappe.db.commit()
		frappe.cache.delete_value("non_standard_user_types")
		frappe.clear_cache()

	def _raw_permission(self, user: str, value: str, applicable_for: str | None = None) -> None:
		"""Fixture rows without document events (setting them up is not the change under test)."""
		doc = frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user,
				"allow": "Customer",
				"for_value": value,
				"apply_to_all_doctypes": 0 if applicable_for else 1,
				"applicable_for": applicable_for,
			}
		)
		doc.set_new_name()
		doc.db_insert()


class TestRevocationGuarantees(StaffSessionTestCase):
	def test_unchanged_saves_and_self_profile_edit_keep_the_session(self) -> None:
		staff, cookie, _ = self.staff("unchanged", ["Agent"])
		user = frappe.get_doc("User", staff.user)
		user.save(ignore_permissions=True)  # same role set
		frappe.db.commit()

		response = http(  # self-edit of an own profile field (own API key)
			"PUT", f"/api/resource/User/{staff.user}", headers=staff.auth, json_body={"location": "Lab"}
		)
		self.assertEqual(response.status, 200, response.body)
		contact = frappe.get_doc({"doctype": "Contact", "first_name": unique("contact")}).insert(
			ignore_permissions=True
		)
		contact.last_name = "Changed"
		contact.save(ignore_permissions=True)
		frappe.delete_doc("Contact", contact.name, ignore_permissions=True, force=True)
		frappe.db.commit()

		self.assertSessionValid(staff, cookie)
		self.assertEqual(frappe.db.get_value("User", staff.user, "location"), "Lab")
		self.assertEqual(self.revocation_rows(staff.user), [])

	def test_rolled_back_change_revokes_nothing(self) -> None:
		"""Scheduling is after-commit: the triggering transaction is never committed early."""
		staff, cookie, _ = self.staff("rollback", ["Agent", "Sales User"])
		self.save_roles(staff.user, ["Agent"])
		self.assertEqual(frappe.db.count("Sessions", {"user": staff.user}), 1)  # nothing ran yet
		self.assertIn("Sales User", user_roles(staff.user))
		self.assertSessionValid(staff, cookie)
		self.assertEqual(self.revocation_rows(staff.user), [])
		self.assertFalse(staff_sessions.has_pending_revocation(staff.user))  # the marker rolled back too

	def test_recached_revoked_sid_is_rejected(self) -> None:
		"""C: an in-flight request re-writes the revoked sid into Redis (Session.update after the
		response); the next request with that sid is still an expired session."""
		staff, cookie, sid = self.staff("recache", ["Agent", "Sales User"])
		self.assertEqual(self.search(cookie).status, 200)
		cached = cached_session(sid)
		self.assertTrue(cached)

		self.save_roles(staff.user, ["Agent"])  # search_kb stays allowed for the remaining role
		frappe.db.commit()
		self.assertIsNone(cached_session(sid))
		recache_session(sid, cached)  # the in-flight re-write
		self.assertTrue(cached_session(sid))

		corr = self.residue.correlation("recache")
		self.assertError(self.search({**cookie, **corr}), 401, "session_expired")
		self.assertOneDenialRow(corr["X-Correlation-ID"], actor="Guest", reason="session_expired")
		self.assertIsNone(cached_session(sid))  # the cached copy is dropped
		self.assertEqual(self.search(cookie).status, 401)

	def test_recached_revoked_sid_is_rejected_whatever_the_authorization_header(self) -> None:
		"""Frappe keeps the resumed cookie user when an ``Authorization`` header does not authenticate
		(``auth.validate_auth``: a header that is not exactly two words is ignored; a two-word header that
		no scheme accepts only fails for a Guest), so a re-cached revoked ``sid`` plus a junk header must
		still be dropped."""
		for header in ("x", "Foo bar", "Basic", "token a:b:c"):
			staff, cookie, sid = self.staff("recache-hdr", ["Agent", "Sales User"])
			cached = cached_session(sid)
			self.assertTrue(cached)
			self.save_roles(staff.user, ["Agent"])
			frappe.db.commit()
			self.assertIsNone(cached_session(sid))
			recache_session(sid, cached)  # the in-flight re-write
			corr = self.residue.correlation("recache-hdr")
			response = self.search({**cookie, "Authorization": header, **corr})
			self.assertEqual(response.status, 401, (header, response.body))
			self.assertNotEqual(response.message.get("status"), "ok", header)
			self.assertIsNone(cached_session(sid), header)  # the cached copy is dropped
			self.assertEqual(self.search(cookie).status, 401, header)

	def test_a_valid_api_key_with_a_stale_revoked_cookie_still_authenticates_as_the_key_user(self) -> None:
		staff, cookie, sid = self.staff("stale-cookie-key", ["Agent"])
		cached = cached_session(sid)
		frappe.db.rollback()
		frappe.db.delete("Sessions", {"sid": stored_sid(sid)})  # the revocation of the cookie session only
		frappe.db.commit()
		recache_session(sid, cached)  # re-cached by an in-flight request
		self.assertEqual(self.search(cookie).status, 401)  # the cookie alone is dead
		recache_session(sid, cached)
		corr = self.residue.correlation("stale-key")
		response = self.search({**cookie, **staff.auth, **corr})
		self.assertEqual(response.status, 200, response.body)
		self.assertIsNone(cached_session(sid))

	def test_raw_write_downgrade_is_refused_without_revocation(self) -> None:
		"""D: revocation is not the only safeguard. A role removed by a raw database write (recorded
		residual: no document event, no revocation) is refused on the next covered call."""
		staff, cookie, sid = self.staff("rawdown", ["Agent"])
		self.assertEqual(self.search(cookie).status, 200)
		frappe.db.delete("Has Role", {"parent": staff.user, "role": "Agent"})
		frappe.db.commit()
		frappe.cache.hdel("roles", staff.user)  # a raw write also bypasses the native role cache

		self.assertEqual(frappe.db.count("Sessions", {"sid": stored_sid(sid)}), 1)  # no revocation fired
		corr = self.residue.correlation("rawdown")
		self.assertError(self.search({**cookie, **corr}), 403, "forbidden")
		self.assertOneDenialRow(corr["X-Correlation-ID"], actor=staff.user, reason="role_missing")
		self.assertEqual(self.revocation_rows(staff.user), [])

	def test_revocation_failure_is_logged_sanitized_and_save_succeeds(self) -> None:
		staff, _, sid = self.staff("failure", ["Agent", "Sales User"])
		logger = MagicMock()
		with (
			patch.object(staff_sessions, "_logger", return_value=logger),
			patch.object(staff_sessions, "clear_sessions", side_effect=RuntimeError(f"boom {sid}")),
		):
			self.save_roles(staff.user, ["Agent"])
			frappe.db.commit()  # the after-commit failure never raises out of commit()
		self.assertNotIn("Sales User", user_roles(staff.user))  # the triggering save stands
		self.assertEqual(logger.error.call_count, 1)
		message = logger.error.call_args.args[0]
		self.assertIn("builtins.RuntimeError", message)
		self.assertNotIn(sid, message)
		self.assertNotIn("boom", message)

	def test_a_failing_hook_is_logged_sanitized_and_save_succeeds(self) -> None:
		staff, cookie, _ = self.staff("hook-failure", ["Agent"])
		logger = MagicMock()
		with (
			patch.object(staff_sessions, "_logger", return_value=logger),
			patch.object(staff_sessions, "_before", side_effect=RuntimeError("hook boom")),
		):
			self.save_roles(staff.user, ["Agent", "Sales User"])  # the hook itself fails
			frappe.db.commit()
		self.assertIn("Sales User", user_roles(staff.user))
		self.assertEqual(logger.error.call_count, 1)
		self.assertNotIn("hook boom", logger.error.call_args.args[0])
		self.assertEqual(self.revocation_rows(staff.user), [])
		self.assertEqual(self.search(cookie).status, 200)

	def test_per_request_check_never_raises_and_skips_token_requests(self) -> None:
		staff, cookie, _ = self.staff("check", ["Agent"])
		logger = MagicMock()
		with (
			patch.object(staff_sessions, "_logger", return_value=logger),
			patch.object(staff_sessions, "_drop_revoked_session", side_effect=RuntimeError("x")),
		):
			staff_sessions.before_request()  # logged, not raised
		self.assertEqual(logger.error.call_count, 1)
		staff_sessions.before_request()  # in-process (no request): nothing to do
		self.assertSessionValid(staff, cookie)
		self.assertEqual(http("GET", "/api/method/frappe.ping").status, 200)  # Guest unaffected


class TestRevocationFailsClosed(StaffSessionTestCase):
	"""PR #49 review (Sol, high): a revocation that fails after the triggering commit must not leave the pre-change
	credentials usable or unaudited. The durable marker keeps them refused until the sweep completes the revocation."""

	def _age_marker(self, user: str) -> None:
		frappe.db.rollback()
		frappe.db.sql(
			"UPDATE `tabDefaultValue` SET creation = %s WHERE defkey = %s AND parent = %s",
			(add_to_date(now_datetime(), minutes=-5), staff_sessions.PENDING_KEY, user),
		)
		frappe.db.commit()

	def _fail_revocation(self, staff, patches) -> None:
		"""Change the role set of ``staff`` while the after-commit revocation fails as ``patches`` says."""
		logger = MagicMock()
		with ExitStack() as stack:
			stack.enter_context(patch.object(staff_sessions, "_logger", return_value=logger))
			for target, kwargs in patches:
				stack.enter_context(patch.object(*target, **kwargs))
			self.save_roles(staff.user, ["Agent"])
			frappe.db.commit()  # the failure never raises out of commit()
		self.assertEqual(logger.error.call_count, 1)

	def assertRefusedWhilePending(self, staff, cookie) -> None:
		self.assertTrue(staff_sessions.has_pending_revocation(staff.user))
		# The cookie session row may still exist and the API key may still be set: both are refused anyway.
		self.assertError(self.search(cookie), 401, "session_expired")
		self.assertError(self.search(staff.auth), 401, "unauthenticated")

	def assertCompletedByTheSweep(self, staff) -> None:
		# A young marker is left to the after-commit callback.
		self.assertEqual(staff_sessions.retry_pending(), 0)
		self.assertTrue(staff_sessions.has_pending_revocation(staff.user))
		self._age_marker(staff.user)
		self.assertEqual(staff_sessions.retry_pending(), 1)
		self.assertFalse(staff_sessions.has_pending_revocation(staff.user))
		self.assertEqual(frappe.db.count("Sessions", {"user": staff.user}), 0)
		self.assertFalse(frappe.db.get_value("User", staff.user, "api_key"))
		row = self.revocation_rows(staff.user)
		self.assertEqual([r.outcome for r in row], ["success"], row)
		self.assertTrue(json.loads(row[0].details)["recovered"])

	def test_a_failed_clear_refuses_the_old_credentials_until_the_sweep_revokes_them(self) -> None:
		staff, cookie, _ = self.staff("failclosed", ["Agent", "Sales User"])
		self._fail_revocation(
			staff,
			[
				((staff_sessions, "clear_sessions"), {"side_effect": RuntimeError("clear")}),
				((staff_sessions, "_revoke_api_key"), {"side_effect": RuntimeError("key")}),
			],
		)
		self.assertEqual(frappe.db.count("Sessions", {"user": staff.user}), 1)  # nothing was revoked
		self.assertEqual(self.revocation_rows(staff.user), [])  # and nothing is reported as revoked
		self.assertRefusedWhilePending(staff, cookie)
		self.assertCompletedByTheSweep(staff)

	def test_a_clear_that_makes_no_progress_is_not_reported_as_a_success(self) -> None:
		staff, cookie, _ = self.staff("noprogress", ["Agent", "Sales User"])
		self._fail_revocation(staff, [((staff_sessions, "clear_sessions"), {})])  # returns, deletes nothing
		self.assertEqual(self.revocation_rows(staff.user), [])  # no ``credentials_revoked`` / ``success`` row
		self.assertEqual(frappe.db.count("Sessions", {"user": staff.user}), 1)
		self.assertRefusedWhilePending(staff, cookie)
		self.assertCompletedByTheSweep(staff)

	def test_an_audit_failure_after_the_native_deletes_leaves_a_recoverable_obligation(self) -> None:
		staff, _, _sid = self.staff("auditfail", ["Agent", "Sales User"])
		self._fail_revocation(staff, [((boundary, "log_action"), {"side_effect": RuntimeError("audit")})])
		self.assertEqual(frappe.db.count("Sessions", {"user": staff.user}), 0)  # the native deletes committed
		self.assertEqual(self.revocation_rows(staff.user), [])  # without an audit row ...
		# ... but not without an obligation.
		self.assertTrue(staff_sessions.has_pending_revocation(staff.user))
		self.assertError(self.search(staff.auth), 401, "unauthenticated")
		self.assertCompletedByTheSweep(staff)

	def test_a_pending_revocation_ends_the_approver_session_binding(self) -> None:
		staff, _, sid = self.staff("approver", ["Agent"])
		bound = management.bind_session_hash(sid)
		self.assertTrue(management.approver_session_alive(staff.user, bound))
		with (
			patch.object(staff_sessions, "_logger", return_value=MagicMock()),
			patch.object(staff_sessions, "clear_sessions", side_effect=RuntimeError("clear")),
		):
			self.save_roles(staff.user, ["Agent", "Sales User"])
			frappe.db.commit()
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Sessions", {"user": staff.user}), 1)  # the bound row survives
		self.assertFalse(management.approver_session_alive(staff.user, bound))  # but it is not an approval
