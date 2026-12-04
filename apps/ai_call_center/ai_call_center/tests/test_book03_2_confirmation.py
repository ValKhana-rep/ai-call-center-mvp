"""BOOK-03 chunk 2: ``AI Confirmation`` and the confirmation library (docs/12 §3 "BOOK-03 confirmation
library"; E2E-30 expired confirmation, E2E-33 changed-slot variant, E2E-34 confirmation binding).

Committing tests: HTTP requests and the two-connection races run on their own DB connections (see
tests/support.py); everything a test commits is removed in cleanup and the CI residue check asserts
no ``AI Confirmation`` is left. Expected hashes are literals computed from the docs/12 definition,
never from production constants (E-14).
"""

import contextvars
import datetime
import hashlib
import threading
import time
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import frappe
from frappe.deferred_insert import save_to_db

from ai_call_center import confirmations, journal
from ai_call_center.api import testonly
from ai_call_center.boundary import (
	AI_RECEPTIONIST,
	BoundaryError,
	Forbidden,
	InProgress,
	InvalidRequest,
	PolicyRefused,
	ProtectedRecordError,
	trusted_write,
)
from ai_call_center.confirmations import ProposedAction, Slot
from ai_call_center.tests.support import PREFIX, SITE, http, operations_for, start_http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase

DOCTYPE = "AI Confirmation"
TRUSTED_ROLE = "AI Trusted Runtime"
PROBE = "/api/method/ai_call_center.api.testonly.journal_probe"
TEST_KIND = "test.book03_confirmation"

# docs/12 §3 "BOOK-03 confirmation library": literal vectors (computed from the documented canonical
# JSON, independently of the production code).
BOOK = ProposedAction(
	"book",
	service_code="consult-30",
	slot=Slot("slot-20261210-0900", "2026-12-10T09:00:00-05:00", "2026-12-10T09:30:00-05:00"),
)
BOOK_HASH = "v1:fc66969af7681fb97561bc2be1b39c613e04ccd2327b78a75be547a3696726db"
BOOK_JSON = (
	'{"kind":"booking.book","request":{"expected_version":null,"service_code":"consult-30",'
	'"slot":{"ends_at":"2026-12-10T14:30:00Z","resource_id":null,"slot_id":"slot-20261210-0900",'
	'"starts_at":"2026-12-10T14:00:00Z"}},"target":null}'
)
RESCHEDULE = ProposedAction(
	"reschedule",
	service_code="consult-30",
	slot=Slot(
		"slot-20261211-1000",
		"2026-12-11T15:00:00+00:00",
		"2026-12-11T10:30:00-05:00",
		resource_id="consultation-room-1",
	),
	target_appointment="APT-SYN-0001",
	expected_version="2026-12-01 10:15:00",
)
RESCHEDULE_HASH = "v1:9dda08d110e6618f9014610e0ce599f260c0fee941d5aa4e66f21881eef10eb8"
CANCEL = ProposedAction(
	"cancel", target_appointment="APT-SYN-0001", expected_version="2026-12-01 10:15:00.123456"
)
CANCEL_HASH = "v1:dac58a62c9d00f534f1f53625e027d1fa9643d6509d1969d319b51519be4ae27"


def _reschedule(**changes) -> ProposedAction:
	"""RESCHEDULE (in UTC form) with exactly the given elements changed."""
	slot = {
		"slot_id": "slot-20261211-1000",
		"starts_at": "2026-12-11T15:00:00Z",
		"ends_at": "2026-12-11T15:30:00Z",
		"resource_id": "consultation-room-1",
	}
	action = {
		"action": "reschedule",
		"service_code": "consult-30",
		"target_appointment": "APT-SYN-0001",
		"expected_version": "2026-12-01 10:15:00",
	}
	slot.update({k: v for k, v in changes.items() if k in slot})
	action.update({k: v for k, v in changes.items() if k in action})
	return ProposedAction(**action, slot=Slot(**slot))


# E2E-33 changed-slot variant: each differs from RESCHEDULE in exactly one bound element.
CHANGED = {
	"slot_id": _reschedule(slot_id="slot-20261211-1030"),
	"starts_at": _reschedule(starts_at="2026-12-11T15:15:00Z"),
	"ends_at": _reschedule(ends_at="2026-12-11T16:00:00Z"),
	"resource_id": _reschedule(resource_id="consultation-room-2"),
	"service_code": _reschedule(service_code="consult-60"),
	"target_appointment": _reschedule(target_appointment="APT-SYN-0002"),
	"expected_version": _reschedule(expected_version="2026-12-01 10:15:00.000001"),
	"action": ProposedAction(
		"cancel",
		service_code="consult-30",
		target_appointment="APT-SYN-0001",
		expected_version="2026-12-01 10:15:00",
	),
}


def refusal(fn, *args, **kwargs) -> BoundaryError:
	try:
		fn(*args, **kwargs)
	except BoundaryError as exc:
		return exc
	raise AssertionError(f"{getattr(fn, '__name__', fn)} was not refused")


def signature(exc: BoundaryError) -> tuple:
	"""Everything a caller can observe of a refusal (envelope code, HTTP status, audited reason)."""
	return (type(exc), exc.code, exc.http_status_code, exc.reason, str(exc))


def wait_for_blocked_lock() -> None:
	"""Until another connection waits on the confirmation row lock (``SELECT ... FOR UPDATE``)."""
	deadline = time.monotonic() + 10
	while time.monotonic() < deadline:
		frappe.db.rollback()
		blocked = frappe.db.sql(
			"SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE INFO LIKE %s",
			("%tabAI Confirmation%FOR UPDATE%",),
		)[0][0]
		if blocked:
			return
		time.sleep(0.1)
	time.sleep(1)  # processlist not visible: fall back to a fixed wait (as test_journal does)


class ConfirmationTestCase(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.ai = self.residue.user("ai", [AI_RECEPTIONIST])
		self.trusted = self.residue.user("trt", [TRUSTED_ROLE], keys=False)
		self.session = unique("sess")
		self.contact = unique("contact")
		self.addCleanup(self._remove_confirmations)

	def _remove_confirmations(self) -> None:
		frappe.db.rollback()
		frappe.db.sql("DELETE FROM `tabAI Confirmation` WHERE session LIKE %s", (f"{PREFIX}-%",))
		frappe.db.commit()

	@contextmanager
	def as_user(self, user: str):
		frappe.set_user(user)
		try:
			yield
		finally:
			frappe.set_user("Administrator")

	def propose(self, proposed=BOOK, *, user=None, session=None, contact=None) -> tuple[str, str]:
		with self.as_user(user or self.ai.user):
			doc, token = confirmations.create_pending(
				session_id=session or self.session,
				contact=contact or self.contact,
				customer="Demo Clinic - Patient A",
				proposed=proposed,
			)
		return doc.name, token

	def confirm(self, token, *, user=None, session=None, contact=None):
		with self.as_user(user or self.trusted.user):
			return confirmations.record_confirmation(
				token, session_id=session or self.session, contact=contact or self.contact
			)

	def claim(self, *, user=None, session=None, status="pending") -> str:
		"""A claimed AI Operation (what journal.run_keyed inserts before ``execute``)."""
		with self.as_user(user or self.ai.user):
			op = frappe.get_doc(
				{
					"doctype": "AI Operation",
					"session_id": session or self.session,
					"kind": TEST_KIND,
					"idempotency_key": unique("key"),
					"request_fingerprint": "v1:test",
					"status": status,
				}
			)
			op.flags.ignore_links = True
			with trusted_write():
				op.insert(ignore_permissions=True)
		return op.name

	def consume(self, token, action_hash, operation, *, user=None, session=None, contact=None):
		with self.as_user(user or self.ai.user):
			return confirmations.consume(
				token,
				action_hash,
				operation,
				session_id=session or self.session,
				contact=contact or self.contact,
			)

	def row(self, name: str) -> dict:
		return frappe.db.sql("SELECT * FROM `tabAI Confirmation` WHERE name = %s", (name,), as_dict=True)[0]


class TestCanonicalActionHash(BoundaryTestCase):
	def test_literal_hashes_and_fnd02_fingerprint_definition(self) -> None:
		self.assertEqual(confirmations.action_hash(BOOK), BOOK_HASH)
		self.assertEqual(confirmations.action_hash(RESCHEDULE), RESCHEDULE_HASH)
		self.assertEqual(confirmations.action_hash(CANCEL), CANCEL_HASH)
		# The documented canonical JSON, hashed by hand, gives the same literal ...
		self.assertEqual("v1:" + hashlib.sha256(BOOK_JSON.encode("utf-8")).hexdigest(), BOOK_HASH)
		# ... and the definition is FND-02's request fingerprint (docs/12 §3, OC-22 (vi)).
		for proposed in (BOOK, RESCHEDULE, CANCEL):
			self.assertEqual(
				confirmations.action_hash(proposed),
				journal.request_fingerprint(*confirmations.canonical_action(proposed)),
			)

	def test_normalisation_is_timezone_and_format_independent(self) -> None:
		utc = datetime.UTC
		minus5 = datetime.timezone(datetime.timedelta(hours=-5))
		equivalents = [
			ProposedAction(
				"book",
				service_code="  consult-30 ",
				slot=Slot(
					"slot-20261210-0900",
					datetime.datetime(2026, 12, 10, 14, 0, tzinfo=utc),
					"2026-12-10T14:30:00Z",
					resource_id="  ",
				),
			),
			ProposedAction(
				"book",
				service_code="consult-30",
				slot=Slot(
					" slot-20261210-0900",
					datetime.datetime(2026, 12, 10, 9, 0, tzinfo=minus5),
					"2026-12-10T15:30:00+01:00",
				),
			),
		]
		for proposed in equivalents:
			self.assertEqual(confirmations.action_hash(proposed), BOOK_HASH)
		for version in ("2026-12-01 10:15:00", "2026-12-01T10:15:00", datetime.datetime(2026, 12, 1, 10, 15)):
			proposed = ProposedAction(
				"reschedule",
				service_code="consult-30",
				slot=RESCHEDULE.slot,
				target_appointment="APT-SYN-0001",
				expected_version=version,
			)
			self.assertEqual(confirmations.action_hash(proposed), RESCHEDULE_HASH, version)

	def test_every_bound_element_changes_the_hash(self) -> None:
		self.assertEqual(confirmations.action_hash(_reschedule()), RESCHEDULE_HASH)
		hashes = {name: confirmations.action_hash(p) for name, p in CHANGED.items()}
		self.assertNotIn(RESCHEDULE_HASH, hashes.values())
		self.assertEqual(len(set(hashes.values())), len(hashes))

	def test_invalid_actions_are_refused(self) -> None:
		bad = {
			"action_invalid": ProposedAction("delete"),
			"slot_required": ProposedAction("book", service_code="x"),
			"service_code_required": ProposedAction("book", slot=BOOK.slot),
			"starts_at_naive": ProposedAction(
				"book", service_code="x", slot=Slot("s", "2026-12-10T09:00:00", "2026-12-10T10:00:00Z")
			),
			"starts_at_subsecond": ProposedAction(
				"book", service_code="x", slot=Slot("s", "2026-12-10T09:00:00.5Z", "2026-12-10T10:00:00Z")
			),
			"slot_interval_invalid": ProposedAction(
				"book", service_code="x", slot=Slot("s", "2026-12-10T10:00:00Z", "2026-12-10T10:00:00Z")
			),
			"appointment_id_unexpected": ProposedAction(
				"book", service_code="x", slot=BOOK.slot, target_appointment="A"
			),
			"expected_version_required": ProposedAction("cancel", target_appointment="A"),
			"expected_version_invalid": ProposedAction(
				"cancel", target_appointment="A", expected_version="2026-12-01T10:15:00+00:00"
			),
			"slot_unexpected": ProposedAction(
				"cancel", target_appointment="A", expected_version="2026-12-01 10:15:00", slot=BOOK.slot
			),
			"appointment_id_required": ProposedAction(
				"reschedule", service_code="x", slot=BOOK.slot, expected_version="2026-12-01 10:15:00"
			),
			"service_code_invalid": ProposedAction("book", service_code="x" * 141, slot=BOOK.slot),
		}
		for reason, proposed in bad.items():
			exc = refusal(confirmations.action_hash, proposed)
			self.assertIsInstance(exc, InvalidRequest, reason)
			self.assertEqual(exc.reason, reason)


class TestConfirmationLifecycle(ConfirmationTestCase):
	"""Library behaviour in process (rows committed only incidentally; removed in cleanup)."""

	def test_happy_path_book_propose_confirm_consume(self) -> None:
		before = frappe.utils.now_datetime()
		name, token = self.propose()
		row = self.row(name)
		self.assertEqual(
			(row.principal_id, row.session, row.contact), (self.ai.user, self.session, self.contact)
		)
		self.assertEqual((row.action, row.status, row.canonical_hash), ("book", "pending", BOOK_HASH))
		self.assertEqual(
			(row.slot_starts_at, row.slot_ends_at), ("2026-12-10T14:00:00Z", "2026-12-10T14:30:00Z")
		)
		self.assertEqual(row.token_hash, hashlib.sha256(token.encode()).hexdigest())
		self.assertGreaterEqual(len(token), 43)  # 256 bits, URL-safe base64
		self.assertNotIn(token, frappe.as_json(row))  # the token itself is never stored
		# TTL: seed-only AI Settings, docs/12 §2 default 5 minutes.
		self.assertEqual(
			frappe.db.get_single_value("AI Settings", "confirmation_ttl_minutes", cache=False), 5
		)
		ttl = row.expires_at - before
		self.assertTrue(datetime.timedelta(minutes=5) <= ttl < datetime.timedelta(minutes=5, seconds=30), ttl)

		confirmed = self.confirm(token)
		self.assertEqual((confirmed.status, confirmed.confirmed_by), ("confirmed", self.trusted.user))
		self.assertTrue(confirmed.confirmed_at)
		snapshot = self.row(name)
		self.confirm(token)
		self.assertEqual(self.row(name), snapshot)  # idempotent: nothing written

		op = self.claim()
		self.assertEqual(self.consume(token, BOOK_HASH, op).name, name)
		row = self.row(name)
		self.assertEqual((row.status, row.consumed_by_operation), ("consumed", op))
		self.assertTrue(row.consumed_at)

	def test_model_text_never_counts_only_the_trusted_runtime_confirms(self) -> None:
		"""The conversational principal, Administrator, staff, a user holding both roles and a disabled
		trusted-runtime user are refused before any lookup; the row stays pending and unusable."""
		name, token = self.propose()
		both = self.residue.user("both", [TRUSTED_ROLE, AI_RECEPTIONIST], keys=False)
		staff = self.residue.user("staff", ["System Manager"], keys=False)
		disabled = self.residue.user("trt-off", [TRUSTED_ROLE], keys=False)
		frappe.db.set_value("User", disabled.user, "enabled", 0)
		frappe.db.commit()
		before = self.row(name)
		expected = signature(Forbidden(confirmations.NOT_TRUSTED))
		for user in (self.ai.user, "Administrator", staff.user, both.user, disabled.user):
			self.assertEqual(signature(refusal(self.confirm, token, user=user)), expected, user)
			# Same refusal for a token that does not exist: no existence oracle for non-trusted callers.
			self.assertEqual(signature(refusal(self.confirm, "no-such-token", user=user)), expected, user)
		self.assertEqual(self.row(name), before)
		exc = refusal(self.consume, token, BOOK_HASH, self.claim())
		self.assertEqual((exc.code, exc.reason), ("policy_refused", confirmations.NOT_CONFIRMED))
		self.assertEqual(self.row(name), before)

	def test_trusted_runtime_cannot_confirm_its_own_proposal(self) -> None:
		name, token = self.propose(user=self.trusted.user)
		exc = refusal(self.confirm, token)
		self.assertEqual((exc.code, exc.reason), ("forbidden", confirmations.SELF_CONFIRMATION))
		self.assertEqual(self.row(name).status, "pending")

	def test_wrong_session_contact_principal_or_token_is_indistinguishable(self) -> None:
		"""E2E-34: refused identically (no existence leak), reason confirmation_not_found, no change."""
		name, token = self.propose()
		self.confirm(token)
		other_ai = self.residue.user("ai-other", [AI_RECEPTIONIST], keys=False)
		op = self.claim()
		other_op = self.claim(user=other_ai.user)
		before = self.row(name)
		expected = signature(PolicyRefused(confirmations.NOT_FOUND))
		attempts = {
			"wrong session": lambda: self.consume(token, BOOK_HASH, op, session=unique("sess")),
			"wrong contact": lambda: self.consume(token, BOOK_HASH, op, contact=unique("contact")),
			"other principal": lambda: self.consume(token, BOOK_HASH, other_op, user=other_ai.user),
			"unknown token": lambda: self.consume(unique("tok"), BOOK_HASH, op),
			"malformed token": lambda: self.consume(None, BOOK_HASH, op),
			"oversized token": lambda: self.consume("x" * 300, BOOK_HASH, op),
			"record: wrong session": lambda: self.confirm(token, session=unique("sess")),
			"record: wrong contact": lambda: self.confirm(token, contact=unique("contact")),
			"record: unknown token": lambda: self.confirm(unique("tok")),
		}
		for label, attempt in attempts.items():
			self.assertEqual(signature(refusal(attempt)), expected, label)
		self.assertEqual(self.row(name), before)
		self.assertEqual(self.consume(token, BOOK_HASH, op).status, "consumed")  # still valid for its owner

	def test_changed_slot_service_target_version_or_action_is_refused(self) -> None:
		"""E2E-33 changed-slot variant: any change of the bound action invalidates the confirmation."""
		name, token = self.propose(RESCHEDULE)
		self.confirm(token)
		op = self.claim()
		before = self.row(name)
		for label, proposed in CHANGED.items():
			exc = refusal(self.consume, token, confirmations.action_hash(proposed), op)
			self.assertEqual((exc.code, exc.reason), ("policy_refused", confirmations.MISMATCH), label)
		self.assertEqual(self.row(name), before)
		self.assertEqual(self.consume(token, RESCHEDULE_HASH, op).status, "consumed")

	def test_expired_is_refused_and_expire_due_marks_it(self) -> None:
		"""E2E-30 expired confirmation: refused for record and consume, nothing changed."""
		pending, token = self.propose(CANCEL)
		confirmed, confirmed_token = self.propose(CANCEL)
		self.confirm(confirmed_token)
		op = self.claim()
		later = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=6)
		before = {name: self.row(name) for name in (pending, confirmed)}
		with patch.object(confirmations, "now_datetime", return_value=later):
			exc = refusal(self.confirm, token)
			self.assertEqual((exc.code, exc.reason), ("policy_refused", confirmations.EXPIRED))
			exc = refusal(self.consume, confirmed_token, CANCEL_HASH, op)
			self.assertEqual((exc.code, exc.reason), ("policy_refused", confirmations.EXPIRED))
		self.assertEqual({name: self.row(name) for name in before}, before)
		self.assertGreaterEqual(confirmations.expire_due(later), 2)
		self.assertEqual([self.row(n).status for n in (pending, confirmed)], ["expired", "expired"])
		self.assertEqual(
			refusal(self.consume, confirmed_token, CANCEL_HASH, op).reason, confirmations.EXPIRED
		)

	def test_replay_of_consumed_confirmation_is_refused(self) -> None:
		name, token = self.propose()
		self.confirm(token)
		first = self.claim()
		self.consume(token, BOOK_HASH, first)
		before = self.row(name)
		for _attempt in range(2):
			exc = refusal(self.consume, token, BOOK_HASH, self.claim())
			self.assertEqual((exc.code, exc.reason), ("policy_refused", confirmations.CONSUMED))
		self.assertEqual(refusal(self.confirm, token).reason, confirmations.CONSUMED)
		self.assertEqual(self.row(name), before)
		self.assertEqual(before.consumed_by_operation, first)

	def test_operation_must_be_the_callers_pending_operation_in_the_same_session(self) -> None:
		name, token = self.propose()
		self.confirm(token)
		other_ai = self.residue.user("ai-op", [AI_RECEPTIONIST], keys=False)
		ops = {
			"missing": unique("op"),
			"empty": "",
			"other session": self.claim(session=unique("sess")),
			"other principal": self.claim(user=other_ai.user),
			"committed": self.claim(status="committed"),
		}
		before = self.row(name)
		for label, op in ops.items():
			exc = refusal(self.consume, token, BOOK_HASH, op)
			self.assertEqual(
				(exc.code, exc.reason), ("policy_refused", confirmations.OPERATION_NOT_BOUND), label
			)
		self.assertEqual(self.row(name), before)

	def test_revoke_for_session(self) -> None:
		pending, pending_token = self.propose()
		confirmed, confirmed_token = self.propose(CANCEL)
		self.confirm(confirmed_token)
		consumed, consumed_token = self.propose(RESCHEDULE)
		self.confirm(consumed_token)
		self.consume(consumed_token, RESCHEDULE_HASH, self.claim())
		other, _ = self.propose(session=unique("sess"))

		self.assertEqual(confirmations.revoke_for_session(self.session, reason="session_ended"), 2)
		for name in (pending, confirmed):
			row = self.row(name)
			self.assertEqual((row.status, row.revoke_reason), ("revoked", "session_ended"))
			self.assertTrue(row.revoked_at)
		self.assertEqual(self.row(consumed).status, "consumed")  # terminal rows untouched
		self.assertEqual(self.row(other).status, "pending")  # other sessions untouched
		self.assertEqual(refusal(self.confirm, pending_token).reason, confirmations.REVOKED)
		exc = refusal(self.consume, confirmed_token, CANCEL_HASH, self.claim())
		self.assertEqual((exc.code, exc.reason), ("policy_refused", confirmations.REVOKED))
		self.assertEqual(confirmations.revoke_for_session(self.session, reason="again"), 0)

	def test_session_binding_is_required(self) -> None:
		for session, contact, reason in (
			("", self.contact, "session_id_required"),
			(journal.NO_SESSION, self.contact, "session_id_required"),
			(self.session, "", "contact_required"),
		):
			with self.as_user(self.ai.user):
				exc = refusal(
					confirmations.create_pending, session_id=session, contact=contact, proposed=BOOK
				)
			self.assertEqual((type(exc), exc.reason), (InvalidRequest, reason))
		with self.as_user("Guest"):
			exc = refusal(
				confirmations.create_pending, session_id=self.session, contact=self.contact, proposed=BOOK
			)
		self.assertIsInstance(exc, Forbidden)
		self.assertEqual(frappe.db.count(DOCTYPE, {"session": self.session}), 0)

	def test_ttl_comes_from_seed_only_settings(self) -> None:
		def set_ttl(value: int) -> None:
			with trusted_write():
				settings = frappe.get_single("AI Settings")
				settings.confirmation_ttl_minutes = value
				settings.save(ignore_permissions=True)

		set_ttl(7)
		self.assertEqual(confirmations.ttl_minutes(), 7)
		before = frappe.utils.now_datetime()
		name, _ = self.propose()
		ttl = self.row(name).expires_at - before
		self.assertTrue(datetime.timedelta(minutes=7) <= ttl < datetime.timedelta(minutes=7, seconds=30), ttl)
		set_ttl(0)
		self.assertEqual(confirmations.ttl_minutes(), confirmations.DEFAULT_TTL_MINUTES)
		frappe.db.rollback()  # nothing committed
		self.assertEqual(confirmations.ttl_minutes(), 5)

	def test_binding_is_immutable_and_terminal_states_final_even_when_trusted(self) -> None:
		name, token = self.propose()
		for field, value in (("canonical_hash", "v1:other"), ("session", "other"), ("token_hash", "x")):
			doc = frappe.get_doc(DOCTYPE, name)
			doc.set(field, value)
			with trusted_write(), self.assertRaises(frappe.ValidationError, msg=field):
				doc.save(ignore_permissions=True)
		self.confirm(token)
		self.consume(token, BOOK_HASH, self.claim())
		doc = frappe.get_doc(DOCTYPE, name)
		doc.status = "confirmed"
		with trusted_write(), self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)
		with self.assertRaises(ProtectedRecordError):
			frappe.rename_doc(DOCTYPE, name, f"{name}-renamed", force=True)
		frappe.local.ai_protected_denial = None
		with trusted_write(), self.assertRaises(frappe.ValidationError):
			frappe.rename_doc(DOCTYPE, name, f"{name}-renamed", force=True)
		self.assertEqual(self.row(name).status, "consumed")


class TestProtectedConfirmation(ConfirmationTestCase):
	"""(a) native writes are refused for every user incl. Administrator and audited once each
	(P9; E-03-E-06); nothing is written."""

	def setUp(self) -> None:
		super().setUp()
		self.name, self.token = self.propose()
		frappe.db.commit()
		self.before = self.row(self.name)

	def _denied(self, auth, method, path, *, actor, status=403, name=None, **kwargs):
		corr = self.residue.correlation("book03")
		response = http(method, path, headers={**auth, **corr}, **kwargs)
		self.assertEqual(response.status, status, (method, path, response.body))
		row = self.assertOneDenialRow(corr["X-Correlation-ID"], actor=actor, outcome="denied")
		self.assertEqual(row.target_doctype, DOCTYPE, (method, path, row))
		if name:
			self.assertEqual(row.target_name, name, (method, path, row))
		return row

	def _cases(self) -> list[tuple]:
		existing = frappe.get_doc(DOCTYPE, self.name).as_dict()
		existing["status"] = "confirmed"
		body = {"session": self.session, "contact": self.contact, "action": "book"}
		new = {"doctype": DOCTYPE, **body}
		name = self.name
		return [
			("POST", f"/api/resource/{DOCTYPE}", {"json_body": body}, None),
			("PUT", f"/api/resource/{DOCTYPE}/{name}", {"json_body": {"status": "confirmed"}}, name),
			("DELETE", f"/api/resource/{DOCTYPE}/{name}", {}, name),
			("POST", f"/api/v2/document/{DOCTYPE}", {"json_body": body}, None),
			("PATCH", f"/api/v2/document/{DOCTYPE}/{name}", {"json_body": {"status": "consumed"}}, name),
			(
				"POST",
				"/api/method/frappe.desk.form.save.savedocs",
				{"data": {"doc": frappe.as_json(existing), "action": "Save"}},
				None,
			),
			(
				"POST",
				"/api/method/frappe.client.insert_many",
				{"data": {"docs": frappe.as_json([new])}},
				None,
			),
			(
				"POST",
				"/api/method/frappe.client.set_value",
				{"data": {"doctype": DOCTYPE, "name": name, "fieldname": "status", "value": "confirmed"}},
				name,
			),
			(
				"POST",
				"/api/method/frappe.desk.like.toggle_like",
				{"data": {"doctype": DOCTYPE, "name": name, "add": "Yes"}},
				name,
			),
			(
				"POST",
				"/api/method/frappe.desk.doctype.tag.tag.add_tag",
				{"data": {"tag": unique("tag"), "dt": DOCTYPE, "dn": name}},
				name,
			),
		]

	def _assert_unchanged(self) -> None:
		frappe.db.rollback()
		self.assertEqual(self.row(self.name), self.before)
		self.assertEqual(frappe.db.count(DOCTYPE, {"session": self.session}), 1)

	def _bulk_update(self, auth, actor) -> None:
		self._denied(
			auth,
			"POST",
			"/api/method/frappe.client.bulk_update",
			status=200,  # bulk_update swallows the refusal into a 200 body: still refused and audited
			actor=actor,
			name=self.name,
			data={"docs": frappe.as_json([{"doctype": DOCTYPE, "docname": self.name, "status": "revoked"}])},
		)

	def test_administrator_is_refused_and_audited(self) -> None:
		admin = self.admin_auth()
		for method, path, kwargs, name in self._cases():
			self._denied(admin, method, path, actor="Administrator", name=name, **kwargs)
		self._bulk_update(admin, "Administrator")
		self._assert_unchanged()

	def test_system_manager_and_ai_principal_are_refused_and_audited(self) -> None:
		manager = self.residue.user("sysmgr", ["System Manager"])
		for method, path, kwargs, name in self._cases():
			self._denied(manager.auth, method, path, actor=manager.user, name=name, **kwargs)
		self._bulk_update(manager.auth, manager.user)
		# The conversational principal holds no native permission at all (permission layer, P9).
		self._denied(
			self.ai.auth,
			"PUT",
			f"/api/resource/{DOCTYPE}/{self.name}",
			actor=self.ai.user,
			json_body={"status": "confirmed"},
		)
		self._assert_unchanged()

	def test_untrusted_in_process_write_is_refused(self) -> None:
		doc = frappe.get_doc(DOCTYPE, self.name)
		doc.status = "confirmed"
		with self.assertRaises(ProtectedRecordError):
			doc.save(ignore_permissions=True)  # Administrator, in process, outside trusted_write
		frappe.local.ai_protected_denial = None
		with self.assertRaises(ProtectedRecordError):
			frappe.get_doc(DOCTYPE, self.name).delete(ignore_permissions=True)
		frappe.local.ai_protected_denial = None
		self._assert_unchanged()

	def test_no_field_stores_the_token(self) -> None:
		fields = {df.fieldname: df.fieldtype for df in frappe.get_meta(DOCTYPE).fields}
		self.assertEqual({f for f in fields if "token" in f}, {"token_hash"})
		self.assertNotIn("Password", fields.values())
		self.assertNotIn(self.token, frappe.as_json(self.before))


class TestConsumeOverHTTP(ConfirmationTestCase):
	"""Consumption inside a real covered keyed request (``testonly.journal_probe``, its operation
	bound to the session the way SEC-02b binds it): commit is atomic with the operation; every
	refusal rolls the claim and the staged write back and leaves exactly one durable audit row."""

	@contextmanager
	def probe_consumes(self, plan: dict[str, tuple[str, str]], session: str | None = None):
		"""``journal_probe(title)`` consumes ``plan[title] = (token, action_hash)`` after its staged
		Note write, inside its claimed operation."""
		real_run_keyed, real_write_note = journal.run_keyed, testonly.write_note
		bound = session or self.session

		def run_keyed(**kwargs):
			return real_run_keyed(**{**kwargs, "session_id": bound})

		def write_note(title: str):
			result = real_write_note(title)  # staged domain write, rolled back on refusal
			key = frappe.get_request_header("Idempotency-Key")
			op = frappe.db.get_value(
				"AI Operation",
				{"principal_id": frappe.session.user, "idempotency_key": key, "session_id": bound},
				"name",
			)
			token, action_hash = plan[title]
			confirmations.consume(token, action_hash, op, session_id=bound, contact=self.contact)
			return result

		with ExitStack() as stack:
			stack.enter_context(patch.object(journal, "run_keyed", run_keyed))
			stack.enter_context(patch.object(testonly, "write_note", write_note))
			yield

	def post(self, title: str, label: str = "probe"):
		headers = {**self.ai.auth, **self.residue.correlation(label), "Idempotency-Key": unique("key")}
		return http("POST", PROBE, headers=headers, json_body={"title": title})

	def ready(self, proposed=BOOK) -> tuple[str, str]:
		name, token = self.propose(proposed)
		self.confirm(token)
		frappe.db.commit()
		return name, token

	def test_consumed_atomically_with_the_committed_operation(self) -> None:
		name, token = self.ready()
		title = unique("note")
		with self.probe_consumes({title: (token, BOOK_HASH)}):
			response = self.post(title)
		self.assertEqual((response.status, response.message["status"]), (200, "committed"), response.body)
		frappe.db.rollback()
		row = self.row(name)
		self.assertEqual(
			(row.status, row.consumed_by_operation), ("consumed", response.message["operation_id"])
		)
		self.assertEqual([op.name for op in operations_for(self.ai.user)], [response.message["operation_id"]])

	def test_every_refusal_is_audited_and_rolls_back(self) -> None:
		name, token = self.ready(RESCHEDULE)
		before = self.row(name)
		cases = (
			(confirmations.MISMATCH, confirmations.action_hash(CHANGED["slot_id"]), None, None),
			(confirmations.NOT_FOUND, RESCHEDULE_HASH, unique("sess"), None),
			(
				confirmations.EXPIRED,
				RESCHEDULE_HASH,
				None,
				frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=6),
			),
		)
		for reason, action_hash, session, now in cases:
			title = unique("note")
			with ExitStack() as stack:
				stack.enter_context(self.probe_consumes({title: (token, action_hash)}, session=session))
				if now:
					stack.enter_context(patch.object(confirmations, "now_datetime", return_value=now))
				response = self.post(title, label=reason.replace("_", "-"))
			self.assertError(response, 403, "policy_refused")
			rows = self.residue.audit_by_correlation(response.message["correlation_id"])
			self.assertEqual(
				[(r.outcome, r.reason, r.actor) for r in rows], [("denied", reason, self.ai.user)]
			)
			self.assertNotIn(token, frappe.as_json(rows))
			self.assertEqual(frappe.db.count("Note", {"title": title}), 0)  # staged write rolled back
		self.assertEqual(operations_for(self.ai.user), [])  # every claim rolled back
		self.assertEqual(self.row(name), before)

	def test_unexpected_failure_after_consume_leaves_it_unconsumed_and_the_token_nowhere(self) -> None:
		"""E-07: an unexpected error after the consume (its message carrying the token) is a sanitized
		500; the confirmation stays usable and the token reaches no Error Log or AI Action Log row."""
		name, token = self.ready()
		since = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-2)
		title = unique("note")

		def fail(checkpoint: str) -> None:
			if checkpoint == "domain_written":
				raise RuntimeError(f"failed after consuming {token}")

		with (
			self.probe_consumes({title: (token, BOOK_HASH)}),
			patch.object(journal, "_checkpoint", side_effect=fail),
		):
			response = self.post(title, label="e07")
		self.assertError(response, 500, "internal_error")
		save_to_db()  # flush Frappe's deferred inserts (an error snapshot would be queued there)
		frappe.db.commit()
		error_logs = frappe.get_all("Error Log", filters={"creation": [">=", since]}, fields=["*"])
		self.assertFalse([e.name for e in error_logs if token in frappe.as_json(e)], "token in Error Log")
		audit = self.residue.audit_by_correlation(response.message["correlation_id"])
		self.assertEqual(len(audit), 1)
		self.assertNotIn(token, frappe.as_json(audit))
		self.assertEqual(self.row(name).status, "confirmed")

	def test_concurrent_double_consume_over_http_exactly_one_succeeds(self) -> None:
		name, token = self.ready()
		winner_title, loser_title = unique("note"), unique("note")
		plan = {winner_title: (token, BOOK_HASH), loser_title: (token, BOOK_HASH)}
		consumed, release = threading.Event(), threading.Event()

		def hold(checkpoint: str) -> None:
			if checkpoint == "domain_written" and not consumed.is_set():
				consumed.set()  # the winner keeps the row lock until it commits
				release.wait(30)

		def start(title: str, label: str):
			headers = {**self.ai.auth, **self.residue.correlation(label), "Idempotency-Key": unique("key")}
			return start_http("POST", PROBE, headers=headers, json_body={"title": title})

		with self.probe_consumes(plan), patch.object(journal, "_checkpoint", side_effect=hold):
			winner, wbox = start(winner_title, "winner")
			self.assertTrue(consumed.wait(30))
			loser, lbox = start(loser_title, "loser")
			wait_for_blocked_lock()
			release.set()
			winner.join(60)
			loser.join(60)
		won, lost = wbox["response"], lbox["response"]
		self.assertEqual((won.status, won.message["status"]), (200, "committed"), won.body)
		self.assertIn(
			(lost.status, lost.message["code"]), {(403, "policy_refused"), (409, "operation_in_progress")}
		)
		frappe.db.rollback()
		row = self.row(name)
		self.assertEqual((row.status, row.consumed_by_operation), ("consumed", won.message["operation_id"]))
		self.assertEqual([op.name for op in operations_for(self.ai.user)], [won.message["operation_id"]])
		self.assertEqual(frappe.db.count("Note", {"title": loser_title}), 0)
		rows = self.residue.audit_by_correlation(lost.message["correlation_id"])
		self.assertEqual(len(rows), 1, rows)
		self.assertIn(rows[0].reason, {confirmations.CONSUMED, confirmations.LOCKED})


class TestConcurrentConsumeTwoConnections(ConfirmationTestCase):
	"""Two independent DB connections consume the same confirmation inside their own claimed
	operations (``journal.run_keyed``); the second waits on the row lock. Exactly one succeeds under
	MariaDB ``innodb_snapshot_isolation`` OFF and ON (E-13)."""

	def _connection(self, fn, *, setting, box: dict) -> threading.Thread:
		site, sites_path, user = SITE(), frappe.local.sites_path, self.ai.user

		def run() -> None:
			try:
				frappe.init(site, sites_path=sites_path)
				frappe.connect()
				frappe.set_user(user)
				try:
					if setting is not None:
						frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {setting}")
					# Open a read view first, as a real request does before it reaches the consume.
					frappe.db.sql("SELECT COUNT(*) FROM `tabAI Confirmation`")
					box["value"] = fn()
					frappe.db.commit()
				except BaseException as exc:
					box["error"] = exc
				finally:
					frappe.db.rollback()
					frappe.destroy()
			except BaseException as exc:
				box.setdefault("error", exc)

		thread = threading.Thread(target=run, context=contextvars.Context())
		thread.start()
		return thread

	def test_double_consume_exactly_one_succeeds_both_isolation_settings(self) -> None:
		supported = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
		for setting in ("OFF", "ON") if supported else (None,):
			frappe.db.rollback()
			name, token = self.propose()
			self.confirm(token)
			frappe.db.commit()
			consumed, release = threading.Event(), threading.Event()

			def attempt(hold: bool, _token=token, _consumed=consumed, _release=release):
				def execute(op):
					confirmations.consume(
						_token, BOOK_HASH, op.name, session_id=self.session, contact=self.contact
					)
					if hold:
						_consumed.set()
						_release.wait(30)  # keep the row lock until this transaction commits
					return journal.DomainResult({"consumed": True})

				return journal.run_keyed(
					kind=TEST_KIND,
					payload={"hold": hold},
					execute=execute,
					session_id=self.session,
					idempotency_key=unique("key"),
				)

			first: dict = {}
			second: dict = {}
			a = self._connection(lambda: attempt(True), setting=setting, box=first)
			self.assertTrue(consumed.wait(30), first)
			b = self._connection(lambda: attempt(False), setting=setting, box=second)
			wait_for_blocked_lock()
			release.set()
			a.join(60)
			b.join(60)

			self.assertNotIn("error", first, (setting, first))
			self.assertEqual(first["value"].status, "committed", setting)
			error = second.get("error")
			self.assertIsInstance(error, (PolicyRefused, InProgress), (setting, second))
			self.assertIn(error.reason, {confirmations.CONSUMED, confirmations.LOCKED}, setting)
			frappe.db.rollback()
			row = self.row(name)
			self.assertEqual(
				(row.status, row.consumed_by_operation), ("consumed", first["value"].operation_id)
			)
			ops = frappe.get_all(
				"AI Operation", filters={"principal_id": self.ai.user, "kind": TEST_KIND}, pluck="name"
			)
			self.assertEqual(ops, [first["value"].operation_id], setting)  # the loser's claim rolled back
			frappe.db.sql("DELETE FROM `tabAI Action Log` WHERE operation IN %s", (tuple(ops),))
			frappe.db.sql("DELETE FROM `tabAI Operation` WHERE name IN %s", (tuple(ops),))
			frappe.db.commit()


class TestNativeMaskOnRealErrorPath(BoundaryTestCase):
	"""S12 (docs/12 §7.4): Frappe's native mask works on the request KEY name; verified on a real 5xx
	path (Frappe's own error snapshot: ``frappe.app.handle_exception`` -> ``log_error_snapshot``), not
	assumed: ``confirmation_token`` is masked, the control key ``confirmation_id`` is not. Hence the
	library's parameter name ``confirmation_token`` (integration item: the booking request field).
	Covered ai_call_center methods never reach this snapshot at all (``skip_error_log``, §1.2)."""

	def test_confirmation_token_key_is_masked_confirmation_id_is_not(self) -> None:
		masked, control, tag = unique("masked"), unique("control"), unique("maskprobe")
		staff = self.residue.user("mask", ["System Manager"])

		def explode(**kwargs):
			raise RuntimeError(tag)  # the message carries neither marker

		probe = frappe.whitelist(methods=["POST"])(explode)

		def unregister() -> None:
			frappe.whitelisted.discard(probe)
			frappe.allowed_http_methods_for_whitelisted_func.pop(probe, None)

		self.addCleanup(unregister)
		self.addCleanup(self._remove_error_logs, tag)
		since = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-2)
		with patch.object(frappe.utils, "book03_mask_probe", probe, create=True):
			response = http(
				"POST",
				"/api/method/frappe.utils.book03_mask_probe",
				headers=staff.auth,
				data={"confirmation_token": masked, "confirmation_id": control},
			)
		self.assertEqual(response.status, 500, response.body)
		save_to_db()
		frappe.db.commit()
		logs = [
			e
			for e in frappe.get_all("Error Log", filters={"creation": [">=", since]}, fields=["*"])
			if tag in (e.method or "") + (e.error or "")
		]
		self.assertEqual(len(logs), 1, [e.method for e in logs])
		form = frappe.parse_json(logs[0].metadata)["form_dict"]
		self.assertEqual(form["confirmation_token"], "********")
		self.assertEqual(form["confirmation_id"], control)  # the control proves the check can fail
		if not frappe.conf.developer_mode:  # off on pilot sites (X2); dev mode adds traceback locals
			self.assertNotIn(masked, frappe.as_json(logs[0]))

	def _remove_error_logs(self, tag: str) -> None:
		frappe.db.rollback()
		frappe.db.sql(
			"DELETE FROM `tabError Log` WHERE method LIKE %s OR error LIKE %s", (f"%{tag}%", f"%{tag}%")
		)
		frappe.db.commit()
