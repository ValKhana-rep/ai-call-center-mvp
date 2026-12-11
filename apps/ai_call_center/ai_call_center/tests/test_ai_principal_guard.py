"""Security guard: an AI principal is never given a staff or manager desk role (runs on a bench, hosted CI shard).

The pure role rules are checked without a bench in ``tests/test_ai_principal_guard.py`` at the repository root.

Users are created here and deleted in ``tearDown``; nothing is left behind for the CI residue check.
"""

from __future__ import annotations

import itertools
import json
from typing import Any
from unittest import mock

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import ai_principal_guard as guard
from ai_call_center.tests.support import http
from ai_call_center.tests.test_boundary import BoundaryTestCase

PREFIX = "ai-principal-guard"


class AIPrincipalGuardCase(FrappeTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.users: list[str] = []

	def tearDown(self) -> None:
		frappe.set_user("Administrator")
		for user in self.users:
			if frappe.db.exists("User", user):
				frappe.delete_doc("User", user, ignore_permissions=True, force=True, delete_permanently=True)
		frappe.db.commit()
		super().tearDown()

	def user(self, roles: list[str]) -> str:
		email = f"{PREFIX}-{frappe.generate_hash(length=10)}@example.test"
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "AIG",
				"send_welcome_email": 0,
				"roles": [{"role": role} for role in roles],
			}
		).insert(ignore_permissions=True)
		self.users.append(doc.name)
		frappe.db.commit()
		return doc.name


class TestAIPrincipalGuard(AIPrincipalGuardCase):
	def test_a_save_that_gives_an_ai_principal_a_desk_role_is_refused(self) -> None:
		for roles in (
			["AI Receptionist", guard.STAFF_ROLE],
			["AI Trusted Runtime", guard.MANAGER_ROLE],
			["AI Automation", guard.MANAGER_ROLE],
		):
			with self.subTest(roles=roles), self.assertRaises(frappe.PermissionError):
				self.user(roles)

	def test_adding_a_desk_role_later_is_refused_and_changes_nothing(self) -> None:
		name = self.user(["AI Receptionist"])
		doc = frappe.get_doc("User", name)
		doc.append("roles", {"role": guard.MANAGER_ROLE})
		with self.assertRaises(frappe.PermissionError):
			doc.save(ignore_permissions=True)
		self.assertEqual({row.role for row in frappe.get_doc("User", name).roles}, {"AI Receptionist"})
		self.assertEqual(frappe.get_doc("User", name).get_blocked_modules(), [])

	def test_an_unrelated_edit_of_an_ai_principal_is_not_refused(self) -> None:
		name = self.user(["AI Receptionist"])
		doc = frappe.get_doc("User", name)
		doc.first_name = "AIGb"
		doc.save(ignore_permissions=True)

	def test_ai_role_table_matches_the_boundary(self) -> None:
		self.assertEqual(guard.ai_principal_roles(), guard.AI_PRINCIPAL_ROLES)

	def test_giving_an_existing_staff_user_an_ai_role_is_refused_and_changes_nothing(self) -> None:
		for desk in sorted(guard.DESK_ROLES):
			with self.subTest(desk=desk):
				name = self.user([desk])
				doc = frappe.get_doc("User", name)
				doc.append("roles", {"role": "AI Receptionist"})
				with self.assertRaises(frappe.PermissionError):
					doc.save(ignore_permissions=True)
				self.assertEqual({row.role for row in frappe.get_doc("User", name).roles}, {desk})


REFUSAL = "An AI principal cannot also hold a staff role"
NATIVE_REFUSAL = "Insufficient Permission Level"
HAS_ROLE_ROUTES = {
	"v1": ("/api/resource/Has Role", "/api/resource/Has Role/{}"),
	"v2": ("/api/v2/document/Has Role", "/api/v2/document/Has Role/{}"),
}


class TestDirectHasRoleWrites(BoundaryTestCase):
	"""Frappe's REST API writes a ``Has Role`` row on its own, without running ``User.validate``: ``POST`` inserts the
	row, ``PUT`` saves the row before it re-saves the user. The ``Has Role`` row hook closes both.

	Who can reach those writes (Frappe v16.65, ``frappe/permissions.py`` ``has_child_permission``): the ``roles`` field
	of ``User`` is permlevel 1 and the standard permlevel-1 rule of ``System Manager`` is ``read`` + ``write`` only, with
	no ``create``. A child row is checked at the permlevel of its parent field, so:

	* ``PUT`` (``write``) is open to a ``System Manager`` and to ``Administrator``;
	* ``POST`` (``create``) is refused natively ("Insufficient Permission Level for User") to every principal except
	  ``Administrator``, who is not subject to permission checks.

	So the ``PUT`` tests run as both principals, the ``POST`` guard tests run as ``Administrator`` (its API key, over
	HTTP), and a separate test pins that a ``System Manager`` is refused natively on ``POST``: the hook is then defence
	in depth for that route (it also covers a principal that is later granted ``create`` at permlevel 1). Rows that a
	``PUT`` changes are seeded in-process, as ``Residue.user`` does for AI + desk fixtures, because the seeding ``POST``
	is not available to a ``System Manager``."""

	def setUp(self) -> None:
		super().setUp()
		self.sysmgr = self.residue.user("hr-admin", ["System Manager"])
		self.principals = {"administrator": self.admin_auth(), "system_manager": self.sysmgr.auth}
		self.ai = self.residue.user("hr-ai", ["AI Receptionist"], keys=False)
		self.agent = self.residue.user("hr-agent", ["Agent"], keys=False)

	def roles(self, user: str) -> set[str]:
		frappe.db.rollback()  # the request committed on another connection
		return set(frappe.get_all("Has Role", filters={"parenttype": "User", "parent": user}, pluck="role"))

	def row(self, user: str, role: str) -> str:
		frappe.db.rollback()
		return frappe.db.get_value("Has Role", {"parenttype": "User", "parent": user, "role": role}, "name")

	def seed(self, user: str, role: str) -> str:
		"""A committed ``Has Role`` row written without document events (the rows go with the user in cleanup)."""
		frappe.get_doc(
			{
				"doctype": "Has Role",
				"parent": user,
				"parenttype": "User",
				"parentfield": "roles",
				"role": role,
			}
		).db_insert()
		frappe.db.commit()
		row = self.row(user, role)
		self.assertTrue(row, "the seeded row was stored")
		return row

	def fresh(self, label: str, role: str) -> str:
		return self.residue.user(label, [role], keys=False).user

	def post(self, version: str, headers: dict[str, str], user: str, role: str) -> Any:
		return http(
			"POST",
			HAS_ROLE_ROUTES[version][0],
			headers=headers,
			json_body={"parent": user, "parenttype": "User", "parentfield": "roles", "role": role},
		)

	def put(self, version: str, headers: dict[str, str], row: str, role: str) -> Any:
		return http("PUT", HAS_ROLE_ROUTES[version][1].format(row), headers=headers, json_body={"role": role})

	def assertRefusedByTheGuard(self, response: Any) -> None:
		self.assertEqual(response.status, 403, response.body)
		self.assertIn(REFUSAL, json.dumps(response.body), response.body)

	def test_a_direct_has_role_insert_giving_an_ai_principal_a_desk_role_is_refused(self) -> None:
		for version, role in itertools.product(HAS_ROLE_ROUTES, sorted(guard.DESK_ROLES)):
			with self.subTest(version=version, role=role):
				self.assertRefusedByTheGuard(
					self.post(version, self.principals["administrator"], self.ai.user, role)
				)
				self.assertEqual(self.roles(self.ai.user), {"AI Receptionist"})

	def test_a_direct_has_role_insert_giving_a_desk_user_an_ai_role_is_refused(self) -> None:
		for version, role in itertools.product(HAS_ROLE_ROUTES, sorted(guard.AI_PRINCIPAL_ROLES)):
			with self.subTest(version=version, role=role):
				self.assertRefusedByTheGuard(
					self.post(version, self.principals["administrator"], self.agent.user, role)
				)
				self.assertEqual(self.roles(self.agent.user), {"Agent"})

	def test_the_has_role_insert_hook_refuses_in_process_as_administrator(self) -> None:
		"""The hook itself, with no HTTP layer: ``Administrator`` passes the native permission check, so only the hook
		can produce the refusal (the same call as ``frappe.new_doc(...).insert()`` in the v1 ``create_doc``)."""
		frappe.set_user("Administrator")
		for user, role in (
			(self.ai.user, "Agent"),
			(self.ai.user, "Agent Manager"),
			(self.agent.user, "AI Receptionist"),
		):
			with self.subTest(user=user, role=role), self.assertRaisesRegex(frappe.PermissionError, REFUSAL):
				frappe.new_doc(
					"Has Role", parent=user, parenttype="User", parentfield="roles", role=role
				).insert()
		self.assertEqual(self.roles(self.ai.user), {"AI Receptionist"})
		self.assertEqual(self.roles(self.agent.user), {"Agent"})

	def test_a_system_manager_cannot_insert_a_has_role_row_natively(self) -> None:
		"""Pins the native block: permlevel-1 ``create`` is not granted to ``System Manager``, so the refusal here is
		Frappe's own (and the guard's message is absent). The hook stays as defence in depth for this route."""
		for version, role in itertools.product(HAS_ROLE_ROUTES, ("Agent", "AI Automation", "Sales User")):
			with self.subTest(version=version, role=role):
				user = self.ai.user if role != "AI Automation" else self.agent.user
				response = self.post(version, self.principals["system_manager"], user, role)
				body = json.dumps(response.body)
				self.assertEqual(response.status, 403, response.body)
				self.assertIn(NATIVE_REFUSAL, body)
				self.assertNotIn(REFUSAL, body)
				self.assertEqual(self.roles(self.ai.user), {"AI Receptionist"})
				self.assertEqual(self.roles(self.agent.user), {"Agent"})

	def test_a_direct_has_role_update_to_a_desk_role_is_refused_and_the_row_is_unchanged(self) -> None:
		for (principal, headers), version in itertools.product(self.principals.items(), HAS_ROLE_ROUTES):
			with self.subTest(principal=principal, version=version):
				ai = self.fresh("hr-ai-put", "AI Receptionist")
				row = self.seed(ai, "Sales User")  # a non-conflicting row, then re-pointed at a desk role
				self.assertRefusedByTheGuard(self.put(version, headers, row, "Agent"))
				self.assertEqual(self.roles(ai), {"AI Receptionist", "Sales User"})
				self.assertEqual(frappe.db.get_value("Has Role", row, "role"), "Sales User")

	def test_a_direct_has_role_update_giving_a_desk_user_an_ai_role_is_refused(self) -> None:
		for (principal, headers), version in itertools.product(self.principals.items(), HAS_ROLE_ROUTES):
			with self.subTest(principal=principal, version=version):
				agent = self.fresh("hr-agent-put", "Agent")
				row = self.seed(agent, "Sales User")
				self.assertRefusedByTheGuard(self.put(version, headers, row, "AI Automation"))
				self.assertEqual(self.roles(agent), {"Agent", "Sales User"})
				self.assertEqual(frappe.db.get_value("Has Role", row, "role"), "Sales User")

	def test_direct_has_role_writes_that_do_not_combine_the_roles_are_accepted(self) -> None:
		"""Positive control: the refusals above come from the guard, not from permissions or the route. ``PUT`` is
		accepted for both principals, ``POST`` for ``Administrator`` (a ``System Manager`` ``POST`` is native-refused)."""
		for (principal, headers), version in itertools.product(self.principals.items(), HAS_ROLE_ROUTES):
			with self.subTest(principal=principal, version=version, route="PUT"):
				ai = self.fresh("hr-ai-ok", "AI Receptionist")
				row = self.seed(ai, "Sales User")
				updated = self.put(version, headers, row, "Stock User")
				self.assertEqual(updated.status, 200, updated.body)
				self.assertEqual(self.roles(ai), {"AI Receptionist", "Stock User"})
		for version in HAS_ROLE_ROUTES:
			with self.subTest(principal="administrator", version=version, route="POST"):
				ai = self.fresh("hr-ai-post", "AI Receptionist")
				created = self.post(version, self.principals["administrator"], ai, "Sales User")
				self.assertEqual(created.status, 200, created.body)
				self.assertEqual(self.roles(ai), {"AI Receptionist", "Sales User"})
				agent = self.fresh("hr-agent-post", "Agent")
				created = self.post(version, self.principals["administrator"], agent, "Stock User")
				self.assertEqual(created.status, 200, created.body)
				self.assertEqual(self.roles(agent), {"Agent", "Stock User"})

	# -- canonical metadata ------------------------------------------------------------------------------------
	#
	# Frappe resolves a user's roles with ``parenttype = 'User' AND parent = <user>`` and MariaDB compares those text
	# columns case-insensitively, so a row whose ``parenttype`` is ``user`` grants roles like ``User``. The hook matches
	# the metadata the same way and writes the canonical form.

	# The database, not Python, decides which spellings are ``User``. Measured on the hosted bench (MariaDB, column
	# collation ``utf8mb4_unicode_ci``): it ignores case, accents, width, a zero-width space and trailing spaces. It does
	# NOT ignore a soft hyphen (see NOT_USER below), and a leading space is significant.
	VARIANTS = (
		"user",
		"USER",
		"User  ",
		"uSeR ",
		"\u00dcser",  # accented
		"Us\u00e9r",
		"\uff35\uff53\uff45\uff52",  # fullwidth
		"U\u200bser",  # zero-width space
	)
	# Spellings the database does NOT equate with ``User``: such a row is not a ``User`` row for Frappe's
	# ``parenttype = 'User'`` predicate, so it grants nothing and the guard has nothing to refuse.
	NOT_USER = ("Us\u00ader",)  # soft hyphen

	def insert_row(self, user: str, role: str, **overrides: Any) -> Any:
		metadata = {"parent": user, "parenttype": "User", "parentfield": "roles", "role": role} | overrides
		row = frappe.new_doc("Has Role", **metadata).insert()
		frappe.db.commit()  # ``roles`` reads committed data (it rolls back first)
		return row

	def test_a_variant_case_parenttype_cannot_grant_a_forbidden_combination(self) -> None:
		frappe.set_user("Administrator")
		for parenttype, (user, role) in itertools.product(
			self.VARIANTS,
			((self.ai.user, "Agent"), (self.ai.user, "Agent Manager"), (self.agent.user, "AI Receptionist")),
		):
			with (
				self.subTest(parenttype=parenttype, user=user, role=role),
				self.assertRaisesRegex(frappe.PermissionError, REFUSAL),
			):
				self.insert_row(user, role, parenttype=parenttype)
		self.assertEqual(self.roles(self.ai.user), {"AI Receptionist"})
		self.assertEqual(self.roles(self.agent.user), {"Agent"})

	def test_the_matcher_classifies_variant_rows_the_way_the_database_does(self) -> None:
		for parenttype in ("User", *self.VARIANTS):
			with self.subTest(parenttype=parenttype):
				self.assertTrue(guard.is_user_role_row({"parenttype": parenttype}))
		for other in ("Role Profile", "Users", "", None, *self.NOT_USER):
			with self.subTest(parenttype=other):
				self.assertFalse(guard.is_user_role_row({"parenttype": other}))
		self.assertEqual(guard.resolve_roles_field("R\u00f4les"), "roles")
		self.assertIsNone(guard.resolve_roles_field("block_modules_x"))

	def drop_row(self, name: str) -> None:
		frappe.db.delete("Has Role", {"name": name})
		frappe.db.commit()

	def test_a_spelling_the_database_does_not_equate_with_user_grants_nothing(self) -> None:
		"""Inverse of the variant test: the database treats these as a different parent type, so Frappe's role query does
		not count the row. The guard rightly does not refuse it, and the row grants no role."""
		frappe.set_user("Administrator")
		for parenttype in self.NOT_USER:
			with self.subTest(parenttype=parenttype):
				user = self.fresh("hr-ai-notuser", "AI Receptionist")
				row = self.insert_row(user, "Agent", parenttype=parenttype)
				self.addCleanup(self.drop_row, row.name)
				counted = frappe.db.sql(
					"SELECT COUNT(*) FROM `tabHas Role` WHERE name = %s AND parenttype = 'User'", (row.name,)
				)[0][0]
				self.assertEqual(counted, 0)  # the predicate Frappe uses does not match the row
				self.assertEqual(self.roles(user), {"AI Receptionist"})

	def test_a_row_for_a_user_that_does_not_exist_is_refused(self) -> None:
		frappe.set_user("Administrator")
		for parenttype in ("User", "\u00dcser"):
			with (
				self.subTest(parenttype=parenttype),
				self.assertRaisesRegex(frappe.PermissionError, "existing user"),
			):
				self.insert_row(
					f"{PREFIX}-ghost-{frappe.generate_hash(length=8)}@example.com",
					"Sales User",
					parenttype=parenttype,
				)

	def test_a_variant_case_parent_user_name_and_parentfield_are_resolved_too(self) -> None:
		frappe.set_user("Administrator")
		with self.assertRaisesRegex(frappe.PermissionError, REFUSAL):
			self.insert_row(self.ai.user.upper(), "Agent", parenttype="user", parentfield="R\u00f4les")
		# a User parent in another table is ambiguous and refused
		with self.assertRaises(frappe.PermissionError):
			self.insert_row(self.ai.user, "Sales User", parentfield="block_modules")
		self.assertEqual(self.roles(self.ai.user), {"AI Receptionist"})

	def test_a_harmless_variant_row_is_stored_in_canonical_form(self) -> None:
		frappe.set_user("Administrator")
		for parenttype in self.VARIANTS:
			with self.subTest(parenttype=parenttype):
				user = self.fresh("hr-ai-canon", "AI Receptionist")
				row = self.insert_row(user.upper(), "Sales User", parenttype=parenttype, parentfield="Roles")
				frappe.db.commit()
				stored = frappe.db.sql(
					"SELECT parenttype, parentfield, parent FROM `tabHas Role` WHERE name = %s", (row.name,)
				)[0]
				self.assertEqual(tuple(stored), ("User", "roles", user))
				self.assertEqual(self.roles(user), {"AI Receptionist", "Sales User"})

	def test_a_role_profile_row_and_an_ordinary_role_row_still_work(self) -> None:
		"""Positive control: rows of other parents are untouched, and an ordinary ``User`` row is accepted."""
		frappe.set_user("Administrator")
		name = f"{PREFIX}-profile-{frappe.generate_hash(length=8)}"
		profile = frappe.get_doc(
			{
				"doctype": "Role Profile",
				"role_profile": name,
				"roles": [{"role": "Sales User"}, {"role": "Agent"}],
			}
		).insert()
		try:
			rows = frappe.get_all("Has Role", filters={"parent": profile.name}, fields=["parenttype", "role"])
			self.assertEqual(
				{(row.parenttype, row.role) for row in rows},
				{("Role Profile", "Sales User"), ("Role Profile", "Agent")},
			)
			user = self.fresh("hr-ai-profile", "AI Receptionist")
			plain = self.insert_row(user, "Stock User")
			self.assertEqual((plain.parenttype, plain.parentfield), ("User", "roles"))
			self.assertEqual(self.roles(user), {"AI Receptionist", "Stock User"})
		finally:
			frappe.delete_doc("Role Profile", profile.name, ignore_permissions=True, force=True)
			frappe.db.commit()

	# -- serialised decisions ----------------------------------------------------------------------------------
	#
	# True concurrency (two database connections racing) cannot be driven from this harness, which runs one
	# connection per test. The race is proven through the two things that make it safe: the order of the lock and the
	# read, and a grant that commits while the writer waits for the lock.

	def watch_db(self) -> list[tuple[str, str]]:
		"""Record ``(kind, user)`` for the user lock and the guard's locking stored-role read, in call order, passing both
		through to the database."""
		calls: list[tuple[str, str]] = []
		get_value, sql = frappe.db.get_value, frappe.db.sql

		def locking_get_value(*args: Any, **kwargs: Any) -> Any:
			if args[:1] == ("User",) and kwargs.get("for_update") and args[2:3] == ("name",):
				calls.append(("lock", args[1]))
			return get_value(*args, **kwargs)

		def reading_sql(query: Any, *args: Any, **kwargs: Any) -> Any:
			# forward the arguments exactly as received: Frappe itself calls ``sql(query)`` (savepoints), and an explicit
			# ``values=None`` would reach the driver as a parameter and break the ``%`` formatting
			values = args[0] if args else kwargs.get("values")
			if "`tabHas Role`" in str(query) and "FOR UPDATE" in str(query) and isinstance(values, tuple | list):
				calls.append(("read", values[0]))
			return sql(query, *args, **kwargs)

		for name, wrapper in (("get_value", locking_get_value), ("sql", reading_sql)):
			patcher = mock.patch.object(frappe.db, name, wrapper)
			patcher.start()
			self.addCleanup(patcher.stop)
		return calls

	def assert_lock_precedes_every_read(self, calls: list[tuple[str, str]], user: str) -> None:
		mine = [call for call in calls if call[1] == user]
		self.assertIn(("lock", user), mine, calls)
		self.assertIn(("read", user), mine, calls)
		self.assertEqual(mine[0], ("lock", user), calls)  # nothing is read before the first lock
		for index, call in enumerate(mine):
			if call == ("read", user):
				self.assertEqual(mine[index - 1], ("lock", user), calls)  # every read directly follows a lock

	def test_the_user_is_locked_before_the_stored_roles_are_read(self) -> None:
		frappe.set_user("Administrator")
		calls = self.watch_db()
		first, second = (
			self.fresh("hr-ai-lock-a", "AI Receptionist"),
			self.fresh("hr-ai-lock-b", "AI Receptionist"),
		)
		calls.clear()
		self.insert_row(first, "Sales User")
		self.insert_row(second, "Stock User")
		# the guard is registered on both ``before_insert`` and ``validate``, so one insert runs lock-then-read twice; the
		# invariant is the order, not the count
		for user in (first, second):
			self.assert_lock_precedes_every_read(calls, user)
		# user B never interleaves inside user A's lock-then-read pairs: the calls form contiguous per-user blocks
		order = [call[1] for call in calls]
		self.assertEqual(order, sorted(order, key=[first, second].index), calls)
		# a User save takes the same lock before it reads the roles; the two users never share a lock
		doc = frappe.get_doc("User", first)
		doc.append("roles", {"role": "Stock User"})
		calls.clear()
		doc.save(ignore_permissions=True)
		mine = [call for call in calls if call[1] == first]
		self.assertEqual(mine[:2], [("lock", first), ("read", first)], calls)
		self.assertFalse([call for call in calls if call[1] == second], calls)

	def compete(self, user: str, role: str) -> None:
		"""Make ``role`` land on ``user`` (committed) while the next writer is acquiring the user lock."""
		get_value = frappe.db.get_value
		landed: list[bool] = []

		def lock_then_land(*args: Any, **kwargs: Any) -> Any:
			result = get_value(*args, **kwargs)
			if args[:1] == ("User",) and kwargs.get("for_update") and args[2:3] == ("name",) and not landed:
				landed.append(True)
				frappe.get_doc(
					{
						"doctype": "Has Role",
						"parent": user,
						"parenttype": "User",
						"parentfield": "roles",
						"role": role,
					}
				).db_insert()
				frappe.db.commit()
			return result

		patcher = mock.patch.object(frappe.db, "get_value", lock_then_land)
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_two_grants_that_are_valid_alone_but_forbidden_together_do_not_both_commit(self) -> None:
		"""Each grant passes against the roles the writer first saw. The competing grant commits while the writer waits
		for the lock; the decision is made after the lock, on a current read, so it sees that grant and refuses."""
		frappe.set_user("Administrator")
		user = self.fresh("hr-race-row", "Sales User")
		self.compete(user, "Agent")
		with self.assertRaisesRegex(frappe.PermissionError, REFUSAL):
			self.insert_row(user, "AI Receptionist")
		# the refusal above is only possible when the guard's locked read saw the competing ``Agent`` grant; whatever
		# the stored set is, the two sides of the forbidden combination are never both stored
		committed = set(frappe.get_all("Has Role", filters={"parenttype": "User", "parent": user}, pluck="role"))
		self.assertNotIn("AI Receptionist", committed)
		self.assertFalse(committed & guard.AI_PRINCIPAL_ROLES and committed & guard.DESK_ROLES)
