"""SEC-02c: Contact field protection + native-denial audit (OC-10 for Contact; docs/12 §1.6).

Committing tests over Frappe's real WSGI application (tests/support.py). Every Contact a test creates
has a ``fnd02-`` first name or e-mail address and is removed in cleanup (with its Version rows); the
CI residue check counts such Contacts.

Principals: ``owner`` (a role-less Website User that natively holds only the automatic ``All`` role's
owner-only Contact rule; HTTP requests of the AI roles never reach the guard, they are declined
centrally, see ``test_ai_role_holders_are_declined_before_the_guard``), ``ai`` (AI Receptionist, in-process
tests and that test), ``agent`` (Helpdesk ``Agent``: a desk user with read-only Contact
plus ``All``; its native create is preserved, its edits are not), ``desk`` (a desk user with no
Contact role: ``Website Manager``), ``sales`` (``Sales User``: native Contact create/write), ``agent_manager`` (Helpdesk
``Agent Manager``: native Contact create/write/delete), Administrator. Negative cases run on a
Contact the caller OWNS, so Frappe's own permission layer lets the write through and the refusal
comes from the guard (sensitive fields) - except where noted as a native permission-layer denial.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import frappe
from frappe.core.doctype.communication.communication import get_contacts

from ai_call_center import boundary, contact_guard, seeding
from ai_call_center.boundary import AI_RECEPTIONIST
from ai_call_center.contact_guard import ContactFieldProtected
from ai_call_center.tests.support import http, in_new_connection, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase

CONTACT = "Contact"
CUSTOMER = "Demo Clinic - Patient A"  # seeded (seed/04_customer.json)
PHONE = "+12025550143"  # synthetic; must pass phonenumbers.is_valid_number (Helpdesk validates it)
PHONE_2 = "+12025550144"
PHONE_3 = "+12025550145"
SAVEDOCS = "/api/method/frappe.desk.form.save.savedocs"
MCP = "/api/v2/mcp"
CRM = "/api/method/crm.api.contact"
HELPDESK = "/api/method/helpdesk.api.contact"
# docs/12 §1.6, written out literally (never taken from production constants).
SENSITIVE = {"first_name", "middle_name", "last_name", "full_name", "email_id", "phone", "mobile_no"}
SEED_RECORDS = (
	("Property Setter", "Contact-main-track_changes"),
	("Custom Field", "Contact-contact_preference"),
	("Custom Field", "Contact-ai_operation"),
)


def _mail(label: str = "m") -> str:
	return f"{unique(label)}@example.test"


def _mcp_call(tool: str, arguments: dict) -> dict:
	return {
		"jsonrpc": "2.0",
		"id": 1,
		"method": "tools/call",
		"params": {"name": tool, "arguments": arguments},
	}


class ContactGuardTestCase(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		frappe.local.ai_protected_denial = None
		self.addCleanup(self._remove_contacts)

	# --- fixtures ---------------------------------------------------------------------------

	def make_contact(self, owner: str | None = None, *, emails: int = 1, link: bool = True) -> str:
		"""A committed synthetic Contact (inserted as Administrator; ``owner`` rewritten if given)."""
		first = unique("c")
		doc = frappe.get_doc(
			{
				"doctype": CONTACT,
				"first_name": first,
				"last_name": "Guard",
				"email_ids": [{"email_id": _mail(f"c{i}"), "is_primary": int(i == 0)} for i in range(emails)],
				"phone_nos": [{"phone": PHONE, "is_primary_phone": 1, "is_primary_mobile_no": 1}],
				"links": [{"link_doctype": "Customer", "link_name": CUSTOMER}] if link else [],
			}
		).insert(ignore_permissions=True)
		if owner:
			frappe.db.set_value(CONTACT, doc.name, "owner", owner, update_modified=False)
		frappe.db.commit()
		return doc.name

	def _remove_contacts(self) -> None:
		frappe.db.rollback()
		frappe.local.ai_protected_denial = None
		names = set(frappe.get_all(CONTACT, filters={"first_name": ["like", "fnd02-%"]}, pluck="name"))
		names |= set(frappe.get_all(CONTACT, filters={"email_id": ["like", "fnd02-%"]}, pluck="name"))
		names |= set(frappe.get_all(CONTACT, filters={"name": ["like", "%fnd02-%"]}, pluck="name"))
		for name in names:
			frappe.delete_doc(CONTACT, name, ignore_permissions=True, force=True, delete_permanently=True)
		if names:
			frappe.db.delete("Version", {"ref_doctype": CONTACT, "docname": ["in", list(names)]})
		frappe.db.commit()

	def principals(self) -> dict[str, Any]:
		return {
			# AI Receptionist: in-process tests and the central-decline test only. Over HTTP its requests to
			# native endpoints are declined before the guard (boundary.decline_non_app_request), so the guard is
			# exercised by "owner": a role-less user with the same native permissions and no AI role.
			"ai": self.residue.user("ai", [AI_RECEPTIONIST]),
			"owner": self.residue.user("owner", []),
			"agent": self.residue.user("agent", ["Agent"]),
			"sales": self.residue.user("sales", ["Sales User"]),
			"agent_manager": self.residue.user("agentmgr", ["Agent Manager"]),
			"desk": self.residue.user("desk", ["Website Manager"]),
		}

	def contact_doc(self, name: str) -> dict:
		frappe.db.rollback()
		frappe.clear_document_cache(CONTACT, name)
		return json.loads(frappe.as_json(frappe.get_doc(CONTACT, name).as_dict()))

	def row_name(self, contact: str, table: str) -> str:
		return self.contact_doc(contact)[table][0]["name"]

	def snapshot(self, name: str) -> dict:
		frappe.db.rollback()
		frappe.clear_document_cache(CONTACT, name)
		doc = frappe.get_doc(CONTACT, name)
		return {
			"scalars": {f: doc.get(f) for f in sorted(SENSITIVE)},
			"tables": {t: contact_guard._sensitive_rows(doc, t) for t in contact_guard.SENSITIVE_ROWS},
		}

	# --- assertions -------------------------------------------------------------------------

	def denied(
		self,
		auth: dict[str, str],
		method: str,
		path: str,
		*,
		actor: str,
		name: str | None,
		fields: set[str] | None,
		status: int = 403,
		result_code: str = "protected_field",
		**kwargs: Any,
	) -> tuple[Any, Any]:
		corr = self.residue.correlation("sec02c")
		response = http(method, path, headers={**auth, **corr}, **kwargs)
		self.assertEqual(response.status, status, (method, path, response.body))
		row = self.assertOneDenialRow(
			corr["X-Correlation-ID"],
			actor=actor,
			outcome="denied",
			result_code=result_code,
			target_doctype=CONTACT,
		)
		self.assertEqual(row.target_name, name, (method, path, row))
		details = json.loads(row.details or "{}")
		if fields is not None:
			self.assertEqual(details.get("fields"), sorted(fields), (method, path, row))
		return response, row

	def allowed(self, auth: dict[str, str], method: str, path: str, status: int = 200, **kwargs: Any):
		corr = self.residue.correlation("sec02c-ok")
		response = http(method, path, headers={**auth, **corr}, **kwargs)
		self.assertEqual(response.status, status, (method, path, response.body))
		self.assertEqual(self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [], (method, path))
		return response


class TestNativeEntryPoints(ContactGuardTestCase):
	"""Criterion E: each native entry point refuses an unauthorized sensitive change (no mutation, one
	durable denial row naming the Contact and the field names) and accepts an authorized staff one."""

	def _cases(self, contact: str) -> list[tuple]:
		"""(label, method, path, kwargs, target name, refused fields, refusal status); built from the
		Contact's CURRENT state (the positive run changes it between cases)."""
		doc = self.contact_doc(contact)
		new_mail = _mail("forged")
		savedocs = json.loads(json.dumps(doc))
		savedocs["email_ids"][0]["email_id"] = new_mail
		saved = json.loads(json.dumps(doc))
		saved["first_name"] = unique("forged")
		phone_row = doc["phone_nos"][0]["name"]
		new_contact = {"doctype": CONTACT, "first_name": unique("forged")}
		child_phone = {
			"doctype": "Contact Phone",
			"parenttype": CONTACT,
			"parent": contact,
			"parentfield": "phone_nos",
			"phone": PHONE_3,
		}
		child_mail = {
			"parenttype": CONTACT,
			"parent": contact,
			"parentfield": "email_ids",
			"email_id": new_mail,
		}
		bulk = [{"doctype": CONTACT, "docname": contact, "last_name": unique("bulk")}]
		phones = [{"phone": PHONE_2, "is_primary_phone": 1, "is_primary_mobile_no": 1}]
		set_value = {"doctype": CONTACT, "name": contact, "fieldname": "middle_name", "value": unique("m")}
		v1_post = {"first_name": unique("forged"), "email_ids": [{"email_id": new_mail}]}
		return [
			(
				"desk savedocs (child row through the parent)",
				"POST",
				SAVEDOCS,
				{"data": {"doc": json.dumps(savedocs), "action": "Save"}},
				contact,
				{"email_id", "email_ids"},
				403,
			),
			(
				"REST v1 POST",
				"POST",
				"/api/resource/Contact",
				{"json_body": v1_post},
				None,
				{"first_name", "full_name", "email_id", "email_ids"},
				403,
			),
			(
				"REST v1 PUT",
				"PUT",
				f"/api/resource/Contact/{contact}",
				{"json_body": {"last_name": unique("put")}},
				contact,
				{"last_name", "full_name"},
				403,
			),
			(
				"REST v2 POST",
				"POST",
				"/api/v2/document/Contact",
				{"json_body": {"first_name": unique("forged")}},
				None,
				{"first_name", "full_name"},
				403,
			),
			(
				"REST v2 PUT (child rows through the parent)",
				"PUT",
				f"/api/v2/document/Contact/{contact}",
				{"json_body": {"phone_nos": phones}},
				contact,
				{"phone", "mobile_no", "phone_nos"},
				403,
			),
			(
				"frappe.client.insert",
				"POST",
				"/api/method/frappe.client.insert",
				{"data": {"doc": json.dumps(new_contact)}},
				None,
				{"first_name", "full_name"},
				403,
			),
			(
				"frappe.client.insert_many",
				"POST",
				"/api/method/frappe.client.insert_many",
				{"data": {"docs": json.dumps([{**new_contact, "first_name": unique("many")}])}},
				None,
				{"first_name", "full_name"},
				403,
			),
			(
				"frappe.client.save",
				"POST",
				"/api/method/frappe.client.save",
				{"data": {"doc": json.dumps(saved)}},
				contact,
				{"first_name", "full_name"},
				403,
			),
			(
				"frappe.client.set_value",
				"POST",
				"/api/method/frappe.client.set_value",
				{"data": set_value},
				contact,
				{"middle_name", "full_name"},
				403,
			),
			(
				"frappe.client.bulk_update (HTTP 200, error swallowed)",
				"POST",
				"/api/method/frappe.client.bulk_update",
				{"data": {"docs": json.dumps(bulk)}},
				contact,
				{"last_name", "full_name"},
				200,
			),
			(
				"frappe.client.insert of a child row (through the parent)",
				"POST",
				"/api/method/frappe.client.insert",
				{"data": {"doc": json.dumps(child_phone)}},
				contact,
				{"phone_nos"},
				403,
			),
			(
				"direct child REST v1 POST Contact Email",
				"POST",
				"/api/resource/Contact Email",
				{"json_body": child_mail},
				contact,
				{"email_ids"},
				403,
			),
			(
				"direct child REST v1 PUT Contact Phone",
				"PUT",
				f"/api/resource/Contact Phone/{phone_row}",
				{"json_body": {"phone": PHONE_2}},
				contact,
				{"phone_nos"},
				403,
			),
			(
				"direct child REST v1 DELETE Dynamic Link (Customer link)",
				"DELETE",
				f"/api/resource/Dynamic Link/{doc['links'][0]['name']}",
				{},
				contact,
				{"links"},
				403,
			),
			(
				"direct child REST v2 DELETE Contact Phone (through the parent)",
				"DELETE",
				f"/api/v2/document/Contact Phone/{phone_row}",
				{},
				contact,
				{"phone", "mobile_no", "phone_nos"},
				403,
			),
		]

	def test_unauthorized_owner_refused_on_every_entry_point(self) -> None:
		"""A role-less owner principal OWNS the Contact (native owner-only permission passes)."""
		owner = self.principals()["owner"]
		contact = self.make_contact(owner.user)
		before = self.snapshot(contact)
		count = frappe.db.count(CONTACT)
		for label, method, path, kwargs, name, fields, status in self._cases(contact):
			with self.subTest(label):
				response, _row = self.denied(
					owner.auth, method, path, actor=owner.user, name=name, fields=fields, status=status, **kwargs
				)
				if status == 200:  # bulk_update reports the refusal inside the body
					self.assertEqual(len(response.message["failed_docs"]), 1, response.body)
		self.assertEqual(self.snapshot(contact), before)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(CONTACT), count)

	def test_ai_role_holders_are_declined_before_the_guard(self) -> None:
		"""The AI service roles never reach the guard over HTTP: the central gate
		(``boundary.decline_non_app_request``) answers 403 before dispatch on every entry point above, also
		``bulk_update`` (HTTP 200 for the owner, whose refusal is swallowed into the body), and nothing is
		written. The guard itself is exercised by the role-less ``owner`` principal in ``test_unauthorized_owner_refused_on_every_entry_point``."""
		ai = self.principals()["ai"]
		runtime = self.residue.user("runtime", ["AI Trusted Runtime"])
		contact = self.make_contact(ai.user)
		before = self.snapshot(contact)
		count = frappe.db.count(CONTACT)
		for who in (ai, runtime):
			for label, method, path, kwargs, _name, _fields, _status in self._cases(contact):
				with self.subTest((who.user, label)):
					response = http(method, path, headers={**who.auth, **self.residue.correlation("gate")}, **kwargs)
					self.assertEqual(response.status, 403, (method, path, response.body))
		self.assertEqual(self.snapshot(contact), before)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(CONTACT), count)
		# A request whose target the native-denial audit recognises is audited through that existing
		# helper: one ``permission_denied`` row naming the Contact (the guard's field names do not apply).
		self.denied(
			ai.auth,
			"PUT",
			f"/api/resource/Contact/{contact}",
			actor=ai.user,
			name=contact,
			fields=None,
			result_code="permission_denied",
			json_body={"last_name": unique("put")},
		)

	def test_authorized_staff_and_administrator_succeed_on_every_entry_point(self) -> None:
		"""Sales User (native create/write through a staff role) on a Contact it does NOT own;
		Administrator for the v1 child-row delete (Sales User has no native delete on Contact)."""
		sales = self.principals()["sales"]
		contact = self.make_contact()
		labels = [case[0] for case in self._cases(contact)]
		for label in labels:
			_l, method, path, kwargs, _name, _fields, _status = next(
				case for case in self._cases(contact) if case[0] == label
			)
			if method == "DELETE" and path.startswith("/api/resource/"):
				continue  # v1 child delete needs native delete on Contact: Administrator below
			with self.subTest(label):
				response = self.allowed(
					sales.auth, method, path, status=202 if method == "DELETE" else 200, **kwargs
				)
				if "bulk_update" in path:
					self.assertEqual(response.message["failed_docs"], [], response.body)
		admin = self.admin_auth()
		self.allowed(admin, "DELETE", f"/api/resource/Dynamic Link/{self.row_name(contact, 'links')}", 202)
		frappe.db.rollback()
		self.assertNotIn(CUSTOMER, [r.link_name for r in frappe.get_doc(CONTACT, contact).links])
		self.allowed(admin, "PUT", f"/api/resource/Contact/{contact}", json_body={"last_name": "Admin"})
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(CONTACT, contact, "last_name"), "Admin")

	def test_rename_and_merge(self) -> None:
		"""Criterion D: rename/merge bypass validate; before_rename refuses them for the owner-only
		principal (frappe.client.rename_doc, update_document_title, merge). Staff may rename (Sales
		User); a merge deletes the old Contact (frappe/model/rename_doc.py), so it also needs native
		delete: Sales User is refused by Frappe itself, Agent Manager (Helpdesk create/write/delete)
		merges."""
		users = self.principals()
		owner, sales, manager = users["owner"], users["sales"], users["agent_manager"]
		contact, other = self.make_contact(owner.user), self.make_contact(owner.user)
		renamed = f"{contact}-renamed"
		cases = (
			(
				"/api/method/frappe.client.rename_doc",
				{"doctype": CONTACT, "old_name": contact, "new_name": renamed},
				"protected_field_rename",
			),
			(
				"/api/method/frappe.model.rename_doc.update_document_title",
				{"doctype": CONTACT, "docname": contact, "name": renamed},
				"protected_field_rename",
			),
			(
				"/api/method/frappe.client.rename_doc",
				{"doctype": CONTACT, "old_name": contact, "new_name": other, "merge": True},
				"protected_field_merge",
			),
		)
		for path, data, reason in cases:
			_response, row = self.denied(
				owner.auth, "POST", path, actor=owner.user, name=contact, fields={"name"}, json_body=data
			)
			self.assertEqual(row.reason, reason)
		frappe.db.rollback()
		self.assertTrue(frappe.db.exists(CONTACT, contact))
		self.assertTrue(frappe.db.exists(CONTACT, other))

		rename = {"doctype": CONTACT, "old_name": contact, "new_name": renamed}
		response = self.allowed(sales.auth, "POST", "/api/method/frappe.client.rename_doc", json_body=rename)
		self.assertEqual(response.message, renamed)
		merge = {"doctype": CONTACT, "old_name": renamed, "new_name": other, "merge": True}
		self.denied(
			sales.auth,
			"POST",
			"/api/method/frappe.client.rename_doc",
			actor=sales.user,
			name=None,  # FND-02 form targets read ``name``/``dn``; rename_doc sends ``old_name``
			fields=None,
			result_code="permission_denied",
			json_body=merge,
		)
		merged = self.allowed(manager.auth, "POST", "/api/method/frappe.client.rename_doc", json_body=merge)
		self.assertEqual(merged.message, other)
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists(CONTACT, renamed))

	def test_mcp_document_tools(self) -> None:
		"""Criterion E: /api/v2/mcp ``create_document`` / ``update_document`` (desk users only). The
		guard's refusal is an HTTP 200 tool error and is still audited; a Sales User succeeds. A desk
		user without a Contact role is refused a create; a Helpdesk Agent is refused an edit of a Contact
		it owns."""
		users = self.principals()
		agent, sales, desk = users["agent"], users["sales"], users["desk"]
		previous = frappe.db.get_single_value("System Settings", "enable_mcp")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("System Settings", "enable_mcp", previous)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()
		owned = self.make_contact(agent.user)
		accept = {"Accept": "application/json"}

		refusals = (
			(
				desk,
				_mcp_call("create_document", {"doctype": CONTACT, "data": {"first_name": unique("mcp")}}),
				None,
				{"first_name", "full_name"},
			),
			(
				agent,
				_mcp_call(
					"update_document", {"doctype": CONTACT, "name": owned, "data": {"last_name": "Mcp"}}
				),
				owned,
				{"last_name", "full_name"},
			),
		)
		for caller, body, name, fields in refusals:
			response, _row = self.denied(
				{**caller.auth, **accept},
				"POST",
				MCP,
				actor=caller.user,
				name=name,
				fields=fields,
				status=200,
				json_body=body,
			)
			self.assertTrue(response.body["result"]["isError"], response.body)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(CONTACT, owned, "last_name"), "Guard")

		for body in (
			_mcp_call("create_document", {"doctype": CONTACT, "data": {"first_name": unique("mcp")}}),
			_mcp_call("update_document", {"doctype": CONTACT, "name": owned, "data": {"last_name": "Ok"}}),
		):
			response = self.allowed({**sales.auth, **accept}, "POST", MCP, json_body=body)
			self.assertFalse(response.body["result"]["isError"], response.body)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(CONTACT, owned, "last_name"), "Ok")

	def test_crm_and_helpdesk_contact_apis(self) -> None:
		"""Criteria E/F: crm.api.contact.create_new / set_as_primary and helpdesk.api.contact
		.create_contact / edit_contact keep working for native staff (Sales User, Agent Manager) and
		refuse the owner-only principal (guard refusal, or Frappe's own 403 - audited too)."""
		users = self.principals()
		owner, sales, manager = users["owner"], users["sales"], users["agent_manager"]
		owned = self.make_contact(owner.user, emails=2)
		second = self.contact_doc(owned)["email_ids"][1]["email_id"]
		before = self.snapshot(owned)
		self.denied(
			owner.auth,
			"POST",
			f"{CRM}.create_new",
			actor=owner.user,
			name=owned,
			fields={"email_ids"},
			data={"contact": owned, "field": "email", "value": _mail("crm")},
		)
		self.denied(
			owner.auth,
			"POST",
			f"{CRM}.set_as_primary",
			actor=owner.user,
			name=owned,
			fields={"email_id", "email_ids"},
			data={"contact": owned, "field": "email", "value": second},
		)
		self.denied(
			owner.auth,
			"POST",
			f"{HELPDESK}.create_contact",
			actor=owner.user,
			name=None,
			fields={"first_name", "full_name", "email_id", "email_ids"},
			json_body={"doc": {"first_name": unique("hd"), "email": _mail("hd")}},
		)
		# edit_contact checks doctype-level write first: Frappe's own 403 (the owner-only rule grants
		# none), audited as a native permission-layer denial on the named Contact (no field list).
		self.denied(
			owner.auth,
			"POST",
			f"{HELPDESK}.edit_contact",
			actor=owner.user,
			name=owned,
			fields=None,
			result_code="permission_denied",
			json_body={"name": owned, "doc": {"first_name": unique("hd")}},
		)
		self.assertEqual(self.snapshot(owned), before)

		# Positive (F): Sales User through CRM, Agent Manager through Helpdesk, on staff-owned records.
		contact = self.make_contact()
		add_phone = {"contact": contact, "field": "phone", "value": PHONE_2}
		self.allowed(sales.auth, "POST", f"{CRM}.create_new", data=add_phone)
		promote = {"contact": contact, "field": "mobile_no", "value": PHONE_2}
		self.allowed(sales.auth, "POST", f"{CRM}.set_as_primary", data=promote)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(CONTACT, contact, "mobile_no"), PHONE_2)

		mail, promoted = _mail("hd"), _mail("hd2")
		new = {"first_name": unique("hd"), "last_name": "Hd", "email": mail, "phone": PHONE}
		created = self.allowed(
			manager.auth, "POST", f"{HELPDESK}.create_contact", json_body={"doc": new}
		).message
		emails = [{"email_id": mail, "is_primary": 0}, {"email_id": promoted, "is_primary": 1}]
		self.allowed(
			manager.auth,
			"POST",
			f"{HELPDESK}.edit_contact",
			json_body={"name": created, "doc": {"email_ids": emails}},
		)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(CONTACT, created, "email_id"), promoted)

	def test_helpdesk_agent_native_create_preserved_edits_refused(self) -> None:
		"""Owner requirement "preserve native Helpdesk staff permissions": Helpdesk 16.1.0 lets every
		agent create a Contact (helpdesk.api.contact.create_contact checks only doctype-level create,
		which the All role grants; Frappe never limits create to owners), so a plain ``Agent`` still
		creates Contacts with name, e-mail, phone and a Customer link. Editing is not widened: the
		agent's own Contact refuses sensitive edits, child-row additions and renames."""
		agent = self.principals()["agent"]
		mail = _mail("agent")
		new = {"first_name": unique("agent"), "last_name": "Hd", "email": mail, "phone": PHONE}
		created = self.allowed(
			agent.auth, "POST", f"{HELPDESK}.create_contact", json_body={"doc": new}
		).message
		v1 = {
			"first_name": unique("agentv1"),
			"email_ids": [{"email_id": _mail("agentv1"), "is_primary": 1}],
			"links": [{"link_doctype": "Customer", "link_name": CUSTOMER}],
		}
		v1_name = self.allowed(agent.auth, "POST", "/api/resource/Contact", json_body=v1).body["data"]["name"]
		frappe.db.rollback()
		doc = frappe.get_doc(CONTACT, created)
		self.assertEqual((doc.owner, doc.email_id, doc.phone), (agent.user, mail, PHONE))
		self.assertIn(CUSTOMER, [r.link_name for r in frappe.get_doc(CONTACT, v1_name).links])

		before = self.snapshot(created)
		self.denied(
			agent.auth,
			"PUT",
			f"/api/resource/Contact/{created}",
			actor=agent.user,
			name=created,
			fields={"last_name", "full_name"},
			json_body={"last_name": unique("edit")},
		)
		child = {"parenttype": CONTACT, "parent": created, "parentfield": "email_ids", "email_id": _mail("x")}
		self.denied(
			agent.auth,
			"POST",
			"/api/resource/Contact Email",
			actor=agent.user,
			name=created,
			fields={"email_ids"},
			json_body=child,
		)
		rename = {"doctype": CONTACT, "old_name": created, "new_name": f"{created}-renamed"}
		self.denied(
			agent.auth,
			"POST",
			"/api/method/frappe.client.rename_doc",
			actor=agent.user,
			name=created,
			fields={"name"},
			json_body=rename,
		)
		# Helpdesk's own edit path checks doctype-level write first: native 403 for a plain agent.
		self.denied(
			agent.auth,
			"POST",
			f"{HELPDESK}.edit_contact",
			actor=agent.user,
			name=created,
			fields=None,
			result_code="permission_denied",
			json_body={"name": created, "doc": {"first_name": unique("hd")}},
		)
		self.assertEqual(self.snapshot(created), before)


class TestLinkOrderAndChildTransitions(ContactGuardTestCase):
	"""Order and position are identifying: ``verification.customer_of`` and ``Contact.autoname`` take
	the FIRST Customer link, so reordering links, or moving a child row (``idx`` / ``parent``), is a
	sensitive change exactly like editing a value (docs/12 §1.6)."""

	OTHER = "Demo Clinic - Patient B"

	def two_links(self, owner: str | None = None) -> str:
		contact = self.make_contact(owner)
		frappe.db.rollback()
		doc = frappe.get_doc(CONTACT, contact)
		doc.append("links", {"link_doctype": "Customer", "link_name": self.OTHER})
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		return contact

	def link_names(self, contact: str) -> list[str]:
		frappe.db.rollback()
		return [r.link_name for r in frappe.get_doc(CONTACT, contact).links]

	def test_reordering_links_by_a_parent_save_is_refused_for_an_unauthorized_owner(self) -> None:
		owner = self.principals()["owner"]
		contact = self.two_links(owner.user)
		order = self.link_names(contact)
		self.assertEqual(order, [CUSTOMER, self.OTHER])
		doc = self.contact_doc(contact)
		doc["links"] = list(reversed(doc["links"]))
		self.denied(
			owner.auth,
			"PUT",
			f"/api/resource/Contact/{contact}",
			actor=owner.user,
			name=contact,
			fields={"links"},
			json_body={"links": doc["links"]},
		)
		self.assertEqual(self.link_names(contact), order)

	def test_swapped_idx_with_the_same_list_order_is_refused_and_untouched_saves_are_not(self) -> None:
		"""Frappe keeps a truthy client ``idx`` on a parent save and ``customer_of`` orders by ``idx``:
		keeping the list order but swapping ``idx`` changes the first Customer."""
		owner = self.principals()["owner"]
		contact = self.two_links(owner.user)
		order = self.link_names(contact)
		doc = self.contact_doc(contact)
		swapped = [{**r, "idx": 3 - r["idx"]} for r in doc["links"]]  # [A, B] listed, idx 2 and 1
		self.denied(
			owner.auth,
			"PUT",
			f"/api/resource/Contact/{contact}",
			actor=owner.user,
			name=contact,
			fields={"links"},
			json_body={"links": swapped},
		)
		self.assertEqual(self.link_names(contact), order)
		# Untouched saves still compare equal: the unchanged rows as read, and rows without any idx.
		self.allowed(owner.auth, "PUT", f"/api/resource/Contact/{contact}", json_body={"links": doc["links"]})
		bare = [{k: v for k, v in r.items() if k != "idx"} for r in doc["links"]]
		self.allowed(owner.auth, "PUT", f"/api/resource/Contact/{contact}", json_body={"links": bare})
		self.assertEqual(self.link_names(contact), order)

	def test_equal_idx_tie_is_refused(self) -> None:
		owner = self.principals()["owner"]
		contact = self.two_links(owner.user)
		doc = self.contact_doc(contact)
		tied = [{**r, "idx": 1} for r in doc["links"]]
		self.denied(
			owner.auth,
			"PUT",
			f"/api/resource/Contact/{contact}",
			actor=owner.user,
			name=contact,
			fields={"links"},
			json_body={"links": tied},
		)

	def test_reordering_emails_or_phones_is_also_refused(self) -> None:
		"""Sibling of the links case: the primary row / first row decides ``email_id`` and ``phone``."""
		owner = self.principals()["owner"]
		contact = self.make_contact(owner.user, emails=2)
		doc = self.contact_doc(contact)
		self.denied(
			owner.auth,
			"PUT",
			f"/api/resource/Contact/{contact}",
			actor=owner.user,
			name=contact,
			fields={"email_ids"},
			json_body={"email_ids": list(reversed(doc["email_ids"]))},
		)

	def test_direct_child_idx_change_is_refused_and_authorized_staff_succeeds(self) -> None:
		owner, sales = self.principals()["owner"], self.principals()["sales"]
		contact = self.two_links(owner.user)
		order = self.link_names(contact)
		row = self.row_name(contact, "links")
		self.denied(
			owner.auth,
			"PUT",
			f"/api/resource/Dynamic Link/{row}",
			actor=owner.user,
			name=contact,
			fields={"links"},
			json_body={"idx": 2},
		)
		self.assertEqual(self.link_names(contact), order)
		self.allowed(sales.auth, "PUT", f"/api/resource/Dynamic Link/{row}", json_body={"idx": 2})

	def test_direct_child_move_to_another_contact_guards_both_parents(self) -> None:
		owner = self.principals()["owner"]
		old = self.two_links(owner.user)
		new = self.make_contact(owner.user)  # the owner principal owns both: only the guard can refuse
		row = self.row_name(old, "links")
		self.denied(
			owner.auth,
			"PUT",
			f"/api/resource/Dynamic Link/{row}",
			actor=owner.user,
			name=new,  # the new parent is checked first, then the one the row is leaving
			fields={"links"},
			json_body={"parent": new},
		)
		self.assertEqual(len(self.link_names(old)), 2)
		self.assertEqual(self.link_names(new), [CUSTOMER])

	def test_move_out_of_a_contact_the_actor_may_not_change_is_refused_on_the_old_parent(self) -> None:
		"""Authorized on the NEW parent only: moving a row OUT of the old Contact is still a change of
		the old Contact's identifying rows, so the old parent must refuse."""
		old = self.two_links()
		new = self.make_contact()
		row = self.row_name(old, "links")
		with patch.object(
			contact_guard, "is_authorized_staff", side_effect=lambda doc, ptype, user=None: doc.name == new
		):
			with self.assertRaises(ContactFieldProtected):
				child = frappe.get_doc("Dynamic Link", row)
				child._doc_before_save = frappe.get_doc("Dynamic Link", row)  # what a save loads
				child.parent = new
				contact_guard.validate_contact_child(child)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Dynamic Link", row, "parent"), old)


class TestRowIdentity(ContactGuardTestCase):
	"""Frappe's ``update_child_table`` deletes the parent's rows whose ``name`` is absent from the save, then
	``UPDATE``s each submitted row by ``name`` alone (no parent filter, no insert unless ``__islocal``):
	row names are identity, so duplicate, foreign, fabricated or falsely-new names are refused."""

	def setUp(self) -> None:
		super().setUp()
		self.owner = self.principals()["owner"]
		self.sales = self.principals()["sales"]

	def pair(self) -> tuple[str, str]:
		"""(attacker Contact owned by the owner principal with two Customer links and two e-mails, victim)."""
		attacker = self.make_contact(self.owner.user, emails=2)
		frappe.db.rollback()
		doc = frappe.get_doc(CONTACT, attacker)
		doc.append("links", {"link_doctype": "Customer", "link_name": "Demo Clinic - Patient B"})
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		return attacker, self.make_contact()

	def victim_rows(self, victim: str) -> list[tuple]:
		frappe.db.rollback()
		return sorted(
			tuple(frappe.db.get_value("Dynamic Link", r.name, ["name", "parent", "link_doctype", "link_name"]))
			for r in frappe.get_doc(CONTACT, victim).links
		)

	def refused(self, who, attacker: str, table: str, rows: list[dict]) -> None:
		_response, row = self.denied(
			who.auth,
			"PUT",
			f"/api/resource/Contact/{attacker}",
			actor=who.user,
			name=attacker,
			fields={table},
			json_body={table: rows},
		)
		self.assertEqual(row.reason, "protected_row_identity")  # isolates the new check

	def test_duplicate_row_names_are_refused(self) -> None:
		attacker, _victim = self.pair()
		before = self.snapshot(attacker)
		for table in ("links", "email_ids"):
			rows = self.contact_doc(attacker)[table]
			dup = [rows[0], {**rows[1], "name": rows[0]["name"]}]
			with self.subTest(table):
				self.refused(self.owner, attacker, table, dup)
				self.assertEqual(self.snapshot(attacker), before)

	def test_a_foreign_contacts_row_name_is_refused_even_for_staff(self) -> None:
		attacker, victim = self.pair()
		victim_before = self.victim_rows(victim)
		vrow = self.contact_doc(victim)["links"][0]
		rows = self.contact_doc(attacker)["links"]
		customer = {**rows[1], "name": vrow["name"]}  # same values and idx as the original second row
		other = {**vrow, "link_doctype": "User", "link_name": "Administrator", "idx": 3}
		for who in (self.owner, self.sales):
			for label, forged in (("customer link", [rows[0], customer]), ("non-customer link", [*rows, other])):
				with self.subTest((who.user, label)):
					self.refused(who, attacker, "links", forged)
					self.assertEqual(self.victim_rows(victim), victim_before)
					self.assertEqual(self.link_names(attacker), ["Demo Clinic - Patient A", "Demo Clinic - Patient B"])

	def link_names(self, contact: str) -> list[str]:
		frappe.db.rollback()
		return [r.link_name for r in frappe.get_doc(CONTACT, contact).links]

	def test_fabricated_name_and_false_islocal_are_refused(self) -> None:
		attacker, _victim = self.pair()
		before = self.snapshot(attacker)
		rows = self.contact_doc(attacker)["links"]
		for label, forged in (
			("fabricated", [rows[0], {**rows[1], "name": "fabricated0001"}]),
			("islocal", [rows[0], {**rows[1], "__islocal": 1}]),
		):
			with self.subTest(label):
				self.refused(self.owner, attacker, "links", forged)
				self.assertEqual(self.snapshot(attacker), before)

	def test_a_client_named_new_row_with_an_existing_name_under_any_parent_is_refused(self) -> None:
		"""``__islocal`` + a name that exists in the child table under ANY parent: refused before any write,
		also through ``frappe.client.bulk_update`` (which swallows a duplicate-key error per item without
		rolling back, so the row deletes would otherwise commit)."""
		attacker, victim = self.pair()
		before = self.snapshot(attacker)
		victim_before = self.victim_rows(victim)
		vrow = self.contact_doc(victim)["links"][0]
		rows = self.contact_doc(attacker)["links"]
		plain = [rows[0], {**rows[1], "name": vrow["name"], "__islocal": 1}]
		# ``__temporary_name`` is client-controllable (``Document.update`` copies it): forging it must not
		# skip the check.
		marked = [rows[0], {**plain[1], "__temporary_name": "x"}]
		for who, forged in ((w, f) for w in (self.owner, self.sales) for f in (plain, marked)):
			with self.subTest((who.user, "marker" if forged is marked else "plain")):
				self.refused(who, attacker, "links", forged)
				corr = self.residue.correlation("bulk")
				response = http(
					"POST",
					"/api/method/frappe.client.bulk_update",
					headers={**who.auth, **corr},
					json_body={"docs": json.dumps([{"doctype": CONTACT, "docname": attacker, "links": forged}])},
				)
				self.assertEqual(response.status, 200, response.body)
				self.assertEqual(len(response.message["failed_docs"]), 1, response.body)
				self.assertEqual(self.snapshot(attacker), before)
				self.assertEqual(self.victim_rows(victim), victim_before)

	def test_a_direct_child_write_with_a_foreign_body_name_changes_nothing_of_the_victim(self) -> None:
		attacker, victim = self.pair()
		victim_before = self.victim_rows(victim)
		vrow = self.contact_doc(victim)["links"][0]
		own = self.contact_doc(attacker)["links"][0]
		response = http(
			"PUT",
			f"/api/resource/Dynamic Link/{own['name']}",
			headers=self.owner.auth,
			json_body={"name": vrow["name"], "link_name": "Demo Clinic - Patient C"},
		)
		self.assertNotEqual(response.status, 200, response.body)
		self.assertEqual(self.victim_rows(victim), victim_before)

	def test_legitimate_saves_still_work(self) -> None:
		attacker, _victim = self.pair()
		rows = self.contact_doc(attacker)["links"]
		# untouched as-read payload and a payload without idx / name keys of nothing sensitive
		self.allowed(self.owner.auth, "PUT", f"/api/resource/Contact/{attacker}", json_body={"links": rows})
		self.allowed(
			self.owner.auth,
			"PUT",
			f"/api/resource/Contact/{attacker}",
			json_body={"links": [{k: v for k, v in r.items() if k != "idx"} for r in rows]},
		)
		# a new non-Customer row (not sensitive) by the owner; a new Customer row and a removal by staff
		extra = {"link_doctype": "User", "link_name": "Administrator"}
		self.allowed(self.owner.auth, "PUT", f"/api/resource/Contact/{attacker}", json_body={"links": [*rows, extra]})
		self.allowed(
			self.sales.auth,
			"PUT",
			f"/api/resource/Contact/{attacker}",
			json_body={"links": [*rows, {"link_doctype": "Customer", "link_name": "Demo Clinic - Patient C"}]},
		)
		self.allowed(self.sales.auth, "PUT", f"/api/resource/Contact/{attacker}", json_body={"links": rows[:1]})
		self.assertEqual(self.link_names(attacker), ["Demo Clinic - Patient A"])

	def test_legitimate_new_rows_with_frappe_or_desk_names_are_not_refused(self) -> None:
		"""Names a desk form invents for new rows (``new-<doctype>-<hash>``), rows without a name (REST),
		a new Contact with children (REST insert) and ``copy_doc`` of a Contact are not name collisions."""
		attacker, _victim = self.pair()
		doc = self.contact_doc(attacker)
		desk = json.loads(json.dumps(doc))
		desk["links"].append(
			{
				"doctype": "Dynamic Link",
				"name": "new-dynamic-link-abc123",
				"__islocal": 1,
				"parentfield": "links",
				"parenttype": CONTACT,
				"link_doctype": "Customer",
				"link_name": "Demo Clinic - Patient C",
				"idx": 3,
			}
		)
		self.allowed(
			self.sales.auth, "POST", SAVEDOCS, data={"doc": json.dumps(desk), "action": "Save"}
		)
		created = self.allowed(
			self.sales.auth,
			"POST",
			"/api/resource/Contact",
			json_body={
				"first_name": unique("fnd02-new"),
				"email_ids": [{"email_id": _mail("n1")}],
				"links": [{"link_doctype": "Customer", "link_name": CUSTOMER}],
			},
		)
		self.assertTrue(created.body["data"]["email_ids"][0]["name"])
		frappe.db.rollback()
		frappe.set_user(self.sales.user)
		try:
			copy = frappe.copy_doc(frappe.get_doc(CONTACT, attacker))
			copy.first_name = unique("fnd02-copy")
			for row in copy.email_ids:
				row.email_id = _mail("copy")
			copy.insert()
			frappe.db.commit()
		finally:
			frappe.set_user("Administrator")


class TestReservedFieldsAndSpoofing(ContactGuardTestCase):
	def test_ai_operation_is_reserved_to_the_trusted_profile_path(self) -> None:
		principals = self.principals()
		owner, sales = principals["owner"], principals["sales"]
		contact = self.make_contact(owner.user)
		for who in (owner, sales):
			self.denied(
				who.auth,
				"PUT",
				f"/api/resource/Contact/{contact}",
				actor=who.user,
				name=contact,
				fields={"ai_operation"},
				json_body={"ai_operation": "FORGED-OP"},
			)
		frappe.db.rollback()
		self.assertFalse(frappe.db.get_value(CONTACT, contact, "ai_operation"))
		# the trusted profile path still sets it
		doc = frappe.get_doc(CONTACT, contact)
		contact_guard.mark_profile_update(doc, "corr-owner-op")
		doc.ai_operation = "trusted-op"
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value(CONTACT, contact, "ai_operation"), "trusted-op")

	def test_a_spoofed_owner_or_name_persists_nothing_on_the_victim(self) -> None:
		owner = self.principals()["owner"]
		victim = self.make_contact()
		own = self.make_contact(owner.user)
		victim_doc = self.contact_doc(victim)
		before = (victim_doc["owner"], victim_doc["modified"], victim_doc["last_name"])
		# (i) frappe.client.save of someone else's Contact with a spoofed owner
		spoofed = {**victim_doc, "owner": owner.user, "last_name": "Spoofed"}
		response = http(
			"POST",
			"/api/method/frappe.client.save",
			headers=owner.auth,
			json_body={"doc": json.dumps(spoofed)},
		)
		self.assertGreaterEqual(response.status, 400, response.body)
		# (ii) a PUT to the actor's own Contact with body name = victim (and the victim's modified)
		response = http(
			"PUT",
			f"/api/resource/Contact/{own}",
			headers=owner.auth,
			json_body={"name": victim, "modified": victim_doc["modified"], "last_name": "Spoofed"},
		)
		after = self.contact_doc(victim)
		self.assertEqual((after["owner"], after["modified"], after["last_name"]), before)


class TestPolicy(ContactGuardTestCase):
	def test_native_roles_with_contact_write(self) -> None:
		"""Which pinned-site roles hold Contact write through a non-owner-only rule (verified, not
		assumed): the guard's rule 1 reads exactly these from Contact's (Custom) DocPerms."""
		perms = frappe.get_meta(CONTACT).permissions
		writers = {p.role for p in perms if p.write and not p.if_owner and not p.permlevel}
		self.assertTrue({"System Manager", "Sales User", "Sales Manager", "Agent Manager"} <= writers)
		self.assertNotIn("Agent", writers)  # Helpdesk Agent: read-only on Contact
		self.assertNotIn("All", writers)  # the automatic All role: owner-only
		self.assertNotIn(AI_RECEPTIONIST, writers)
		self.assertIn("Contact", boundary.NATIVE_AUDITED_DOCTYPES)

	def test_guard_grants_nothing_native_permissions_do_not(self) -> None:
		"""Non-sensitive saves follow native permissions only: the owner-only principal may change a
		non-sensitive field of its own Contact; a Helpdesk Agent (read-only) is refused by Frappe on
		another user's Contact (403, audited as a native permission-layer denial); Guest likewise."""
		users = self.principals()
		owner, agent = users["owner"], users["agent"]
		owned, other = self.make_contact(owner.user), self.make_contact()
		self.allowed(owner.auth, "PUT", f"/api/resource/Contact/{owned}", json_body={"designation": "Tester"})
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(CONTACT, owned, "designation"), "Tester")
		for auth, actor in ((agent.auth, agent.user), ({}, "Guest")):
			self.denied(
				auth,
				"PUT",
				f"/api/resource/Contact/{other}",
				actor=actor,
				name=other,
				fields=None,
				result_code="permission_denied",
				json_body={"designation": "Nope"},
			)
		frappe.db.rollback()
		self.assertFalse(frappe.db.get_value(CONTACT, other, "designation"))

	def test_denial_row_names_fields_never_values_and_survives_rollback(self) -> None:
		"""Criterion I: one row, written in its own transaction after Frappe rolled the request back,
		read from a separate connection; field names only - the submitted values appear nowhere."""
		owner = self.principals()["owner"]
		contact = self.make_contact(owner.user)
		marker_mail, marker_name = _mail("marker"), unique("marker")
		corr = self.residue.correlation("values")
		body = {"first_name": marker_name, "email_ids": [{"email_id": marker_mail, "is_primary": 1}]}
		response = http(
			"PUT", f"/api/resource/Contact/{contact}", headers={**owner.auth, **corr}, json_body=body
		)
		self.assertEqual(response.status, 403, response.body)
		rows = in_new_connection(
			lambda: frappe.get_all(
				"AI Action Log", filters={"correlation_id": corr["X-Correlation-ID"]}, fields=["*"]
			)
		)
		self.assertEqual(len(rows), 1, rows)
		row = rows[0]
		self.assertEqual((row.actor, row.target_doctype, row.target_name), (owner.user, CONTACT, contact))
		self.assertEqual((row.result_code, row.reason), ("protected_field", "protected_field_change"))
		fields = json.loads(row.details)["fields"]
		self.assertEqual(fields, ["email_id", "email_ids", "first_name", "full_name"])
		dumped = frappe.as_json(row)
		for value in (marker_mail, marker_name):
			self.assertNotIn(value, dumped)
		self.assertNotIn(marker_mail, json.dumps(response.body))  # the error names fields, not values
		frappe.db.rollback()
		self.assertNotEqual(frappe.db.get_value(CONTACT, contact, "first_name"), marker_name)
		logs = frappe.get_all("Error Log", filters={"error": ["like", f"%{marker_mail}%"]}, pluck="name")
		self.assertEqual(logs, [])


class TestTrustedAndAutomationPaths(ContactGuardTestCase):
	def test_system_automation_still_creates_contacts(self) -> None:
		"""Criterion B(2)/F: native automation (ignore_permissions, Communication auto-create) creates
		contacts with sensitive fields even when the session user is the AI principal."""
		ai = self.principals()["ai"]
		auto_mail = _mail("comm")
		frappe.set_user(ai.user)
		try:
			doc = frappe.get_doc(
				{"doctype": CONTACT, "first_name": unique("auto"), "email_ids": [{"email_id": _mail("auto")}]}
			).insert(ignore_permissions=True)
			created = get_contacts([auto_mail], auto_create_contact=True)
		finally:
			frappe.set_user("Administrator")
		self.assertTrue(frappe.db.exists(CONTACT, doc.name))
		self.assertEqual(len(created), 1)
		self.assertEqual(frappe.db.get_value(CONTACT, created[0], "email_id"), auto_mail)
		frappe.db.commit()

	def test_in_process_refusal_outside_a_request_is_not_audited(self) -> None:
		"""Criterion G: outside an HTTP request (background job, console) the change is refused but no
		denial row is written (after_request never runs); the recorded denial stays request-local."""
		ai = self.principals()["ai"]
		contact = self.make_contact(ai.user)
		frappe.set_user(ai.user)
		try:
			doc = frappe.get_doc(CONTACT, contact)
			doc.last_name = "Worker"
			with self.assertRaises(ContactFieldProtected):
				doc.save()
			recorded = dict(frappe.local.ai_protected_denial)
		finally:
			frappe.set_user("Administrator")
			frappe.local.ai_protected_denial = None
		frappe.db.rollback()
		self.assertEqual(recorded["fields"], ["full_name", "last_name"])
		self.assertEqual(frappe.db.count("AI Action Log", {"actor": ai.user}), 0)
		self.assertEqual(frappe.db.get_value(CONTACT, contact, "last_name"), "Guard")

	def test_trusted_profile_path_changes_only_display_name_and_preference(self) -> None:
		"""Criterion B(3) (SEC-02f contract): the flagged path may change first_name and
		contact_preference (and ai_operation), nothing else, whatever the caller or other flags."""
		ai = self.principals()["ai"]
		contact = self.make_contact()
		frappe.set_user(ai.user)
		try:
			doc = frappe.get_doc(CONTACT, contact)
			contact_guard.mark_profile_update(doc, "fnd02-corr-profile")
			doc.first_name = unique("display")
			doc.contact_preference = "Phone"
			doc.ai_operation = "fnd02-op"
			doc.save(ignore_permissions=True)

			doc = frappe.get_doc(CONTACT, contact)
			contact_guard.mark_profile_update(doc, "fnd02-corr-profile-2")
			doc.email_ids[0].email_id = _mail("profile")
			with self.assertRaises(ContactFieldProtected):
				doc.save(ignore_permissions=True)  # ignore_permissions does not widen the profile path
			self.assertEqual(frappe.local.ai_protected_denial["reason"], "protected_field_profile")
			frappe.local.ai_protected_denial = None

			new = frappe.get_doc({"doctype": CONTACT, "first_name": unique("profile")})
			contact_guard.mark_profile_update(new, "fnd02-corr-profile-3")
			with self.assertRaises(ContactFieldProtected):
				new.insert(ignore_permissions=True)
		finally:
			frappe.set_user("Administrator")
			frappe.local.ai_protected_denial = None
		self.assertEqual(frappe.db.get_value(CONTACT, contact, "contact_preference"), "Phone")
		frappe.db.rollback()

	def test_track_changes_and_updater_reference_in_version(self) -> None:
		"""Criterion H: Contact tracks changes (seeded Property Setter); an authorized staff edit leaves
		a Version row with actor, before/after and the correlation id (updater_reference)."""
		self.assertTrue(frappe.get_meta(CONTACT).track_changes)
		sales = self.principals()["sales"]
		contact = self.make_contact()
		frappe.set_user(sales.user)
		try:
			doc = frappe.get_doc(CONTACT, contact)
			doc.last_name = "Versioned"
			contact_guard.set_updater_reference(doc, "fnd02-corr-version")
			doc.save(ignore_version=False)  # tests default to ignore_version (frappe.in_test)
		finally:
			frappe.set_user("Administrator")
		frappe.db.commit()
		versions = frappe.get_all(
			"Version", filters={"ref_doctype": CONTACT, "docname": contact}, fields=["owner", "data"]
		)
		self.assertEqual(len(versions), 1, versions)
		data = json.loads(versions[0].data)
		self.assertEqual(versions[0].owner, sales.user)
		self.assertIn(["last_name", "Guard", "Versioned"], data["changed"])
		self.assertEqual(data["updater_reference"]["correlation_id"], "fnd02-corr-version")


class TestSeed(ContactGuardTestCase):
	def test_seed_inserts_once_and_never_overwrites(self) -> None:
		"""Criterion H: the Property Setter and both custom fields exist after install/migrate, a reseed
		changes nothing, and an operator edit survives a reseed."""
		before = {}
		for doctype, name in SEED_RECORDS:
			self.assertTrue(frappe.db.exists(doctype, name), name)
			before[name] = frappe.db.get_value(doctype, name, ["creation", "modified"])
		field_type = frappe.db.get_value("Custom Field", "Contact-contact_preference", "fieldtype")
		self.assertEqual(field_type, "Select")
		self.assertEqual(frappe.db.get_value("Custom Field", "Contact-ai_operation", "fieldtype"), "Data")
		setter = "Contact-main-track_changes"
		self.assertEqual(frappe.db.get_value("Property Setter", setter, "value"), "1")

		seeding.seed()
		for doctype, name in SEED_RECORDS:
			self.assertEqual(frappe.db.get_value(doctype, name, ["creation", "modified"]), before[name])
			self.assertEqual(frappe.db.count(doctype, {"name": name}), 1)

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_value("Custom Field", "Contact-ai_operation", "description", None)
			frappe.db.set_value("Property Setter", setter, "value", "1")
			frappe.db.commit()
			frappe.clear_cache(doctype=CONTACT)

		self.addCleanup(restore)
		frappe.db.set_value("Custom Field", "Contact-ai_operation", "description", "operator edit")
		frappe.db.set_value("Property Setter", setter, "value", "0")
		frappe.db.commit()
		seeding.seed()
		description = frappe.db.get_value("Custom Field", "Contact-ai_operation", "description")
		self.assertEqual(description, "operator edit")
		self.assertEqual(frappe.db.get_value("Property Setter", setter, "value"), "0")
