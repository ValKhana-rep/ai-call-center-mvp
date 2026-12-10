"""SEC-02f proofs on the pinned site: customer profile tools (docs/12 §1.9, §2, §2.1, §7.3 SEC-02f).

Committing tests over Frappe's real WSGI application (each request on its own connection, see
tests/support.py); everything a test commits is removed in cleanup (Contacts, their Version rows,
synthetic history rows, sessions, operations, audit rows) and the CI residue check asserts nothing is
left. Expected values are literals from docs/12, never production constants (E-14). Contacts are
synthetic (``@example.test``); nothing is ever sent anywhere.
"""

from __future__ import annotations

import json
import threading
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, get_datetime, now_datetime

from ai_call_center import journal, profile, sessions, verification
from ai_call_center.boundary import AIRequest, PolicyRefused
from ai_call_center.tests.auto02_support import ERROR_LOG_QUEUE, RaceErrorLogs
from ai_call_center.tests.support import (
	NATIVE_MCP_REFUSED,
	PUBLISHED_METHODS,
	Response,
	events_for,
	http,
	in_new_connection,
	operations_for,
	unique,
)
from ai_call_center.tests.test_sec02b_session import HEADER, captured_logs, header, without_correlation
from ai_call_center.tests.test_sec02e_verification import SEED_CUSTOMER, VerificationTestCase

# docs/12 literals (§1, §1.9, §2, §2.1).
GET = "ai_call_center.api.customer.get_my_profile"
UPDATE = "ai_call_center.api.customer.update_profile_field"
GET_PATH, UPDATE_PATH = f"/api/method/{GET}", f"/api/method/{UPDATE}"
UPDATE_KIND = "customer.update_profile"
UPDATE_EVENT = "customer.updated"
PROFILE_KEYS = {"contact_id", "customer_id", "display_name", "contact_preference", "history", "version"}
HISTORY_KEYS = {"tickets", "appointments"}
UPDATE_KEYS = {"contact_id", "field", "updated_value", "version"}
VERSION_RE = r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\Z"
CONTACT = "Contact"
SESSION = "AI Session"
OTHER_CUSTOMER = "Demo Clinic - Patient B"  # seed/04_customer.json
DISPLAY_NAME = "SEC02E"  # first_name of VerificationTestCase.make_contact


def changed(version_data: dict[str, Any], field: str) -> list[Any]:
	"""The new values ``field`` took in one Version row's diff."""
	return [c[-1] for c in version_data.get("changed") or [] if c and c[0] == field]


class ProfileTestCase(VerificationTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.addCleanup(self.remove_versions_and_invalidations)

	def remove_versions_and_invalidations(self) -> None:
		frappe.db.rollback()
		frappe.db.delete("Version", {"ref_doctype": CONTACT, "docname": ["like", "%fnd02-%"]})
		frappe.db.delete("Version", {"ref_doctype": CONTACT, "owner": ["in", self.residue.users or [""]]})
		# Invalidation rows of staff edits name the Contact in details (no correlation id, actor staff).
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE action = %s AND details LIKE %s",
			(profile.INVALIDATE_ACTION, "%fnd02-%"),
		)
		frappe.db.commit()

	# --- fixtures -----------------------------------------------------------------------------------

	def verified_session(self, email: str | None = None) -> tuple[str, dict[str, str]]:
		"""(session_id, X-AI-Session header with the rotated credential) of a verified session."""
		session_id, session = self.session()
		challenge = self.challenge(session, email or self.email)
		response = self.complete(challenge, self.code_for(challenge))
		self.assertEqual(response.status, 200, response.body)
		return session_id, header(response.message["data"]["session_token"])

	def contact_row(self, name: str | None = None) -> Any:
		frappe.db.rollback()
		return frappe.db.get_value(CONTACT, name or self.contact, "*", as_dict=True)

	def versions(self, name: str | None = None) -> list[Any]:
		frappe.db.rollback()
		return frappe.get_all(
			"Version",
			filters={"ref_doctype": CONTACT, "docname": name or self.contact},
			fields=["name", "owner", "data"],
			order_by="creation asc",
		)

	def staff_edit(self, name: str, **changes: Any) -> None:
		"""A native staff edit (Administrator, authorized staff for Contact, docs/12 §1.6), committed."""
		frappe.db.rollback()
		doc = frappe.get_doc(CONTACT, name)
		for key, value in changes.items():
			if key == "email_ids":
				doc.append("email_ids", value)
			else:
				doc.set(key, value)
		doc.save()
		frappe.db.commit()

	def synthetic_row(self, doctype: str, values: dict[str, Any]) -> str:
		"""A history row written directly (no controller: no notification, no e-mail), removed in cleanup."""
		name = unique(doctype.lower().replace(" ", "-"))
		doc = frappe.new_doc(doctype)
		doc.update(values)
		doc.name = name
		doc.creation = doc.modified = now_datetime()
		doc.owner = doc.modified_by = "Administrator"
		doc.db_insert()
		frappe.db.commit()

		def remove() -> None:
			frappe.db.rollback()
			frappe.db.delete(doctype, {"name": name})
			frappe.db.commit()

		self.addCleanup(remove)
		return name

	# --- requests -----------------------------------------------------------------------------------

	def get_profile(
		self, session: dict[str, str] | None, who: Any = None, *, path: str = GET_PATH
	) -> Response:
		headers = {**self.auth(who, self.ai), **(session or {}), **self.residue.correlation("profile")}
		return http("GET", path, headers=headers)

	def update(
		self,
		session: dict[str, str] | None,
		field: str,
		value: str,
		version: str,
		who: Any = None,
		*,
		key: str | None = None,
		path: str = UPDATE_PATH,
		extra: dict[str, Any] | None = None,
		label: str = "update",
		headers: dict[str, str] | None = None,
	) -> Response:
		all_headers = {
			**self.auth(who, self.ai),
			**(session or {}),
			**self.residue.correlation(label),
			"Idempotency-Key": key or unique("key"),
			**(headers or {}),
		}
		body = {"field": field, "value": value, "expected_version": version, **(extra or {})}
		return http("POST", path, headers=all_headers, json_body=body)

	def version(self, session: dict[str, str]) -> str:
		response = self.get_profile(session)
		self.assertEqual(response.status, 200, response.body)
		return response.message["data"]["version"]

	def assertConflict(self, response: Response, code: str, reason: str) -> None:
		message = self.assertError(response, 409, code)
		self.assertOneDenialRow(message["correlation_id"], reason=reason, outcome="conflict")

	def expire_verification(self, session_id: str) -> None:
		frappe.db.rollback()
		past = add_to_date(sessions.utcnow(), seconds=-1)  # AI Session times are naive UTC (docs/12 §1.5)
		frappe.db.set_value(SESSION, session_id, "verification_expires_at", past, update_modified=False)
		frappe.db.commit()


class TestProfileRead(ProfileTestCase):
	def test_get_my_profile_returns_only_the_verified_contacts_allow_listed_fields(self) -> None:
		beta, beta_email, _beta_phone = self.make_contact("beta")
		# Distinct surname, set AFTER creation: Contact.name was built from the creation-time name, so this
		# edit does not put the new surname into ``contact_id`` (a creation-time surname can: docs/12 §1.9).
		self.staff_edit(self.contact, last_name=unique("surname"))
		own_ticket = self.synthetic_row("HD Ticket", {"subject": unique("subject"), "contact": self.contact})
		self.synthetic_row("HD Ticket", {"subject": unique("subject"), "contact": beta})
		appointment = {
			"appointment_with": "Customer",
			"customer_name": "SEC02F",
			"scheduled_time": now_datetime(),
			"status": "Open",
		}
		own_appointment = self.synthetic_row(
			"Appointment", {**appointment, "party": SEED_CUSTOMER, "customer_email": self.email}
		)
		self.synthetic_row(
			"Appointment", {**appointment, "party": OTHER_CUSTOMER, "customer_email": beta_email}
		)
		session_id, session = self.verified_session()
		response = self.get_profile(session)
		self.assertEqual(response.status, 200, response.body)
		message = response.message
		self.assertEqual((set(response.body), message["status"]), ({"message"}, "ok"))
		data = message["data"]
		self.assertEqual(set(data), PROFILE_KEYS)
		self.assertEqual(set(data["history"]), HISTORY_KEYS)
		row = self.contact_row()
		self.assertEqual(
			(data["contact_id"], data["customer_id"], data["display_name"], data["contact_preference"]),
			(self.contact, SEED_CUSTOMER, DISPLAY_NAME, ""),
		)
		self.assertRegex(data["version"], VERSION_RE)
		self.assertEqual(data["version"], profile.version_of(row.modified))
		self.assertEqual(data["history"], {"tickets": [own_ticket], "appointments": [own_appointment]})
		body = frappe.as_json(response.body)
		for other in (beta, beta_email, self.email, self.phone, row.last_name):
			# No e-mail, phone, post-creation surname or another customer's data; a creation-time
			# surname may sit inside contact_id (docs/12 §1.9).
			self.assertNotIn(other, body)
		# Unkeyed read: no AI Operation; one success audit row naming the Contact, no values.
		self.assertEqual(operations_for(self.ai.user), [])
		rows = self.residue.audit_by_correlation(message["correlation_id"])
		self.assertEqual(
			[(r.action, r.result_code, r.outcome, r.reason, r.target_doctype, r.target_name) for r in rows],
			[(GET, "ok", "success", "profile_read", CONTACT, self.contact)],
		)
		self.assertEqual(json.loads(rows[0].details), {"session": session_id})

	def test_unverified_expired_idle_or_vanished_verification_refused_identically(self) -> None:
		"""Anonymous session, absolute expiry, verification idle (measured from the activity BEFORE the
		request), and a verified Contact that no longer exists: one indistinguishable refusal each."""
		_anon_id, anonymous = self.session()
		bodies = []
		anon_read = self.get_profile(anonymous)
		self.assertRefused(anon_read, 403, "policy_refused", "verification_required", action=GET)
		anon_write = self.update(anonymous, "display_name", "Anon", "2026-01-01T00:00:00.000000")
		self.assertRefused(anon_write, 403, "policy_refused", "verification_required", action=UPDATE)
		bodies += [without_correlation(anon_read.message), without_correlation(anon_write.message)]

		expired_id, expired = self.verified_session()
		self.expire_verification(expired_id)
		expired_read = self.get_profile(expired)
		self.assertRefused(expired_read, 403, "policy_refused", "verification_required")
		bodies.append(without_correlation(expired_read.message))

		# Verification idle 5 min (< the 15 min session idle): 6 minutes without activity.
		original = frappe.db.get_single_value("AI Settings", "verification_idle_minutes")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("AI Settings", "verification_idle_minutes", original)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("AI Settings", "verification_idle_minutes", 5)
		frappe.db.commit()
		idle_id, idle = self.verified_session()
		quiet = add_to_date(sessions.utcnow(), minutes=-6)
		frappe.db.set_value(SESSION, idle_id, "last_activity_at", quiet, update_modified=False)
		frappe.db.commit()
		idle_read = self.get_profile(idle)
		self.assertRefused(idle_read, 403, "policy_refused", "verification_required")
		bodies.append(without_correlation(idle_read.message))
		restore()

		_gone_id, gone = self.verified_session()
		self.remove_contact(self.contact)
		gone_read = self.get_profile(gone)
		self.assertRefused(gone_read, 403, "policy_refused", "verification_required")
		bodies.append(without_correlation(gone_read.message))
		self.assertEqual(len({json.dumps(b, sort_keys=True) for b in bodies}), 1, bodies)

	def test_roles_sessions_and_administrator(self) -> None:
		"""E-06 and OC-1: only the AI Receptionist principal with a session bound to it; staff reads use
		native Frappe permissions; a foreign credential is refused exactly like an unknown one."""
		_sid, session = self.verified_session()
		staff = self.residue.user("staff", ["Agent", "System Manager"])
		for who, code, reason in (
			(staff, "forbidden", "role_missing"),
			(self.runtime, "forbidden", "role_missing"),
			(self.admin_auth(), "forbidden", "administrator_not_ai_principal"),
		):
			self.assertRefused(self.get_profile(session, who), 403, code, reason, action=GET)
			self.assertRefused(self.update(session, "display_name", "X", "v", who), 403, code, reason)
		self.assertRefused(self.get_profile(None), 401, "unauthenticated", "ai_session_required")
		guest = http("GET", GET_PATH, headers={**session, **self.residue.correlation("guest")})
		self.assertRefused(guest, 401, "unauthenticated", "no_credentials", actor="Guest")
		other_ai = self.residue.user("ai-other", ["AI Receptionist"])
		foreign = self.get_profile(session, other_ai)
		self.assertRefused(foreign, 401, "unauthenticated", "ai_session_invalid", actor=other_ai.user)
		unknown = self.get_profile(header(f"Unknown0session.{'A' * 43}"))
		self.assertRefused(unknown, 401, "unauthenticated", "ai_session_invalid")
		self.assertEqual(without_correlation(foreign.message), without_correlation(unknown.message))
		self.assertEqual(self.contact_row().first_name, DISPLAY_NAME)


class TestProfileUpdate(ProfileTestCase):
	def test_e28_allowed_update_persisted_forbidden_field_unchanged(self) -> None:
		session_id, session = self.verified_session()
		before = self.contact_row()
		version = self.version(session)
		new_name = unique("display")
		response = self.update(session, "display_name", f"  {new_name} ", version)
		self.assertEqual(response.status, 200, response.body)
		message = response.message
		self.assertEqual(message["status"], "committed")
		data = message["data"]
		self.assertEqual(set(data), UPDATE_KEYS)
		self.assertEqual(
			(data["contact_id"], data["field"], data["updated_value"]),
			(self.contact, "display_name", new_name),
		)
		self.assertRegex(data["version"], VERSION_RE)
		self.assertNotEqual(data["version"], version)
		after = self.contact_row()
		self.assertEqual(data["version"], profile.version_of(after.modified))
		self.assertEqual((after.first_name, after.full_name), (new_name, f"{new_name} {before.last_name}"))
		for field in ("last_name", "email_id", "phone", "mobile_no", "contact_preference"):
			self.assertEqual(after[field], before[field], field)
		# OC-3: the operation reference on the Contact; OC-13: one operation, one customer.updated row.
		ops = operations_for(self.ai.user)
		self.assertEqual(len(ops), 1)
		published = PUBLISHED_METHODS[UPDATE]
		self.assertEqual(published["kind"], UPDATE_KIND)
		self.assertEqual(
			(ops[0].name, ops[0].kind, ops[0].session_id, ops[0].status, ops[0].target_name),
			(message["operation_id"], UPDATE_KIND, session_id, "committed", self.contact),
		)
		self.assertEqual(after.ai_operation, ops[0].name)
		events = events_for(ops[0].name)
		self.assertEqual(tuple(e.event_type for e in events), published["events"])
		self.assertEqual(tuple(e.event_type for e in events), (UPDATE_EVENT,))
		self.assertEqual((events[0].entity_type, events[0].entity_id), (CONTACT, self.contact))
		# Evidence: a Version row by the AI principal with before/after and the correlation id; the
		# audit row carries the field NAME and versions only.
		versions = self.versions()
		self.assertEqual(len(versions), 1, versions)
		version_data = json.loads(versions[0].data)
		self.assertEqual(versions[0].owner, self.ai.user)
		self.assertEqual(changed(version_data, "first_name"), [new_name])
		self.assertEqual(changed(version_data, "ai_operation"), [ops[0].name])
		self.assertEqual(version_data["updater_reference"]["correlation_id"], message["correlation_id"])
		rows = self.residue.audit_by_correlation(message["correlation_id"])
		self.assertEqual(
			[(r.result_code, r.outcome, r.operation, r.target_doctype, r.target_name) for r in rows],
			[("committed", "success", ops[0].name, CONTACT, self.contact)],
		)
		self.assertEqual(
			json.loads(rows[0].allowed_diff), {"field": "display_name", "version": [version, data["version"]]}
		)
		self.assertNotIn(new_name, frappe.as_json(rows))
		# The profile path does not end the verification; the preference follows on the new version.
		self.assertTrue(verification.verification_is_current(self.session_doc(session_id)))
		preference = self.update(session, "contact_preference", "Email", data["version"])
		self.assertEqual(preference.status, 200, preference.body)
		self.assertEqual(self.contact_row().contact_preference, "Email")

		# Forbidden fields and values: refused before anything is written.
		current = self.version(session)
		unchanged = self.contact_row()
		for field, value, extra, reason in (
			("email_id", "x@example.test", None, "field_choice"),
			("first_name", "X", None, "field_choice"),
			("last_name", "X", None, "field_choice"),
			("display_name", "X", {"email_id": "x@example.test"}, "unknown_field"),
			("display_name", "X", {"links": [{"link_doctype": "Customer"}]}, "unknown_field"),
			("contact_preference", "SMS", None, "field_choice"),
			("display_name", "line\nbreak", None, "field_value"),
			("display_name", "x" * 141, None, "field_length"),
		):
			refused = self.update(session, field, value, current, extra=extra, label="forbidden")
			self.assertRefused(refused, 400, "invalid_request", reason, action=UPDATE)
		final = self.contact_row()
		self.assertEqual(
			(final.modified, final.email_id, final.phone, final.last_name),
			(unchanged.modified, unchanged.email_id, unchanged.phone, unchanged.last_name),
		)
		self.assertEqual(len(operations_for(self.ai.user)), 2)

	def test_stale_version_and_native_staff_change_conflict_without_write(self) -> None:
		_sid, session = self.verified_session()
		version = self.version(session)
		self.staff_edit(self.contact, designation="Patient")  # native, non-identifying
		stale = self.update(session, "display_name", "Stale", version)
		self.assertConflict(stale, "version_conflict", "version_mismatch")
		self.assertEqual(self.contact_row().first_name, DISPLAY_NAME)
		self.assertEqual(operations_for(self.ai.user), [])  # the claim was rolled back with the write
		fresh = self.version(session)
		self.assertNotEqual(fresh, version)
		self.assertEqual(self.update(session, "display_name", "Fresh", fresh).status, 200)
		again = self.update(session, "display_name", "Again", fresh)  # the own update moved the version
		self.assertConflict(again, "version_conflict", "version_mismatch")
		self.assertEqual(self.contact_row().first_name, "Fresh")

	def test_identifying_contact_changes_end_verification(self) -> None:
		"""Verification follows the Contact: an e-mail change by a parent save, a phone row written
		directly and a rename end it; a non-identifying staff edit does not; the session itself stays
		usable anonymously."""
		parent_id, parent = self.verified_session()
		self.staff_edit(self.contact, email_ids={"email_id": f"{unique('second')}@example.test"})
		self.assertFalse(verification.verification_is_current(self.session_doc(parent_id)))
		self.assertRefused(self.get_profile(parent), 403, "policy_refused", "verification_required")
		self.assertEqual(self.search(self.ai, parent).status, 200)  # still a valid anonymous session
		frappe.db.rollback()
		rows = frappe.get_all(
			"AI Action Log",
			filters={"target_name": parent_id, "action": profile.INVALIDATE_ACTION},
			fields=["outcome", "reason", "details"],
		)
		self.assertEqual(
			[(r.outcome, r.reason, json.loads(r.details)) for r in rows],
			[("success", "contact_identifying_change", {"contact": self.contact})],
		)

		child_id, child = self.verified_session()
		frappe.db.rollback()
		frappe.get_doc(
			{
				"doctype": "Contact Phone",
				"parent": self.contact,
				"parenttype": CONTACT,
				"parentfield": "phone_nos",
				"phone": "+1-876-555-0101",
			}
		).insert()
		frappe.db.commit()
		self.assertFalse(verification.verification_is_current(self.session_doc(child_id)))
		self.assertRefused(self.get_profile(child), 403, "policy_refused", "verification_required")

		kept_id, kept = self.verified_session()
		self.staff_edit(self.contact, designation="Kept")
		self.assertEqual(self.get_profile(kept).status, 200)

		frappe.db.rollback()
		renamed = f"{self.contact}-renamed"
		frappe.rename_doc(CONTACT, self.contact, renamed, force=True)
		frappe.db.commit()
		self.addCleanup(self.remove_contact, renamed)
		self.assertFalse(verification.verification_is_current(self.session_doc(kept_id)))
		self.assertRefused(self.get_profile(kept), 403, "policy_refused", "verification_required")


class TestContactIdentityEnds(ProfileTestCase):
	def second_link(self, name: str) -> None:
		"""Give ``name`` a second Customer link (after the seeded one), committed."""
		frappe.db.rollback()
		doc = frappe.get_doc(CONTACT, name)
		doc.append("links", {"link_doctype": "Customer", "link_name": OTHER_CUSTOMER})
		doc.save()
		frappe.db.commit()

	def test_deleting_a_contact_ends_verification_and_fails_pending_challenges(self) -> None:
		"""A Contact deleted and re-created under the same name is another person: the old session's
		verification and the old pending challenges must not carry over."""
		session_id, session = self.verified_session()
		_pending_id, pending_session = self.session()
		pending = self.challenge(pending_session, self.email)
		last_name = self.contact_row().last_name
		frappe.db.rollback()
		frappe.delete_doc(CONTACT, self.contact, force=True, ignore_permissions=True, delete_permanently=True)
		frappe.db.commit()
		recreated = frappe.get_doc(
			{
				"doctype": CONTACT,
				"first_name": DISPLAY_NAME,
				"last_name": last_name,
				"email_ids": [{"email_id": self.email, "is_primary": 1}],
				"links": [{"link_doctype": "Customer", "link_name": SEED_CUSTOMER}],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.assertEqual(recreated.name, self.contact)  # same name, new person
		self.assertFalse(verification.verification_is_current(self.session_doc(session_id)))
		self.assertRefused(self.get_profile(session), 403, "policy_refused", "verification_required")
		self.assertRefused(
			self.update(session, "display_name", "Taken", "2026-01-01T00:00:00.000000"),
			403,
			"policy_refused",
			"verification_required",
		)
		self.assertEqual(self.challenge_row(pending).outcome, "failed")
		rows = frappe.get_all(
			"AI Action Log",
			filters={"target_name": session_id, "action": profile.INVALIDATE_ACTION},
			fields=["reason"],
		)
		self.assertEqual([r.reason for r in rows], ["contact_deleted"])

	def test_reordering_customer_links_ends_verification(self) -> None:
		"""``verification.customer_of`` takes the FIRST Customer link: swapping two links changes which
		Customer a new verification would bind, so a parent save that only reorders them is an identifying
		change."""
		self.second_link(self.contact)
		session_id, session = self.verified_session()
		self.assertEqual(self.get_profile(session).status, 200)
		frappe.db.rollback()
		doc = frappe.get_doc(CONTACT, self.contact)
		doc.links = list(reversed(doc.links))
		doc.save()
		frappe.db.commit()
		self.assertFalse(verification.verification_is_current(self.session_doc(session_id)))
		self.assertRefused(self.get_profile(session), 403, "policy_refused", "verification_required")

	def test_authorized_idx_swap_with_the_same_list_order_ends_verification(self) -> None:
		self.second_link(self.contact)
		session_id, session = self.verified_session()
		frappe.db.rollback()
		doc = frappe.get_doc(CONTACT, self.contact)
		rows = [
			{**json.loads(frappe.as_json(r.as_dict())), "idx": 3 - r.idx} for r in doc.links
		]  # list order kept, idx swapped
		response = http(
			"PUT",
			f"/api/resource/Contact/{self.contact}",
			headers=self.admin_auth(),
			json_body={"links": rows},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(verification.verification_is_current(self.session_doc(session_id)))
		self.assertRefused(self.get_profile(session), 403, "policy_refused", "verification_required")

	def test_direct_child_row_moves_end_verification_of_both_contacts(self) -> None:
		"""A direct child write that changes ``idx`` (link order) or ``parent`` (the row moves to another
		Contact) ends the verification of the old AND the new Contact."""
		self.second_link(self.contact)
		beta, _beta_email, _beta_phone = self.make_contact("beta")
		old_id, old_session = self.verified_session()
		new_id, new_session = self.verified_session(_beta_email)
		frappe.db.rollback()
		row = frappe.get_all(
			"Dynamic Link",
			filters={"parent": self.contact, "parenttype": CONTACT},
			fields=["name", "idx"],
			order_by="idx asc",
		)[0]  # the FIRST Customer link: the one ``customer_of`` picks
		response = http(
			"PUT", f"/api/resource/Dynamic Link/{row.name}", headers=self.admin_auth(), json_body={"idx": 3}
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(verification.verification_is_current(self.session_doc(old_id)))
		self.assertTrue(verification.verification_is_current(self.session_doc(new_id)))
		moved = http(
			"PUT",
			f"/api/resource/Dynamic Link/{row.name}",
			headers=self.admin_auth(),
			json_body={"parent": beta},
		)
		self.assertEqual(moved.status, 200, moved.body)
		self.assertFalse(verification.verification_is_current(self.session_doc(new_id)))
		self.assertRefused(self.get_profile(new_session), 403, "policy_refused", "verification_required")
		self.assertRefused(self.get_profile(old_session), 403, "policy_refused", "verification_required")


class TestRowIdentityAndRename(ProfileTestCase):
	def test_a_foreign_row_name_in_an_owners_save_is_refused_and_the_victims_verification_survives(
		self,
	) -> None:
		session_id, session = self.verified_session()
		attacker, _email, _phone = self.make_contact("mallory")
		# A role-less owner, not the AI principal: the AI roles are declined before the guard (SEC: central gate).
		owner = self.residue.user("owner", [])
		frappe.db.set_value(CONTACT, attacker, "owner", owner.user, update_modified=False)
		frappe.db.commit()
		frappe.db.rollback()
		victim_link = frappe.get_all(
			"Dynamic Link", filters={"parent": self.contact, "parenttype": CONTACT}, pluck="name"
		)[0]
		own = frappe.get_doc(CONTACT, attacker).links[0]
		forged = {**json.loads(frappe.as_json(own.as_dict())), "name": victim_link}
		response = http(
			"PUT", f"/api/resource/Contact/{attacker}", headers=owner.auth, json_body={"links": [forged]}
		)
		self.assertEqual(response.status, 403, response.body)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Dynamic Link", victim_link, "parent"), self.contact)
		self.assertTrue(verification.verification_is_current(self.session_doc(session_id)))
		self.assertEqual(self.get_profile(session).status, 200)

	def test_a_renamed_contact_does_not_leave_a_challenge_for_a_later_contact_under_the_old_name(
		self,
	) -> None:
		_session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		old = self.contact
		frappe.db.rollback()
		renamed = f"{old}-renamed"
		frappe.rename_doc(CONTACT, old, renamed, force=True)
		frappe.db.commit()
		self.addCleanup(self.remove_contact, renamed)
		self.assertEqual(self.challenge_row(challenge).outcome, "failed")
		# A different Contact is later created under the old name with the SAME reference.
		last_name = frappe.db.get_value(CONTACT, renamed, "last_name")
		frappe.db.set_value(
			"Contact Email", {"parent": renamed}, "email_id", f"{unique('gone')}@example.test"
		)
		frappe.db.commit()
		recreated = frappe.get_doc(
			{
				"doctype": CONTACT,
				"first_name": DISPLAY_NAME,
				"last_name": last_name,
				"email_ids": [{"email_id": self.email, "is_primary": 1}],
				"links": [{"link_doctype": "Customer", "link_name": SEED_CUSTOMER}],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.assertEqual(recreated.name, old)
		self.addCleanup(self.remove_contact, old)
		self.assertRefused(self.complete(challenge, code), 403, "policy_refused", "challenge_failed")


class TestVerificationEndsBeforeTheWrites(ProfileTestCase):
	"""``frappe.client.bulk_update`` swallows an item's database error without a rollback and the request
	then commits, so the partial writes stand while ``on_update`` never runs. The identifying-change
	invalidation therefore runs in ``before_save``, in the same transaction, before the writes."""

	def setUp(self) -> None:
		super().setUp()
		self.staff = self.residue.user("sales-early", ["Sales User"])

	def new_link(self, name: str, customer: str = OTHER_CUSTOMER) -> dict[str, Any]:
		return {
			"doctype": "Dynamic Link",
			"name": name,
			"__islocal": 1,
			"parentfield": "links",
			"parenttype": CONTACT,
			"link_doctype": "Customer",
			"link_name": customer,
		}

	def bulk(self, links: list[dict[str, Any]]) -> Response:
		return http(
			"POST",
			"/api/method/frappe.client.bulk_update",
			headers={**self.staff.auth, **self.residue.correlation("bulk-early")},
			json_body={"docs": json.dumps([{"doctype": CONTACT, "docname": self.contact, "links": links}])},
		)

	def invalidations(self, session_id: str) -> list[str]:
		frappe.db.rollback()
		return [
			r.reason
			for r in frappe.get_all(
				"AI Action Log",
				filters={"target_name": session_id, "action": profile.INVALIDATE_ACTION},
				fields=["reason"],
			)
		]

	def test_a_mid_save_database_error_under_bulk_update_still_ends_verification(self) -> None:
		for label, links in (
			("collation duplicate", [self.new_link("dup"), self.new_link("DUP", "Demo Clinic - Patient C")]),
			("over-long name", [self.new_link("x" * 300)]),
		):
			with self.subTest(label):
				session_id, session = self.verified_session()
				response = self.bulk(links)
				self.assertEqual(response.status, 200, response.body)
				self.assertEqual(len(response.message["failed_docs"]), 1, response.body)
				frappe.db.rollback()
				self.assertFalse(verification.verification_is_current(self.session_doc(session_id)))
				self.assertRefused(self.get_profile(session), 403, "policy_refused", "verification_required")

	def failing_rest_save(self, diagnostics: RaceErrorLogs | None = None) -> Response:
		"""A REST save whose link name overflows ``name`` (MariaDB 1406): HTTP 500, so Frappe queues an
		Error Log snapshot on Redis (``frappe/app.py`` -> ``log_error_snapshot`` -> deferred insert).
		Given ``diagnostics`` the snapshot is captured by exact identity (see ``RaceErrorLogs``)."""
		kwargs: dict[str, Any] = {"on_worker": diagnostics.adopt} if diagnostics else {}
		return http(
			"PUT",
			f"/api/resource/Contact/{self.contact}",
			headers=self.staff.auth,
			json_body={"links": [self.new_link("x" * 300)]},
			**kwargs,
		)

	def test_a_failing_rest_save_rolls_back_and_leaves_verification_intact(self) -> None:
		"""Regression guard (also true before the change: the request rolls everything back)."""
		session_id, session = self.verified_session()
		# The 500 queues a deferred Error Log; remove exactly that entry whatever module runs next (a shard
		# can end on this module, and nothing then flushes the queue). Never a predicate, never a flush.
		diagnostics = RaceErrorLogs()
		self.addCleanup(diagnostics.drop)
		with diagnostics.capture():
			response = self.failing_rest_save(diagnostics)
		self.assertGreaterEqual(response.status, 400, response.body)
		frappe.db.rollback()
		self.assertTrue(verification.verification_is_current(self.session_doc(session_id)))
		self.assertEqual(self.invalidations(session_id), [])
		self.assertEqual(self.get_profile(session).status, 200)

	def test_the_failing_rest_saves_error_log_is_removed_and_a_bystander_stays(self) -> None:
		"""The 500's deferred Error Log is dropped by exact identity; an unrelated queue entry and an
		unrelated persisted row (a bystander) are untouched, and nothing is left queued by this test."""
		diagnostics = RaceErrorLogs()
		bystander_raw = json.dumps({"method": "sec02f bystander queued", "error": "keep"})
		bystander_row = frappe.get_doc(
			{"doctype": "Error Log", "method": "sec02f bystander row", "error": "keep"}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.cache.rpush(ERROR_LOG_QUEUE, bystander_raw)
		self.addCleanup(frappe.cache.lrem, frappe.cache.make_key(ERROR_LOG_QUEUE), 1, bystander_raw)
		self.addCleanup(self.remove_error_log_row, bystander_row.name)
		self.addCleanup(diagnostics.drop)  # a safety net only: the assertions below drop it first
		with diagnostics.capture():
			response = self.failing_rest_save(diagnostics)
		self.assertGreaterEqual(response.status, 400, response.body)
		(record,) = diagnostics.records  # exactly the one snapshot of this request
		queued = [bytes(entry).decode() for entry in frappe.cache.lrange(ERROR_LOG_QUEUE, 0, -1)]
		self.assertIn(record["raw"], queued, "the 500 queued its snapshot")
		self.assertIn("1406", record["payload"]["method"])
		self.assertEqual(diagnostics.drop(), (1, 0))
		queued = [bytes(entry).decode() for entry in frappe.cache.lrange(ERROR_LOG_QUEUE, 0, -1)]
		self.assertNotIn(record["raw"], queued)
		self.assertIn(bystander_raw, queued, "an unrelated queue entry is untouched")
		frappe.db.rollback()
		self.assertTrue(frappe.db.exists("Error Log", bystander_row.name), "an unrelated row is untouched")

	@staticmethod
	def remove_error_log_row(name: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("Error Log", {"name": name})
		frappe.db.commit()

	def test_a_successful_identifying_change_ends_verification_exactly_once(self) -> None:
		session_id, _session = self.verified_session()
		frappe.db.rollback()
		rows = [json.loads(frappe.as_json(r.as_dict())) for r in frappe.get_doc(CONTACT, self.contact).links]
		response = http(
			"PUT",
			f"/api/resource/Contact/{self.contact}",
			headers=self.staff.auth,
			json_body={"links": [*rows, {"link_doctype": "Customer", "link_name": OTHER_CUSTOMER}]},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(verification.verification_is_current(self.session_doc(session_id)))
		self.assertEqual(self.invalidations(session_id), ["contact_identifying_change"])

	def test_a_non_identifying_staff_edit_keeps_verification(self) -> None:
		session_id, session = self.verified_session()
		response = http(
			"PUT",
			f"/api/resource/Contact/{self.contact}",
			headers=self.staff.auth,
			json_body={"designation": "Reviewer"},
		)
		self.assertEqual(response.status, 200, response.body)
		frappe.db.rollback()
		self.assertTrue(verification.verification_is_current(self.session_doc(session_id)))
		self.assertEqual(self.invalidations(session_id), [])
		self.assertEqual(self.get_profile(session).status, 200)


class TestIdleVerificationIsNotRevived(ProfileTestCase):
	"""``verification_idle_minutes`` (5 here) is shorter than ``session_idle_minutes``: ordinary activity
	of a verified session that binds without the verification check must not make an idle verification
	current again."""

	def idle_session(self) -> tuple[str, dict[str, str]]:
		original = frappe.db.get_single_value("AI Settings", "verification_idle_minutes")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("AI Settings", "verification_idle_minutes", original)
			frappe.db.commit()

		self.addCleanup(restore)
		session_id, session = self.verified_session()
		frappe.db.rollback()
		frappe.db.set_single_value("AI Settings", "verification_idle_minutes", 5)
		self.age(session_id, 6)
		return session_id, session

	def age(self, session_id: str, minutes: int) -> None:
		frappe.db.set_value(
			SESSION,
			session_id,
			"last_activity_at",
			add_to_date(sessions.utcnow(), minutes=-minutes),
			update_modified=False,
		)
		frappe.db.commit()

	def test_search_does_not_revive_an_idle_verification(self) -> None:
		session_id, session = self.idle_session()
		self.assertEqual(self.search(self.ai, session).status, 200)  # session itself is still active
		frappe.db.rollback()
		self.assertFalse(verification.verification_is_current(self.session_doc(session_id)))
		self.assertRefused(self.get_profile(session), 403, "policy_refused", "verification_required")
		rows = frappe.get_all(
			"AI Action Log",
			filters={"target_name": session_id, "action": profile.INVALIDATE_ACTION},
			fields=["reason"],
		)
		self.assertEqual([r.reason for r in rows], ["verification_idle"])

	def test_verify_customer_does_not_revive_an_idle_verification(self) -> None:
		session_id, session = self.idle_session()
		self.assertEqual(self.verify(session, self.email).status, 200)
		frappe.db.rollback()
		self.assertFalse(verification.verification_is_current(self.session_doc(session_id)))
		self.assertRefused(self.get_profile(session), 403, "policy_refused", "verification_required")

	def test_a_credential_replay_does_not_find_a_revived_verification(self) -> None:
		session_id, session = self.session()
		key = unique("key")
		challenge = self.challenge(session, self.email)
		done = self.complete(challenge, self.code_for(challenge), key=key)
		self.assertEqual(done.status, 200, done.body)
		session = header(done.message["data"]["session_token"])
		original = frappe.db.get_single_value("AI Settings", "verification_idle_minutes")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("AI Settings", "verification_idle_minutes", original)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.rollback()
		frappe.db.set_single_value("AI Settings", "verification_idle_minutes", 5)
		self.age(session_id, 6)
		self.assertEqual(self.search(self.ai, session).status, 200)
		self.assertRefused(
			self.complete(challenge, "000000", key=key), 403, "policy_refused", "verification_not_recoverable"
		)

	def test_activity_within_the_window_keeps_the_verification(self) -> None:
		session_id, session = self.idle_session()
		self.age(session_id, 3)  # inside the 5-minute verification idle window
		self.assertEqual(self.search(self.ai, session).status, 200)
		self.assertEqual(self.get_profile(session).status, 200)
		frappe.db.rollback()
		self.assertTrue(verification.verification_is_current(self.session_doc(session_id)))


class TestMergeRename(ProfileTestCase):
	def test_merge_ends_the_old_contacts_verifications_and_challenges_not_the_targets(self) -> None:
		old_session, _old = self.verified_session()
		_pending_id, pending_session = self.session()
		old_challenge = self.challenge(pending_session, self.email)
		target, target_email, _phone = self.make_contact("target")
		target_session, _t = self.verified_session(target_email)
		_pid, other_session = self.session()
		target_challenge = self.challenge(other_session, target_email)
		frappe.db.rollback()
		old = self.contact
		frappe.rename_doc(CONTACT, old, target, merge=True, force=True)
		frappe.db.commit()
		self.assertFalse(frappe.db.exists(CONTACT, old))
		self.assertFalse(verification.verification_is_current(self.session_doc(old_session)))
		self.assertEqual(self.challenge_row(old_challenge).outcome, "failed")
		self.assertTrue(verification.verification_is_current(self.session_doc(target_session)))
		self.assertEqual(self.challenge_row(target_challenge).outcome, "pending")


class TestReplayRecheckOrder(ProfileTestCase):
	def test_the_verification_idle_check_runs_on_the_row_before_the_replay_touch(self) -> None:
		"""The journal's replay re-check persists the session's activity touch (``sessions.session_recheck``).
		The verification idle window must be judged on the locked row BEFORE that touch, in the same
		callable, and a refusal must leave ``last_activity_at`` and the verification untouched."""
		session_id, _session = self.verified_session()
		doc = self.session_doc(session_id)
		original = frappe.db.get_single_value("AI Settings", "verification_idle_minutes")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("AI Settings", "verification_idle_minutes", original)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("AI Settings", "verification_idle_minutes", 5)
		quiet = add_to_date(sessions.utcnow(), minutes=-6)  # past the 5-minute verification idle window only
		frappe.db.set_value(SESSION, session_id, "last_activity_at", quiet, update_modified=False)
		frappe.db.commit()
		check = profile.verification_check(self.contact)
		recheck = sessions.session_recheck(
			session_id, doc.token_hash, doc.owner, owner_only=False, checks=[check]
		)
		with self.assertRaises(PolicyRefused):
			recheck()
		frappe.db.rollback()
		self.assertEqual(
			get_datetime(frappe.db.get_value(SESSION, session_id, "last_activity_at")), get_datetime(quiet)
		)
		self.assertTrue(frappe.db.get_value(SESSION, session_id, "verification_expires_at"))

		# A fresh session still passes, and only then does the touch happen.
		fresh = add_to_date(sessions.utcnow(), minutes=-1)
		frappe.db.set_value(SESSION, session_id, "last_activity_at", fresh, update_modified=False)
		frappe.db.commit()
		recheck()
		frappe.db.commit()
		touched = get_datetime(frappe.db.get_value(SESSION, session_id, "last_activity_at"))
		self.assertGreater(touched, get_datetime(fresh))

	def test_a_replay_after_the_verification_idle_deadline_is_refused_over_http(self) -> None:
		"""End-to-end smoke test (verification idle window of 5 minutes, shorter than the session's). This path
		was already refused by ``lock_verified`` before round 1, so it does not prove the pre-touch ordering;
		the unit test above does."""
		session_id, session = self.verified_session()
		original = frappe.db.get_single_value("AI Settings", "verification_idle_minutes")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("AI Settings", "verification_idle_minutes", original)
			frappe.db.commit()

		self.addCleanup(restore)
		key = unique("key")
		version = self.version(session)
		first = self.update(session, "display_name", "Replayed", version, key=key)
		self.assertEqual(first.status, 200, first.body)
		frappe.db.rollback()  # a fresh snapshot: the request above touched the session row
		frappe.db.set_single_value("AI Settings", "verification_idle_minutes", 5)
		quiet = add_to_date(sessions.utcnow(), minutes=-6)
		frappe.db.set_value(SESSION, session_id, "last_activity_at", quiet, update_modified=False)
		frappe.db.commit()
		replay = self.update(session, "display_name", "Replayed", version, key=key)
		self.assertRefused(replay, 403, "policy_refused", "verification_required")
		frappe.db.rollback()
		self.assertEqual(
			get_datetime(frappe.db.get_value(SESSION, session_id, "last_activity_at")), get_datetime(quiet)
		)


class TestProfileClock(ProfileTestCase):
	def test_invalidation_stamps_the_utc_clock_whatever_the_site_clock(self) -> None:
		"""Ending a verification writes ``verification_expires_at`` (an ``AI Session`` column, naive UTC,
		docs/12 §1.5). The module's site-local ``now_datetime`` (old code) is patched 7 hours ahead of
		UTC, so the stamp would be 7 hours off on a UTC site as well."""
		session_id, _session = self.verified_session()
		shifted = sessions.utcnow() + timedelta(hours=7)
		with patch.object(profile, "now_datetime", create=True, return_value=shifted):
			self.staff_edit(self.contact, email_ids={"email_id": f"{unique('second')}@example.test"})
		stamped = get_datetime(self.session_doc(session_id).verification_expires_at)
		self.assertLess(abs((stamped - sessions.utcnow()).total_seconds()), 120)


class TestProfileReplay(ProfileTestCase):
	def test_e33_same_key_replay_changed_body_conflict_and_two_sessions(self) -> None:
		session_id, session = self.verified_session()
		version = self.version(session)
		key = unique("key")
		first = self.update(session, "display_name", "Replay", version, key=key)
		self.assertEqual(first.status, 200, first.body)
		modified = self.contact_row().modified
		replay = self.update(session, "display_name", "Replay", version, key=key, label="replay")
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(
			(replay.message["status"], replay.message["operation_id"], replay.message["data"]),
			("committed", first.message["operation_id"], first.message["data"]),
		)
		self.assertEqual(self.contact_row().modified, modified)  # no second write
		self.assertEqual(len(self.versions()), 1)
		changed_body = self.update(session, "display_name", "Changed", version, key=key, label="changed")
		self.assertConflict(changed_body, "idempotency_conflict", "request_mismatch")
		self.assertNotIn("operation_id", changed_body.message)
		# OC-1: another verified session of the same principal with the same key: independent operation.
		other_id, other = self.verified_session()
		second = self.update(other, "display_name", "Second", self.version(other), key=key)
		self.assertEqual(second.status, 200, second.body)
		self.assertNotEqual(second.message["operation_id"], first.message["operation_id"])
		self.assertEqual({op.session_id for op in operations_for(self.ai.user)}, {session_id, other_id})

	def test_replay_after_verification_lost_or_session_ended_is_refused_without_result(self) -> None:
		session_id, session = self.verified_session()
		version = self.version(session)
		key = unique("key")
		self.assertEqual(self.update(session, "display_name", "Lost", version, key=key).status, 200)
		self.expire_verification(session_id)
		lost = self.update(session, "display_name", "Lost", version, key=key, label="lost")
		self.assertRefused(lost, 403, "policy_refused", "verification_required")
		self.assertNotIn("operation_id", lost.message)
		self.assertEqual(self.end(self.runtime, session).status, 200)
		ended = self.update(session, "display_name", "Lost", version, key=key, label="ended")
		self.assertRefused(ended, 401, "session_expired", "ai_session_ended")
		self.assertRefused(self.get_profile(session), 401, "session_expired", "ai_session_ended")

	def test_cross_contact_requests_are_refused_identically_whatever_the_target(self) -> None:
		beta, _email, _phone = self.make_contact("beta")
		_sid, session = self.verified_session()
		version = self.version(session)
		bodies = []
		for target in (beta, unique("nocontact")):
			for extra in ({"contact_id": target}, {"contact": target}, {"customer_id": OTHER_CUSTOMER}):
				response = self.update(session, "display_name", "Cross", version, extra=extra)
				self.assertRefused(response, 400, "invalid_request", "unknown_field")
				bodies.append(without_correlation(response.message))
			corr = self.residue.correlation("cross-get")
			query = http(
				"GET", GET_PATH, headers={**self.ai.auth, **session, **corr}, query={"contact_id": target}
			)
			self.assertRefused(query, 400, "invalid_request", "unknown_field")
			bodies.append(without_correlation(query.message))
		self.assertEqual(len({json.dumps(b, sort_keys=True) for b in bodies}), 1)
		self.assertEqual(self.contact_row(beta).first_name, DISPLAY_NAME)
		self.assertEqual(self.contact_row().first_name, DISPLAY_NAME)

	def test_failure_after_the_contact_write_rolls_everything_back_then_the_key_commits_once(self) -> None:
		_sid, session = self.verified_session()
		version = self.version(session)
		key = unique("key")

		def fail(name: str) -> None:
			if name == "domain_written":
				raise RuntimeError("crash between the Contact write and finalization")

		with patch.object(journal, "_checkpoint", side_effect=fail):
			crashed = self.update(session, "display_name", "Crash", version, key=key, label="crash")
		self.assertEqual((crashed.status, crashed.message["code"]), (500, "internal_error"), crashed.body)
		self.assertEqual(self.contact_row().first_name, DISPLAY_NAME)
		self.assertEqual(operations_for(self.ai.user), [])
		self.assertEqual(self.versions(), [])
		retried = self.update(session, "display_name", "Crash", version, key=key, label="retry")
		self.assertEqual(retried.status, 200, retried.body)
		self.assertEqual(self.contact_row().first_name, "Crash")
		self.assertEqual(len(operations_for(self.ai.user)), 1)

	def test_oc3_uncertain_update_is_pending_and_reconciled_after_a_post_verification_crash(self) -> None:
		"""OC-3 / E2E-33: an update whose finalization is lost stays pending (replay -> 202, no second
		write); reconciliation proves it from the Contact evidence - crashing right after verification
		first - and finalizes exactly once; without evidence it becomes unknown, never repeated."""
		session_id, session = self.verified_session()
		version = self.version(session)
		key = unique("key")
		payload = {"field": "display_name", "value": "Uncertain", "expected_version": version}
		frappe.db.rollback()
		frappe.set_user(self.ai.user)
		try:
			op = journal.claim_external(
				kind=UPDATE_KIND,
				payload=payload,
				external_ref=unique("ref"),
				idempotency_key=key,
				target=(CONTACT, self.contact),
				session_id=session_id,
			)
			profile.apply_update(
				self.contact, "display_name", "Uncertain", operation=op.name, correlation_id=unique("corr")
			)
			frappe.db.commit()  # the write happened; its finalization / response was lost
		finally:
			frappe.set_user("Administrator")
		modified = self.contact_row().modified
		pending = self.update(session, "display_name", "Uncertain", version, key=key, label="pending")
		self.assertEqual(pending.status, 202, pending.body)
		self.assertEqual(
			(pending.message["status"], pending.message["operation_id"], pending.message["data"]),
			("pending", op.name, {}),
		)
		self.assertEqual(self.contact_row().modified, modified)  # no blind repeat

		def crash(name: str) -> None:
			if name == "reconcile_verified":
				raise RuntimeError("crash after verification, before finalization")

		frappe.db.rollback()
		with patch.object(journal, "_checkpoint", side_effect=crash), self.assertRaises(RuntimeError):
			profile.reconcile_updates()
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("AI Operation", op.name, "status"), "pending")
		self.assertEqual(events_for(op.name), [])

		self.assertEqual(in_new_connection(profile.reconcile_updates), [op.name])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("AI Operation", op.name, "status"), "committed")
		self.assertEqual([e.event_type for e in events_for(op.name)], [UPDATE_EVENT])
		reconciled = frappe.get_all(
			"AI Action Log", filters={"operation": op.name, "reason": "reconciled"}, fields=["outcome"]
		)
		self.assertEqual([r.outcome for r in reconciled], ["success"])
		done = self.update(session, "display_name", "Uncertain", version, key=key, label="done")
		self.assertEqual(done.status, 200, done.body)
		self.assertEqual(
			{k: done.message["data"][k] for k in ("contact_id", "field", "updated_value")},
			{"contact_id": self.contact, "field": "display_name", "updated_value": "Uncertain"},
		)
		self.assertEqual(self.contact_row().modified, modified)
		self.assertEqual(in_new_connection(profile.reconcile_updates), [])  # nothing left: idempotent

		# No evidence: the operation becomes unknown and the Contact is never written.
		frappe.db.rollback()
		frappe.set_user(self.ai.user)
		try:
			lost = journal.claim_external(
				kind=UPDATE_KIND,
				payload={**payload, "value": "Never"},
				external_ref=unique("ref"),
				idempotency_key=unique("key"),
				target=(CONTACT, self.contact),
				session_id=session_id,
			)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(in_new_connection(profile.reconcile_updates), [])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("AI Operation", lost.name, "status"), "unknown")
		self.assertEqual(self.contact_row().first_name, "Uncertain")

	def test_e13_contact_changed_after_the_read_view_is_seen_under_both_isolation_settings(self) -> None:
		"""Another connection changes the Contact after this transaction's read view exists; the update
		starts a fresh transaction before its locking reads, so it sees the change (a version conflict,
		not MariaDB error 1020 under innodb_snapshot_isolation=ON)."""
		session_id, _session = self.verified_session()
		frappe.db.rollback()
		supported = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
		original = supported[0][1] if supported else None

		def restore() -> None:
			frappe.db.rollback()
			if original is not None:
				frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {original}")
			frappe.set_user("Administrator")

		self.addCleanup(restore)
		for setting in ("OFF", "ON") if supported else (None,):
			frappe.db.rollback()
			if setting is not None:
				frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {setting}")
			frappe.set_user(self.ai.user)
			token_hash = str(frappe.db.get_value(SESSION, session_id, "token_hash"))
			before = frappe.db.get_value(CONTACT, self.contact, "modified")  # read view before the change

			def change_elsewhere(name: str = self.contact, label: str = str(setting)) -> None:
				frappe.db.set_value(CONTACT, name, "designation", f"E13 {label}")

			in_new_connection(change_elsewhere)
			req = AIRequest(
				method=UPDATE,
				route="internal",
				canonical=True,
				correlation_id=unique("corr"),
				principal=self.ai.user,
				session_id=session_id,
				session_recheck=sessions.session_recheck(session_id, token_hash, self.ai.user),
			)
			_row, locked = profile.lock_verified(req, lock_contact=True)
			self.assertNotEqual(profile.version_of(locked.modified), profile.version_of(before), setting)
			frappe.db.rollback()


class TestProfileRoutes(ProfileTestCase):
	"""E-01, E-02, E-03, E-09 for both profile methods."""

	def test_e09_served_and_rejected_aliases(self) -> None:
		_sid, session = self.verified_session()
		for prefix, suffix in (("/api/method/", ""), ("/api/v1/method/", ""), ("/api/method/", "/")):
			read = self.get_profile(session, path=f"{prefix}{GET}{suffix}")
			self.assertEqual(read.status, 200, (prefix, suffix, read.body))
			version = read.message["data"]["version"]
			path = f"{prefix}{UPDATE}{suffix}"
			written = self.update(session, "contact_preference", "Phone", version, path=path)
			self.assertEqual(written.status, 200, (prefix, suffix, written.body))
			for method, verb in ((GET, "GET"), (UPDATE, "POST")):
				corr = self.residue.correlation("alias-anon")
				response = http(verb, f"{prefix}{method}{suffix}", headers=corr)
				self.assertError(response, 401, "unauthenticated")
				self.assertOneDenialRow(corr["X-Correlation-ID"], actor="Guest", action=method)
		for method in (GET, UPDATE):
			for path, body in (
				(f"/api/v2/method/{method}", {}),
				(f"/api/method/{method}/extra", {}),
				("/", {"cmd": method}),
				("/api/method/frappe.ping", {"cmd": method}),
			):
				for principal, status, code in (
					(self.ai, 404, "route_not_supported"),
					(None, 401, "unauthenticated"),
				):
					corr = self.residue.correlation("alias-rejected")
					auth = principal.auth if principal else {}
					headers = {**auth, **session, **corr, "Idempotency-Key": unique("key")}
					response = http("POST", path, headers=headers, json_body=body)
					self.assertError(response, status, code)
					self.assertOneDenialRow(corr["X-Correlation-ID"], action=method)
		wrong_verb = http(
			"POST", GET_PATH, headers={**self.ai.auth, **session, **self.residue.correlation("verb")}
		)
		self.assertRefused(wrong_verb, 405, "method_not_allowed", "http_method_not_allowed")

	def test_e03_mcp_call_method_refused_and_audited(self) -> None:
		_sid, session = self.verified_session()
		version = self.version(session)
		agent = self.residue.user("agent", ["Agent"])
		previous = frappe.db.get_single_value("System Settings", "enable_mcp")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("System Settings", "enable_mcp", previous)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()
		args = {GET: {}, UPDATE: {"field": "display_name", "value": "MCP", "expected_version": version}}
		for method in (GET, UPDATE):
			for path in ("/api/v2/mcp", "/api/v2/mcp/"):
				for principal, status in ((agent, 200), (self.ai, 403), (None, 401)):
					corr = self.residue.correlation("mcp")
					auth = principal.auth if principal else {}
					call = {"name": "call_method", "arguments": {"method": method, "args": args[method]}}
					response = http(
						"POST",
						path,
						headers={**auth, **session, **corr, "Accept": "application/json"},
						json_body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
					)
					self.assertEqual(response.status, status, (method, path, response.body))
					if status == 200:
						self.assertTrue(response.body["result"]["isError"], response.body)
					# A Desk user without a Nod role is refused by the default-deny gate (I3), before the transport runs.
					reason = NATIVE_MCP_REFUSED if status == 200 else "mcp_transport_refused"
					action = "mcp_tool_refused" if status == 200 else method
					row = self.assertOneDenialRow(corr["X-Correlation-ID"], action=action, reason=reason)
					self.assertIn('"route": "mcp"', row.details)
		self.assertEqual(self.contact_row().first_name, DISPLAY_NAME)
		self.assertEqual(operations_for(agent.user), [])
		self.assertEqual(operations_for(self.ai.user), [])

	def test_e01_e02_csrf_failure_malformed_json_and_missing_key(self) -> None:
		password = frappe.generate_hash(length=24)
		ai = self.residue.user("ai-login", ["AI Receptionist"], keys=False, password=password)
		login = http("POST", "/api/method/login", data={"usr": ai.user, "pwd": password})
		self.assertEqual(login.status, 200, login.body)
		sid = login.cookies["sid"]
		token = frappe.generate_hash()
		cached = frappe.cache.hget("session", sid)
		cached["data"]["csrf_token"] = token
		frappe.cache.hset("session", sid, cached)
		_session_id, session = self.verified_session()
		version = self.version(session)
		body = {"field": "display_name", "value": "Csrf", "expected_version": version}
		cookie = {"Cookie": f"sid={sid}", "Idempotency-Key": unique("key"), **session}
		corr = self.residue.correlation("csrf")
		response = http("POST", UPDATE_PATH, headers={**cookie, **corr}, json_body=body)
		self.assertRefused(response, 401, "unauthenticated", "credential_rejected", action=UPDATE)
		# Control: with the session's token the request reaches the binding (another principal's
		# AI Session: refused as invalid).
		ok = http("POST", UPDATE_PATH, headers={**cookie, "X-Frappe-CSRF-Token": token}, json_body=body)
		self.assertError(ok, 401, "unauthenticated")
		self.assertEqual(self.contact_row().first_name, DISPLAY_NAME)

		corr = self.residue.correlation("badjson")
		response = http(
			"POST",
			UPDATE_PATH,
			headers={**self.ai.auth, **session, **corr, "Idempotency-Key": unique("key")},
			data='{"field": ',
			content_type="application/json",
		)
		self.assertError(response, 400, "invalid_request")
		self.assertOneDenialRow(corr["X-Correlation-ID"], action=UPDATE, outcome="denied")
		missing = self.update(session, "display_name", "NoKey", version, headers={"Idempotency-Key": ""})
		self.assertRefused(missing, 400, "invalid_request", "idempotency_key_required")
		self.assertEqual(operations_for(self.ai.user), [])


class TestProfileRedaction(ProfileTestCase):
	"""E-07 / S12 on the real profile paths: forced errors leave the session credential, the submitted
	value and synthetic markers in no Error Log field, AI Action Log row, Version, AI Operation, AI
	Session or log output (covered requests skip Frappe's payload snapshot)."""

	def assertSanitizedFailure(self, response: Response) -> None:
		self.assertEqual((response.status, response.message["code"]), (500, "internal_error"), response.body)
		rows = self.residue.audit_by_correlation(response.message["correlation_id"])
		self.assertEqual([(r.result_code, r.outcome) for r in rows], [("internal_error", "failed")])

	def test_forced_errors_leak_nothing_and_change_nothing(self) -> None:
		marker = unique("s12-marker")
		_sid, session = self.verified_session()
		secret = session[HEADER].split(".")[1]
		version = self.version(session)
		referer = {"Referer": f"https://referrer.example.test/{marker}"}

		# (1) Pre-dispatch binding failure on the read.
		with captured_logs() as logs:
			with patch.object(sessions, "validate_session", side_effect=RuntimeError(f"bind {marker}")):
				corr = self.residue.correlation("s12-pre")
				response = http("GET", GET_PATH, headers={**self.ai.auth, **session, **corr, **referer})
		self.assertSanitizedFailure(response)
		self.assertNowhere(marker, logs)
		self.assertNowhere(secret, logs)

		# (2) In-method failure after the Contact write, the marker IN the submitted value.
		def fail(name: str) -> None:
			if name == "domain_written":
				raise RuntimeError(f"staged write failed {marker}")

		with captured_logs() as logs, patch.object(journal, "_checkpoint", side_effect=fail):
			response = self.update(
				session, "display_name", marker, version, headers=referer, label="s12-body"
			)
		self.assertSanitizedFailure(response)
		self.assertEqual(self.contact_row().first_name, DISPLAY_NAME)
		self.assertEqual(operations_for(self.ai.user), [])
		self.assertNowhere(marker, logs)
		self.assertNowhere(secret, logs)

		# (3) Commit-time failure after the Contact write (the boundary commits inside the decorator).
		failed: list[bool] = []
		db_class = type(frappe.local.db)
		original_commit = db_class.commit
		original_apply = profile.apply_update
		test_thread = threading.current_thread()

		def apply_and_flag(*args: Any, **kwargs: Any) -> Any:
			doc = original_apply(*args, **kwargs)
			frappe.flags.ai_test_profile_written = True  # per request (frappe.local)
			return doc

		def flaky_commit(db: Any, *args: Any, **kwargs: Any) -> Any:
			in_request = threading.current_thread() is not test_thread
			if in_request and frappe.flags.get("ai_test_profile_written") and not failed:
				failed.append(True)
				raise RuntimeError(f"commit failed {marker}")
			return original_commit(db, *args, **kwargs)

		with captured_logs() as logs, patch.object(profile, "apply_update", side_effect=apply_and_flag):
			with patch.object(db_class, "commit", flaky_commit):
				response = self.update(session, "display_name", marker, version, label="s12-commit")
		self.assertEqual(failed, [True])
		self.assertSanitizedFailure(response)
		self.assertEqual(self.contact_row().first_name, DISPLAY_NAME)
		self.assertEqual(operations_for(self.ai.user), [])
		self.assertNowhere(marker, logs)
		self.assertNowhere(secret, logs)
