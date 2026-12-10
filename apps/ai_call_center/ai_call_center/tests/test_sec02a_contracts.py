"""SEC-02a contracts skeleton: the protected SEC-02 DocTypes, the trusted-runtime principal, the
seed-only ``AI Settings``, the interface stubs and the registered no-op ``doc_events``.

Committing tests (HTTP requests run on their own connections, see tests/support.py); everything a
test commits is removed in cleanup and the CI residue check asserts nothing is left behind.
"""

import hashlib
import hmac
import inspect
import json
import re
import unittest
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import frappe
import frappe.permissions
import frappe.share
from frappe.model import no_value_fields
from frappe.utils import cint
from frappe.utils.password import get_decrypted_password

from ai_call_center import boundary, contact_guard, seeding, sessions, staff_sessions, verification
from ai_call_center.ai_call_center.doctype.ai_settings.ai_settings import CONFIG_FIELDS
from ai_call_center.boundary import ProtectedRecordError, trusted_write
from ai_call_center.tests.sealed import SealedTestCase, is_sealed, sealed
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase

SETTINGS = "AI Settings"
SESSION = "AI Session"
CHALLENGE = "AI Verification Challenge"
NEW_DOCTYPES = (SETTINGS, SESSION, CHALLENGE)
TRUSTED_RUNTIME = "ai-trusted-runtime@example.test"
TRUSTED_ROLE = "AI Trusted Runtime"
# Fields that hold (derived) credential, code or contact material: exactly these, never a raw value.
# "tokens" (plural) is an LLM usage counter (I4 usage_llm_*_tokens), never a credential; credential fields are singular.
SENSITIVE_RE = re.compile(r"token(?!s\b)|code|credential|secret|pepper|password|contact_ref|salt")
SENSITIVE_FIELDS = {
	SETTINGS: {"pepper_secret"},
	SESSION: {"token_hash", "token_salt"},
	CHALLENGE: {"contact_ref_hash", "code_hash", "code_salt"},
}
# Exact-name exemptions: these two AI Session fields are LLM usage counters (I4), not credentials. An exemption
# holds only while the field is numeric, so reusing a name for a text credential still fails the guard.
USAGE_COUNTER_FIELDS = {SESSION: {"usage_llm_input_tokens", "usage_llm_output_tokens"}}
NUMERIC_FIELDTYPES = {"Int", "Float", "Currency"}
# Frappe's native key-name mask (sanitized request/Error Log keys) matches these substrings.
NATIVE_MASK_RE = re.compile(r"token|secret|key|password")
EXPECTED_DOC_EVENTS = {
	"Contact": {
		"validate": ["ai_call_center.contact_guard.validate_contact"],
		"before_rename": ["ai_call_center.contact_guard.before_contact_rename"],
		# SEC-02f: verification follows the Contact.
		"on_update": ["ai_call_center.profile.on_contact_update"],
		"before_save": ["ai_call_center.profile.on_contact_before_save"],
		"after_rename": ["ai_call_center.profile.after_contact_rename"],
		"on_trash": ["ai_call_center.profile.on_contact_trash"],
	},
	# SEC-02c: direct child-row writes of the sensitive Contact tables (+ SEC-02f invalidation).
	**{
		child: {
			"validate": ["ai_call_center.contact_guard.validate_contact_child"],
			"on_update": ["ai_call_center.profile.on_contact_child_change"],
			"on_trash": [
				"ai_call_center.contact_guard.on_contact_child_trash",
				"ai_call_center.profile.on_contact_child_change",
			],
		}
		for child in ("Contact Email", "Contact Phone", "Dynamic Link")
	},
	"User": {
		"on_update": ["ai_call_center.staff_sessions.on_user_change"],
		"on_trash": ["ai_call_center.staff_sessions.on_user_change"],
	},
	"Has Role": {
		"after_insert": ["ai_call_center.staff_sessions.on_has_role_change"],
		"on_update": ["ai_call_center.staff_sessions.on_has_role_change"],  # SEC-02d
		"on_trash": ["ai_call_center.staff_sessions.on_has_role_change"],
	},
	"User Permission": {
		"after_insert": ["ai_call_center.staff_sessions.on_user_permission_change"],
		"on_update": ["ai_call_center.staff_sessions.on_user_permission_change"],
		"on_trash": ["ai_call_center.staff_sessions.on_user_permission_change"],
	},
	"Role": {
		"before_validate": ["ai_call_center.staff_sessions.on_role_change"],  # SEC-02d
		"on_update": ["ai_call_center.staff_sessions.on_role_change"],
	},
	"User Type": {"on_update": ["ai_call_center.staff_sessions.on_user_type_change"]},
	# BOOK-03 booking tools (booking_guard)
	"Appointment": {
		"validate": ["ai_call_center.booking_guard.appointment_validate"],
		"on_trash": ["ai_call_center.booking_guard.appointment_on_trash"],
		"before_rename": ["ai_call_center.booking_guard.appointment_before_rename"],
	},
	"Email Queue": {"before_insert": ["ai_call_center.booking_guard.refuse_outbound_for_ai"]},
}


def _seed_settings() -> dict:
	path = seeding.SEED_DIR / "07_ai_settings.json"
	(record,) = json.loads(path.read_text(encoding="utf-8"))
	return {k: v for k, v in record.items() if k not in ("doctype", "name")}


# --- secret-safe test output --------------------------------------------------------------------------
# The Frappe test runner prints the local variables of EVERY frame of a failing test's traceback
# (frappe/testing/result.py:67 sets tb_locals; the stdlib formats with capture_locals, following chained
# exceptions), helper and framework frames included (e.g. frappe/utils/password.py while it encrypts or
# decrypts the pepper). One boundary covers this whole module (tests/sealed.py): every test class below
# derives from SealedTestCase, so every test method, setUp/tearDown, setUpClass/tearDownClass and every
# addCleanup/addClassCleanup callback runs sealed - a failure raised there reaches the runner only as a
# SealedFailure naming the exception type and its file:line:function locations; the original exception,
# its chain and its frames are cleared and dropped inside the boundary (proved without Frappe by
# tests/test_sealed_boundary.py at the repository root). Limits (tests/sealed.py docstring): subTest
# blocks are not covered, nor cleanup callables whose repr or bound arguments carry a secret (e.g. a
# functools.partial; pass cleanup arguments to addCleanup instead), and skipTest() is reported as a
# sealed failure. This module uses none of these forms (checked by reading, not by a test). `test_every_test_class_here_is_sealed` checks
# the wiring at runtime. The helpers below additionally reduce secret-bearing values (a boolean, a digest
# or a redacted copy) inside a nested boundary, so the assertions compare only safe values.


def _reduce[T](read: Callable[[], Any], reduce: Callable[[Any], T]) -> T:
	"""``reduce(read())`` inside its own sealed region: the raw value exists only in sealed frames."""
	return sealed(lambda: reduce(read()))


def _pepper() -> str:
	"""The decrypted pepper: only ever passed as ``read`` to :func:`_reduce`."""
	return get_decrypted_password(SETTINGS, SETTINGS, "pepper_secret", raise_exception=False) or ""


def _pepper_digest() -> str:
	return _reduce(_pepper, lambda raw: hashlib.sha256(raw.encode()).hexdigest())


def _pepper_is_64_hex() -> bool:
	return _reduce(_pepper, lambda raw: re.fullmatch(r"[0-9a-f]{64}", raw) is not None)


def _as_json(value: Any) -> str:
	return json.dumps(value, default=str, sort_keys=True)


def _redact(value: Any) -> Any:
	"""A JSON copy of ``value`` with every occurrence of the stored pepper replaced by ``<pepper>``."""
	return _reduce(
		_pepper,
		lambda secret: json.loads(_as_json(value).replace(secret, "<pepper>") if secret else _as_json(value)),
	)


def _leaks_pepper(read: Callable[[], Any]) -> bool:
	"""Whether the value ``read()`` returns, rendered as JSON, contains the stored pepper."""
	return _reduce(
		read, lambda raw: _reduce(_pepper, lambda secret: bool(secret) and secret in _as_json(raw))
	)


def _server_get_password_matches() -> bool:
	"""Server-side ``Document.get_password`` (app code path) still returns the stored pepper."""
	frappe.clear_document_cache(SETTINGS, SETTINGS)
	return _reduce(
		lambda: frappe.get_single(SETTINGS).get_password("pepper_secret"),
		lambda value: _reduce(_pepper, lambda secret: hmac.compare_digest(value, secret)),
	)


def _stored_field_is_masked() -> bool:
	"""Whether the stored ``pepper_secret`` field (``tabSingles``) holds Frappe's ``*`` placeholder only."""
	return _reduce(
		lambda: frappe.db.get_single_value(SETTINGS, "pepper_secret") or "",
		lambda raw: bool(raw) and set(raw) == {"*"},
	)


def _probe(method: str, path: str, headers: dict, kwargs: dict) -> tuple[int, Any, bool]:
	"""HTTP status, redacted body and whether the response (body or headers) contains the pepper; the
	response itself never reaches the calling test frame."""
	return _reduce(
		lambda: http(method, path, headers=headers, **kwargs),
		lambda response: (
			response.status,
			_redact(response.body),
			_leaks_pepper(lambda: [response.body, response.headers]),
		),
	)


def _audit_query(correlation_id: str) -> list:
	"""As ``Residue.audit_by_correlation`` (tests/support.py)."""
	frappe.db.rollback()
	return frappe.get_all("AI Action Log", filters={"correlation_id": correlation_id}, fields=["*"])


def _audit_rows(correlation_id: str) -> tuple[list, bool]:
	"""The correlation's ``AI Action Log`` rows, redacted, and whether any raw row contained the pepper."""
	return _reduce(
		lambda: _audit_query(correlation_id),
		lambda rows: ([frappe._dict(row) for row in _redact(rows)], _leaks_pepper(lambda: rows)),
	)


def _redacted_settings(raw: dict) -> dict:
	"""Settings values without the stored ``pepper_secret`` field, every other value redacted."""
	return _redact({k: v for k, v in raw.items() if k != "pepper_secret"})


def _settings_snapshot() -> dict:
	"""Redacted stored values with the pepper replaced by its sha256 digest, so a failing equality
	assertion can never print the secret itself."""
	frappe.clear_document_cache(SETTINGS, SETTINGS)
	values = _reduce(lambda: frappe.get_single(SETTINGS).as_dict(), _redacted_settings)
	values["pepper_sha256"] = _pepper_digest()
	return values


def _settings_payload(**changes: Any) -> dict:
	"""A Desk ``savedocs`` payload for ``AI Settings``: redacted stored values, the Password field as
	Frappe's ``*`` placeholder (never the stored field), plus ``changes``."""
	frappe.clear_document_cache(SETTINGS, SETTINGS)
	values = _reduce(lambda: frappe.get_single(SETTINGS).as_dict(), _redacted_settings)
	return {**values, "pepper_secret": "*" * 64, **changes}


class _PepperAside:
	"""Moves the stored ``__Auth`` pepper row aside and back with SQL only, so the (encrypted) value never
	enters Python: ``hide()`` renames its fieldname; ``restore()`` drops any pepper stored meanwhile and
	renames the original back. Both act in the caller's transaction (``__Auth`` is InnoDB)."""

	FIELD = "pepper_secret"
	ASIDE = "pepper_secret__sec02a_test_aside"
	WHERE = "doctype = %s AND name = %s AND fieldname = %s"

	@classmethod
	def hide(cls) -> None:
		frappe.db.sql(
			f"UPDATE `__Auth` SET fieldname = %s WHERE {cls.WHERE}",
			(cls.ASIDE, SETTINGS, SETTINGS, cls.FIELD),
		)

	@classmethod
	def restore(cls) -> None:
		if not frappe.db.exists("__Auth", {"doctype": SETTINGS, "name": SETTINGS, "fieldname": cls.ASIDE}):
			return
		frappe.db.sql(f"DELETE FROM `__Auth` WHERE {cls.WHERE}", (SETTINGS, SETTINGS, cls.FIELD))
		frappe.db.sql(
			f"UPDATE `__Auth` SET fieldname = %s WHERE {cls.WHERE}",
			(cls.FIELD, SETTINGS, SETTINGS, cls.ASIDE),
		)


class SealedBoundaryTestCase(SealedTestCase, BoundaryTestCase):
	"""Every test class of this module derives from this: all of it runs inside the sealing boundary."""


class TestSeedAndSchema(SealedBoundaryTestCase):
	def test_every_test_class_here_is_sealed(self) -> None:
		"""Every test class in this module and its runner entry points (test methods, lifecycle methods,
		cleanup callbacks) are sealed. Wiring only: it does not check for subTest or partial cleanups."""
		classes = [
			value
			for value in globals().values()
			if isinstance(value, type)
			and issubclass(value, unittest.TestCase)
			and value.__module__ == __name__
			and any(name.startswith("test") for name in dir(value))
		]
		self.assertEqual(
			{cls.__name__ for cls in classes},
			{"TestSeedAndSchema", "TestProtectedContracts", "TestNoOpDocEvents"},
		)
		for cls in classes:
			self.assertTrue(issubclass(cls, SealedTestCase), cls.__name__)
			for name in dir(cls):  # callables only, as unittest's loader collects test methods
				if (name.startswith("test") or name in ("setUp", "tearDown")) and callable(
					getattr(cls, name)
				):
					self.assertTrue(is_sealed(getattr(cls, name)), (cls.__name__, name))
			for name in ("setUpClass", "tearDownClass"):
				self.assertTrue(is_sealed(getattr(cls, name).__func__), (cls.__name__, name))
		count = len(self._cleanups)
		self.addCleanup(lambda: None)
		self.assertEqual(len(self._cleanups), count + 1)
		self.assertTrue(is_sealed(self._cleanups[-1][0]))  # cleanup callbacks are sealed too
		self._cleanups.pop()

	def test_doctypes_role_user_and_settings_are_installed(self) -> None:
		for doctype in NEW_DOCTYPES:
			self.assertTrue(frappe.db.exists("DocType", doctype), doctype)
			self.assertIn(doctype, boundary.PROTECTED_DOCTYPES)
		self.assertTrue(frappe.get_meta(SETTINGS).issingle)
		self.assertIn("AI Confirmation", boundary.PROTECTED_DOCTYPES)  # S4: BOOK-03
		# Exact value after KB-TKT (SEC-02c registered Contact, BOOK-03 registers Appointment, KB-TKT registers
		# HD Article and HD Ticket; updated together with the constant).
		self.assertEqual(
			boundary.NATIVE_AUDITED_DOCTYPES, frozenset({"Contact", "Appointment", "HD Article", "HD Ticket"})
		)
		self.assertTrue(boundary.NATIVE_AUDITED_DOCTYPES.isdisjoint(boundary.PROTECTED_DOCTYPES))
		# Every role the field guards protect is also stopped by the request gate (a subset: the gate set may grow).
		self.assertLessEqual(contact_guard.AI_ROLES, boundary.AI_ROLE_HOLDER_ROLES)

		role = frappe.get_doc("Role", TRUSTED_ROLE)
		self.assertEqual((role.desk_access, role.disabled), (0, 0))
		user = frappe.get_doc("User", TRUSTED_RUNTIME)
		self.assertEqual((user.enabled, user.user_type), (1, "Website User"))
		roles = frappe.get_all(
			"Has Role", filters={"parent": TRUSTED_RUNTIME, "parenttype": "User"}, pluck="role"
		)
		self.assertEqual(roles, [TRUSTED_ROLE])  # exactly one role, distinct from the receptionist
		self.assertFalse(frappe.db.get_value("User", TRUSTED_RUNTIME, "api_key"))
		self.assertFalse(
			frappe.db.exists(
				"__Auth", {"doctype": "User", "name": TRUSTED_RUNTIME, "fieldname": "api_secret"}
			)
		)

		settings = _settings_snapshot()
		for field, value in _seed_settings().items():
			self.assertEqual(settings[field], value, field)
		self.assertEqual(settings["business"], "Demo Clinic")
		self.assertEqual(settings["policy_version"], boundary.POLICY_VERSION)
		# Per-site, generated: 64 lowercase hex characters (boolean check, the value is never rendered).
		self.assertTrue(_pepper_is_64_hex(), "pepper is not 64 hex chars")
		self.assertNotIn("pepper_secret", _seed_settings())  # never committed

	def test_reseed_changes_nothing_and_keeps_edited_values(self) -> None:
		"""after_install / after_migrate (seeding.seed) is insert-if-missing for the new records."""
		before = _settings_snapshot()
		user_before = frappe.db.get_value("User", TRUSTED_RUNTIME, ["creation", "modified"])
		role_before = frappe.db.get_value("Role", TRUSTED_ROLE, ["creation", "modified"])

		seeding.seed()
		self.assertEqual(_settings_snapshot(), before)
		self.assertEqual(frappe.db.get_value("User", TRUSTED_RUNTIME, ["creation", "modified"]), user_before)
		self.assertEqual(frappe.db.get_value("Role", TRUSTED_ROLE, ["creation", "modified"]), role_before)

		def restore() -> None:
			frappe.db.rollback()
			with trusted_write():
				doc = frappe.get_single(SETTINGS)
				doc.challenge_lock_minutes = before["challenge_lock_minutes"]
				doc.save(ignore_permissions=True)
			frappe.db.commit()

		self.addCleanup(restore)
		with trusted_write():
			doc = frappe.get_single(SETTINGS)
			doc.challenge_lock_minutes = 21
			doc.save(ignore_permissions=True)
		frappe.db.commit()
		seeding.seed()
		after = _settings_snapshot()
		self.assertEqual(after["challenge_lock_minutes"], 21)  # an edited value is never overwritten
		self.assertEqual(after["pepper_sha256"], before["pepper_sha256"])  # pepper never regenerated

		# Restored / partially initialised site: the Single has no stored values (empty `business`
		# marker) but the pepper is still in Frappe's password store. The re-seed fills the seed values
		# and keeps that pepper (neither replaced nor cleared).
		digest = _pepper_digest()
		frappe.db.rollback()
		frappe.db.sql("DELETE FROM `tabSingles` WHERE doctype = %s", (SETTINGS,))
		frappe.db.commit()
		frappe.db.value_cache.pop(SETTINGS, None)
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		self.assertFalse(frappe.db.get_single_value(SETTINGS, "business"))
		self.assertTrue(seeding.pepper_is_stored())
		seeding.seed()
		partial = _settings_snapshot()
		self.assertEqual(partial["business"], "Demo Clinic")
		self.assertEqual(partial["challenge_lock_minutes"], _seed_settings()["challenge_lock_minutes"])
		self.assertEqual(_pepper_digest(), digest, "stored pepper was replaced or cleared")
		# Masked field restored, so later saves keep the pepper (checked as a boolean only).
		self.assertTrue(_stored_field_is_masked(), "stored pepper_secret field is not the * placeholder")

	def test_reseed_adds_only_a_missing_pepper_on_a_configured_site(self) -> None:
		"""A configured site (``business`` set, a staff-edited value) whose pepper is missing from
		``__Auth`` gets a new pepper on re-seed, generated inside ``trusted_write()``; every other setting
		stays unchanged. The hidden pepper row is moved aside and back with SQL only (never read)."""
		frappe.db.rollback()
		original_digest = _pepper_digest()
		lock_before = cint(frappe.db.get_single_value(SETTINGS, "challenge_lock_minutes"))

		def restore() -> None:
			frappe.db.rollback()
			_PepperAside.restore()  # the original pepper back; the generated one dropped
			with trusted_write():
				doc = frappe.get_single(SETTINGS)
				doc.challenge_lock_minutes = lock_before
				doc.pepper_secret = "*" * 64  # placeholder: keeps the restored pepper untouched
				doc.save(ignore_permissions=True)
			frappe.db.commit()
			frappe.clear_document_cache(SETTINGS, SETTINGS)
			# The original pepper is back (digests only; this callback is sealed like the test).
			self.assertEqual(_pepper_digest(), original_digest, "original pepper not restored")
			self.assertTrue(_stored_field_is_masked(), "stored pepper_secret field is not the * placeholder")

		self.addCleanup(restore)
		with trusted_write():
			doc = frappe.get_single(SETTINGS)
			doc.challenge_lock_minutes = lock_before + 7  # a staff-edited value
			doc.save(ignore_permissions=True)
		_PepperAside.hide()
		frappe.db.commit()
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		self.assertFalse(seeding.pepper_is_stored())
		edited = _settings_snapshot()
		self.assertEqual(edited["business"], "Demo Clinic")  # configured: the seed values stay as they are
		self.assertEqual(edited["challenge_lock_minutes"], lock_before + 7)

		trusted_at_generation: list[bool] = []
		generate = seeding.generate_pepper

		def recording_generator() -> str:
			# Records only whether trusted_write() is active; the value is returned, never held.
			trusted_at_generation.append(cint(frappe.flags.get("ai_trusted_write")) > 0)
			return generate()

		with patch.object(seeding, "generate_pepper", recording_generator):
			seeding.seed()
		self.assertEqual(trusted_at_generation, [True])  # generated once, inside trusted_write()
		self.assertTrue(seeding.pepper_is_stored())
		self.assertTrue(_pepper_is_64_hex(), "generated pepper is not 64 hex chars")
		self.assertNotEqual(_pepper_digest(), original_digest)  # a new pepper, not the hidden one
		self.assertTrue(_stored_field_is_masked(), "stored pepper_secret field is not the * placeholder")
		after = _settings_snapshot()
		ignored = ("modified", "pepper_sha256")  # the save's timestamp and the new pepper's digest
		self.assertEqual(
			{k: v for k, v in after.items() if k not in ignored},
			{k: v for k, v in edited.items() if k not in ignored},
		)

	def test_no_field_stores_a_raw_credential_or_code(self) -> None:
		for doctype in NEW_DOCTYPES:
			fields = {
				df.fieldname: df.fieldtype
				for df in frappe.get_meta(doctype).fields
				if df.fieldtype not in no_value_fields  # layout fields store nothing
			}
			counters = USAGE_COUNTER_FIELDS.get(doctype, set())
			for name in counters:
				self.assertIn(fields.get(name), NUMERIC_FIELDTYPES, (doctype, name))
			sensitive = {
				name
				for name in fields
				if SENSITIVE_RE.search(name) and not (name in counters and fields[name] in NUMERIC_FIELDTYPES)
			}
			self.assertEqual(sensitive, SENSITIVE_FIELDS[doctype], doctype)
			for name in sensitive:
				if fields[name] == "Password":
					self.assertRegex(name, NATIVE_MASK_RE)
				else:  # derived values only: a hash or its salt, never the credential/code itself
					self.assertRegex(name, r"_(hash|salt)\Z", (doctype, name))
			self.assertEqual(
				[n for n, t in fields.items() if t == "Password"],
				["pepper_secret"] if doctype == SETTINGS else [],
			)
		self.assertRegex("pepper_secret", NATIVE_MASK_RE)
		for name in ("token_hash", "token_salt"):
			self.assertRegex(name, NATIVE_MASK_RE)

	def test_stub_interfaces_are_unrouted_and_mask_secret_parameters(self) -> None:
		# Every SEC-02a stub is implemented by now (sessions SEC-02b, staff sessions SEC-02d, verification SEC-02e);
		# no stub remains.
		stubs: tuple[tuple[Any, tuple[str, ...]], ...] = ()
		# staff_sessions.revoke_user_sessions is implemented by SEC-02d (unrouted, not whitelisted)
		self.assertNotIn(staff_sessions.revoke_user_sessions, frappe.whitelisted)
		whitelisted = {f"{fn.__module__}.{fn.__name__}" for fn in frappe.whitelisted}
		for module, names in stubs:
			for name in names:
				fn = getattr(module, name)
				self.assertNotIn(f"{module.__name__}.{name}", whitelisted)
				self.assertNotIn(fn, boundary.REGISTRY)
				args = [None] * len(
					[
						p
						for p in inspect.signature(fn).parameters.values()
						if p.kind == p.POSITIONAL_OR_KEYWORD
					]
				)
				kwargs = {
					p.name: None
					for p in inspect.signature(fn).parameters.values()
					if p.kind == p.KEYWORD_ONLY
				}
				with self.assertRaises(NotImplementedError):
					fn(*args, **kwargs)
		self.assertIn("session_token", inspect.signature(sessions.resolve_session).parameters)
		self.assertIn("verification_token", inspect.signature(verification.check_attempt).parameters)
		for param in ("session_token", "verification_token"):
			self.assertRegex(param, NATIVE_MASK_RE)


class TestProtectedContracts(SealedBoundaryTestCase):
	"""R2/R3 (P9) for the new protected DocTypes: refused for System Manager and Administrator on
	native REST, Desk save and the bulk client API, one durable denial row each; nothing written."""

	def setUp(self) -> None:
		super().setUp()
		self.marker = unique("sec02a")
		with trusted_write():
			self.session = (
				frappe.get_doc({"doctype": SESSION, "service_user": self.marker, "channel": "test"})
				.insert(ignore_permissions=True)
				.name
			)
			self.challenge = (
				frappe.get_doc({"doctype": CHALLENGE, "session": self.session, "code_hash": self.marker})
				.insert(ignore_permissions=True)
				.name
			)
		frappe.db.commit()
		self.settings_before = _settings_snapshot()
		self.addCleanup(self._remove_rows)

	def _remove_rows(self) -> None:
		frappe.db.rollback()
		frappe.db.sql(
			"DELETE FROM `tabAI Verification Challenge` WHERE session LIKE %s", (f"{self.session}%",)
		)
		frappe.db.sql(
			"DELETE FROM `tabAI Verification Challenge` WHERE code_hash LIKE %s OR session LIKE %s",
			(f"{self.marker}%", f"{self.marker}%"),
		)
		frappe.db.sql("DELETE FROM `tabAI Session` WHERE service_user LIKE %s", (f"{self.marker}%",))
		frappe.db.commit()

	def _denied(self, auth, method, path, *, target, name=None, actor, status=403, **kwargs):
		corr = self.residue.correlation("sec02a")
		got, body, leaked = _probe(method, path, {**auth, **corr}, kwargs)  # redacted body only
		self.assertFalse(leaked, (method, path, "pepper in the response"))
		self.assertEqual(got, status, (method, path, body))
		row = self._one_denial_row(corr["X-Correlation-ID"], actor=actor, outcome="denied")
		self.assertEqual(row.target_doctype, target, (method, path, row))
		if name:
			self.assertEqual(row.target_name, name, (method, path, row))
		return row

	def _one_denial_row(self, correlation_id: str, **expected) -> frappe._dict:
		"""As ``BoundaryTestCase.assertOneDenialRow``, but on redacted rows (checked for the pepper first)."""
		rows, leaked = _audit_rows(correlation_id)
		self.assertFalse(leaked, "pepper in an audit row")
		self.assertEqual(len(rows), 1, rows)
		for key, value in expected.items():
			self.assertEqual(rows[0][key], value, (key, rows[0]))
		self.assertEqual(rows[0].policy_version, boundary.POLICY_VERSION)
		self.assertTrue(rows[0].timestamp)
		return rows[0]

	def _savedocs(self, doc: dict) -> dict:
		return {"data": {"doc": frappe.as_json(doc), "action": "Save"}}

	def _cases(self) -> list[tuple]:
		marker, session, challenge = self.marker, self.session, self.challenge
		existing = frappe.get_doc(CHALLENGE, challenge).as_dict()
		existing["outcome"] = "verified"
		settings = _settings_payload(challenge_lock_minutes=99)  # never the stored Password field
		return [
			("POST", f"/api/resource/{SESSION}", {"json_body": {"service_user": marker}}, SESSION, None),
			(
				"PUT",
				f"/api/resource/{SESSION}/{session}",
				{"json_body": {"state": "ended"}},
				SESSION,
				session,
			),
			("DELETE", f"/api/resource/{SESSION}/{session}", {}, SESSION, session),
			("POST", f"/api/v2/document/{CHALLENGE}", {"json_body": {"session": marker}}, CHALLENGE, None),
			(
				"PUT",
				f"/api/resource/{CHALLENGE}/{challenge}",
				{"json_body": {"failed_attempts": 0, "outcome": "verified"}},
				CHALLENGE,
				challenge,
			),
			("DELETE", f"/api/resource/{CHALLENGE}/{challenge}", {}, CHALLENGE, challenge),
			(
				"PUT",
				f"/api/resource/{SETTINGS}/{SETTINGS}",
				{"json_body": {"challenge_lock_minutes": 99}},
				SETTINGS,
				SETTINGS,
			),
			(  # Desk save: new record, existing record, Single
				"POST",
				"/api/method/frappe.desk.form.save.savedocs",
				self._savedocs({"doctype": SESSION, "service_user": marker}),
				SESSION,
				None,
			),
			("POST", "/api/method/frappe.desk.form.save.savedocs", self._savedocs(existing), CHALLENGE, None),
			("POST", "/api/method/frappe.desk.form.save.savedocs", self._savedocs(settings), SETTINGS, None),
			(
				"POST",
				"/api/method/frappe.client.insert_many",
				{"data": {"docs": frappe.as_json([{"doctype": CHALLENGE, "session": marker}])}},
				CHALLENGE,
				None,
			),
		]

	def _assert_nothing_written(self) -> None:
		frappe.db.rollback()
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		self.assertEqual(frappe.db.get_value(SESSION, self.session, "state"), "anonymous")
		self.assertEqual(
			frappe.db.get_value(CHALLENGE, self.challenge, ["outcome", "failed_attempts"]), ("pending", 0)
		)
		self.assertEqual(frappe.db.count(SESSION, {"service_user": ["like", f"{self.marker}%"]}), 1)
		self.assertEqual(frappe.db.count(CHALLENGE, {"session": ["like", f"{self.marker}%"]}), 0)
		self.assertEqual(_settings_snapshot(), self.settings_before)

	def _bulk_update(self, auth, actor) -> None:
		self._denied(
			auth,
			"POST",
			"/api/method/frappe.client.bulk_update",
			status=200,  # bulk_update swallows the refusal into a 200 body: still refused, still audited
			target=SESSION,
			name=self.session,
			actor=actor,
			data={"docs": frappe.as_json([{"doctype": SESSION, "docname": self.session, "state": "ended"}])},
		)

	def test_administrator_is_refused_and_audited(self) -> None:
		admin = self.admin_auth()
		for method, path, kwargs, target, name in self._cases():
			row = self._denied(admin, method, path, target=target, name=name, actor="Administrator", **kwargs)
			self.assertEqual(row.result_code, "protected_record", (method, path))
		self._bulk_update(admin, "Administrator")
		self._assert_nothing_written()

	def test_system_manager_is_refused_and_audited(self) -> None:
		manager = self.residue.user("sysmgr", ["System Manager"])
		for method, path, kwargs, target, name in self._cases():
			self._denied(manager.auth, method, path, target=target, name=name, actor=manager.user, **kwargs)
		self._bulk_update(manager.auth, manager.user)
		self._assert_nothing_written()

	def test_trusted_write_succeeds_and_untrusted_in_process_write_is_refused(self) -> None:
		doc = frappe.get_doc(SESSION, self.session)
		doc.state = "ended"
		with self.assertRaises(ProtectedRecordError):
			doc.save(ignore_permissions=True)  # Administrator, in process, outside trusted_write
		frappe.local.ai_protected_denial = None
		# The installer exemption (init_singles, frappe.flags.in_install) does not apply otherwise.
		self.assertFalse(frappe.flags.in_install)
		fresh = frappe.new_doc(SETTINGS)
		fresh.flags.ignore_validate = fresh.flags.ignore_mandatory = True
		with self.assertRaises(ProtectedRecordError):
			fresh.save()
		frappe.local.ai_protected_denial = None
		frappe.db.rollback()

		with trusted_write():
			doc = frappe.get_doc(SESSION, self.session)
			doc.state = "verified"
			doc.save(ignore_permissions=True)
			frappe.get_doc(CHALLENGE, self.challenge).delete(ignore_permissions=True)
			settings = frappe.get_single(SETTINGS)
			settings.challenge_lock_minutes = 16
			settings.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value(SESSION, self.session, "state"), "verified")
		self.assertFalse(frappe.db.exists(CHALLENGE, self.challenge))
		self.assertEqual(frappe.db.get_single_value(SETTINGS, "challenge_lock_minutes"), 16)
		frappe.db.rollback()  # nothing committed
		self.assertEqual(_settings_snapshot(), self.settings_before)

	def test_installer_exemption_refused_on_populated_settings(self) -> None:
		"""The installer exemption (``AISettings._is_framework_install_of_empty_single``) mirrors
		``installer.init_singles`` (and ``AI Automation Settings``). Its predicate has eight conditions and
		every one is isolated: each case below is refused, and differs from the final control (the
		installer's allowed write, exempt) in exactly one condition - ``is_new()``,
		``frappe.flags.in_install``, ``ignore_validate``, ``ignore_mandatory``, each ``CONFIG_FIELDS``
		member (``business``, ``policy_version``, ``pepper_secret``) empty, every Int at its schema
		default, no stored ``tabSingles`` values, no stored pepper. Removing any single condition from the
		predicate defeats exactly its case's ``ProtectedRecordError`` expectation: the case saves instead,
		except that with ``ignore_mandatory`` removed it surfaces Frappe's mandatory-field error; removing the
		whole ``CONFIG_FIELDS`` clause affects all three member cases. Everything happens in one
		transaction that is rolled back (``__Auth`` is InnoDB); the whole test runs sealed."""

		def installer_save(*, ignore_validate: bool = True, ignore_mandatory: bool = True, **values) -> None:
			# Exactly what frappe/installer.py init_singles() does for a Single without stored values.
			doc = frappe.new_doc(SETTINGS)
			doc.update(values)
			doc.flags.ignore_mandatory = ignore_mandatory
			doc.flags.ignore_validate = ignore_validate
			doc.save()

		def assert_refused(save: Callable[[], None]) -> None:
			# record_denial is first-writer-wins: start clean so a denial left by an earlier test in the same
			# process cannot mask this one (before_request does not run for in-process calls).
			frappe.local.ai_protected_denial = None
			with self.assertRaises(ProtectedRecordError):
				save()
			denial = frappe.local.ai_protected_denial
			self.assertEqual((denial["doctype"], denial["result_code"]), (SETTINGS, "protected_record"))
			frappe.local.ai_protected_denial = None

		def refused(**values) -> None:
			assert_refused(lambda: installer_save(**values))

		def assert_eligible_state() -> None:
			self.assertFalse(seeding.pepper_is_stored())
			self.assertFalse(frappe.db.get_singles_dict(SETTINGS))

		frappe.db.rollback()
		self.assertFalse(frappe.flags.in_install)
		self.assertTrue(frappe.db.get_singles_dict(SETTINGS))  # populated by install + seed
		previous = frappe.flags.in_install
		try:
			frappe.flags.in_install = "ai_call_center"
			refused()  # populated Single
			refused(business="Other Clinic")
			# No stored tabSingles values: persisted values, NO stored pepper, defaults-only document.
			_PepperAside.hide()
			self.assertFalse(seeding.pepper_is_stored())
			self.assertTrue(frappe.db.get_singles_dict(SETTINGS))
			refused()
			_PepperAside.restore()
			# No stored pepper: no tabSingles values, the pepper stored, defaults-only document.
			frappe.db.sql("DELETE FROM `tabSingles` WHERE doctype = %s", (SETTINGS,))
			frappe.db.value_cache.pop(SETTINGS, None)
			self.assertFalse(frappe.db.get_singles_dict(SETTINGS))
			self.assertTrue(seeding.pepper_is_stored())
			refused()
			refused(session_idle_minutes=99)
			# The fully eligible state (no stored values, no stored pepper): each case below removes one
			# remaining condition from the control at the end.
			_PepperAside.hide()
			assert_eligible_state()
			refused(business="Other Clinic")  # CONFIG_FIELDS: business
			refused(policy_version="sec02a-test")  # CONFIG_FIELDS: policy_version
			refused(pepper_secret="sec02a-synthetic-not-a-pepper")  # CONFIG_FIELDS: pepper_secret
			refused(session_idle_minutes=99)  # one Int off its schema default
			# before_validate runs before ignore_validate is honoured (frappe/model/document.py:1673-1677)
			# and before the mandatory check (:724-725), so both refusals come from the guard.
			refused(ignore_validate=False)
			refused(ignore_mandatory=False)
			frappe.flags.in_install = None  # not inside install_app
			refused()
			frappe.flags.in_install = "ai_call_center"
			# is_new(): Frappe loads a Single without stored values as a defaults-only document that is
			# NOT new (document.py load_from_db, :497-502); the installer's save of it is refused.
			frappe.clear_document_cache(SETTINGS, SETTINGS)
			existing = frappe.get_doc(SETTINGS, SETTINGS)
			existing.flags.ignore_mandatory = existing.flags.ignore_validate = True
			self.assertFalse(existing.is_new())
			self.assertFalse(any(existing.get(field) for field in CONFIG_FIELDS))
			for df in existing.meta.fields:
				if df.fieldtype == "Int":
					self.assertEqual(cint(existing.get(df.fieldname)), cint(df.default), df.fieldname)
			self.assertFalse(existing._is_framework_install_of_empty_single())
			with patch.object(existing, "is_new", return_value=True):  # is_new() is the only difference
				self.assertTrue(existing._is_framework_install_of_empty_single())
			assert_refused(existing.save)
			assert_eligible_state()  # nothing above was written
			# Control: the same state with a new, defaults-only document is the installer's allowed write.
			installer_save()
			self.assertIsNone(getattr(frappe.local, "ai_protected_denial", None))
		finally:
			frappe.flags.in_install = previous
			frappe.local.ai_protected_denial = None
			frappe.db.rollback()  # restores tabSingles and the __Auth pepper row
			frappe.db.value_cache.pop(SETTINGS, None)
			frappe.clear_document_cache(SETTINGS, SETTINGS)
		self.assertEqual(_settings_snapshot(), self.settings_before)

	def test_get_password_rpc_refused_for_system_manager_and_administrator(self) -> None:
		"""``frappe.client.get_password`` never returns the decrypted ``AI Settings.pepper_secret``: refused
		(403, one durable denial row) for Administrator and System Manager on every route; the response
		and every assertion message are checked without rendering the secret. Server-side
		``get_password`` keeps working, and other DocTypes still delegate to Frappe. The override target
		``ai_call_center.desk_guard.get_password`` called by its own dotted name refuses the same way."""
		self.assertTrue(_pepper_is_64_hex(), "no stored pepper to protect")
		manager = self.residue.user("sysmgr", ["System Manager"])
		args = {"doctype": SETTINGS, "name": SETTINGS, "fieldname": "pepper_secret"}
		for auth, actor in ((self.admin_auth(), "Administrator"), (manager.auth, manager.user)):
			for method, path, kwargs in (
				("GET", "/api/method/frappe.client.get_password", {"query": args}),
				("POST", "/api/method/frappe.client.get_password", {"data": args}),
				("POST", "/api/v2/method/frappe.client.get_password", {"data": args}),
				("POST", "/api/method/ai_call_center.desk_guard.get_password", {"data": args}),  # own name
			):
				corr = self.residue.correlation("pepper")
				status, body, leaked = _probe(method, path, {**auth, **corr}, kwargs)
				self.assertFalse(leaked, f"decrypted pepper returned to {actor} by {method} {path}")
				self.assertEqual(status, 403, (actor, method, path, body))
				row = self._one_denial_row(  # redacted, checked for the pepper first
					corr["X-Correlation-ID"], actor=actor, outcome="denied", result_code="protected_record"
				)
				self.assertEqual(
					(row.target_doctype, row.target_name, row.reason),
					(SETTINGS, SETTINGS, "protected_record_password_read"),
				)

		# Server-side access in app code is unaffected.
		self.assertTrue(_server_get_password_matches(), "server-side get_password changed")
		# Other DocTypes delegate unchanged (a synthetic test user's own API secret).
		response = http(
			"GET",
			"/api/method/frappe.client.get_password",
			headers=manager.auth,
			query={"doctype": "User", "name": manager.user, "fieldname": "api_secret"},
		)
		self.assertTrue(response.status == 200, f"delegation: HTTP {response.status}")
		returned = response.message if isinstance(response.message, str) else ""
		self.assertTrue(hmac.compare_digest(returned, manager.api_secret), "delegation result differs")

	def test_sharing_protected_records_is_refused_and_reads_stay_denied(self) -> None:
		"""A DocShare would grant the recipient native read (``frappe.permissions``). Administrator's
		share of each protected record with either AI principal is refused (``validate_share``) and
		audited; no DocShare exists afterwards and both AI roles stay denied native reads."""
		receptionist = self.residue.user("rcpt", [boundary.AI_RECEPTIONIST])
		runtime = self.residue.user("runtime", [TRUSTED_ROLE])
		admin = self.admin_auth()
		targets = ((SESSION, self.session), (CHALLENGE, self.challenge), (SETTINGS, SETTINGS))
		for doctype, name in targets:
			for recipient in (receptionist, runtime):
				row = self._denied(
					admin,
					"POST",
					"/api/method/frappe.share.add",
					target=doctype,
					name=name,
					actor="Administrator",
					data={"doctype": doctype, "name": name, "user": recipient.user, "read": 1},
				)
				self.assertEqual(
					(row.result_code, row.reason), ("protected_record", "protected_record_share")
				)

		# In process, without the share-permission check and even on the trusted write path: refused.
		for trusted in (False, True):
			with self.assertRaises(ProtectedRecordError):
				if trusted:
					with trusted_write():
						frappe.share.add_docshare(
							SESSION, self.session, receptionist.user, flags={"ignore_share_permission": 1}
						)
				else:
					frappe.share.add_docshare(
						SESSION, self.session, runtime.user, flags={"ignore_share_permission": 1}
					)
			frappe.local.ai_protected_denial = None
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("DocShare", {"share_doctype": ["in", list(NEW_DOCTYPES)]}), 0)

		for principal in (receptionist, runtime):
			for doctype, name in targets:
				doc = frappe.get_doc(doctype, name)
				self.assertFalse(
					frappe.permissions.has_permission(
						doctype, "read", doc=doc, user=principal.user, print_logs=False
					)
				)
				self._denied(
					principal.auth,
					"GET",
					f"/api/resource/{doctype}/{name}",
					target=doctype,
					actor=principal.user,
				)
		self._assert_nothing_written()


class TestNoOpDocEvents(SealedBoundaryTestCase):
	"""The SEC-02a doc_events are registered but change no native behaviour (positive tests)."""

	def test_doc_events_registered(self) -> None:
		doc_events = frappe.get_hooks("doc_events", app_name="ai_call_center")
		for doctype, events in EXPECTED_DOC_EVENTS.items():
			for event, expected in events.items():
				handlers = doc_events.get(doctype, {}).get(event, [])
				self.assertEqual(
					[handler for handler in handlers if handler in expected], expected, (doctype, event)
				)
		dummy = frappe._dict(doctype="Has Role", parenttype="User")
		for handler in (
			staff_sessions.on_user_change,
			staff_sessions.on_has_role_change,
			staff_sessions.on_user_permission_change,
			staff_sessions.on_role_change,
			staff_sessions.on_user_type_change,
			contact_guard.validate_contact,
		):
			self.assertIsNone(handler(dummy, "on_update"))
		self.assertIsNone(contact_guard.before_contact_rename(dummy, "before_rename", "a", "b", False))

	def test_staff_contact_user_and_user_permission_writes_unchanged(self) -> None:
		staff = self.residue.user("staff", ["System Manager"], keys=False)
		target = self.residue.user("target", ["Sales User"], keys=False)
		role = f"Rename Role {unique('noop')}"  # matched by the CI residue check
		self.addCleanup(self._remove_role, role)
		frappe.set_user(staff.user)
		try:
			contact = frappe.get_doc(
				{"doctype": "Contact", "first_name": unique("contact"), "last_name": "NoOp"}
			).insert()
			contact.last_name = "Changed"
			contact.save()
			renamed = frappe.rename_doc("Contact", contact.name, f"{contact.name}-renamed")
			self.assertEqual(frappe.db.get_value("Contact", renamed, "last_name"), "Changed")

			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 0}).insert()
			user = frappe.get_doc("User", target.user)
			user.append("roles", {"role": "Sales Manager"})
			user.save()
			self.assertIn("Sales Manager", frappe.get_roles(target.user))
			user.remove_roles("Sales Manager")
			self.assertNotIn("Sales Manager", frappe.get_roles(target.user))

			permission = frappe.get_doc(
				{
					"doctype": "User Permission",
					"user": target.user,
					"allow": "Customer",
					"for_value": "Demo Clinic - Patient A",
				}
			).insert()
			permission.apply_to_all_doctypes = 0
			permission.applicable_for = "Customer"
			permission.save()
			permission.delete()
			frappe.delete_doc("Contact", renamed)
		finally:
			frappe.set_user("Administrator")
		self.assertFalse(frappe.db.exists("User Permission", {"user": target.user}))
		self.assertFalse(frappe.db.exists("Contact", renamed))
		frappe.db.rollback()  # the staff writes above were never committed

	def _remove_role(self, role: str) -> None:
		frappe.db.rollback()
		if frappe.db.exists("Role", role):
			frappe.delete_doc("Role", role, ignore_permissions=True, force=True)
		frappe.db.commit()
