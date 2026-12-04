"""AUTO-02 chunk b: durable, deduplicated event identity (docs/12 §4.1, OC-12) on the pinned site.

Committing tests over Frappe's real WSGI application (tests/support.py ``http``): every request runs
on its own DB connection; ``Auto02Residue`` + ``Residue`` remove everything afterwards. Delivery is
disabled in this module (rows stay ``pending``); chunk c is proven in ``test_auto02_delivery``.
Expected identities are computed from the docs/12 §4.1 formula in ``auto02_support``.
"""

import hashlib
import hmac
import json
import re
import threading
import time
from unittest.mock import patch

import frappe
from frappe import deferred_insert as deferred_insert_module
from frappe.utils import now_datetime
from frappe.utils.password import get_decrypted_password

from ai_call_center import boundary, events, journal, sessions
from ai_call_center.api import testonly
from ai_call_center.boundary import AI_RECEPTIONIST, AIRequest, ProtectedRecordError
from ai_call_center.tests.auto02_support import (
	DELIVERY,
	EVENT_V1_KEYS,
	INJECTED_MARKER,
	RACE_MARKER,
	RESOLVED,
	TICKET,
	Auto02TestCase,
	RaceErrorLogs,
	expected_native_event_id,
)
from ai_call_center.tests.support import events_for, http, unique

PROBE_PATH = "/api/method/ai_call_center.api.testonly.journal_probe"


class TestNativeTicketResolved(Auto02TestCase):
	"""(a) + (b): one event per native resolve, on every native entry point in scope."""

	def test_each_native_entry_point_yields_exactly_one_event(self) -> None:
		staff = self.staff()

		def savedocs(ticket: str):
			frappe.db.rollback()
			doc = frappe.get_doc(TICKET, ticket).as_dict()
			doc["status"] = "Resolved"
			return http(
				"POST",
				"/api/method/frappe.desk.form.save.savedocs",
				headers=staff.auth,
				data={"doc": frappe.as_json(doc), "action": "Save"},
			)

		def rest_v1(ticket: str):
			return http(
				"PUT",
				f"/api/resource/{TICKET}/{ticket}",
				headers=staff.auth,
				json_body={"status": "Resolved"},
			)

		def rest_v2(ticket: str):
			return http(
				"PATCH",
				f"/api/v2/document/{TICKET}/{ticket}",
				headers=staff.auth,
				json_body={"status": "Resolved"},
			)

		def set_value(ticket: str):
			return self.resolve_set_value(staff.auth, ticket)

		def helpdesk_agent_ui(ticket: str):
			# helpdesk desk/src/components/ticket-agent/TicketHeader.vue:156 -> ticket.setValue.submit({status})
			# -> frappe-ui documentResource.js setValue: POST frappe.client.set_value {doctype, name, fieldname: {...}}
			return http(
				"POST",
				"/api/method/frappe.client.set_value",
				headers=staff.auth,
				json_body={"doctype": TICKET, "name": ticket, "fieldname": {"status": "Resolved"}},
			)

		for label, resolve in (
			("savedocs", savedocs),
			("rest-v1", rest_v1),
			("rest-v2", rest_v2),
			("set-value", set_value),
			("helpdesk-agent-ui", helpdesk_agent_ui),
		):
			ticket = self.auto.ticket(label)
			self.assertEqual(self.auto.deliveries(ticket), [], label)
			response = resolve(ticket)
			self.assertEqual(response.status, 200, (label, response.body))
			self.assertEqual(self.status(ticket), "Resolved", label)
			self.assertOneNativeResolved(ticket)

	def test_administrator_native_resolve_yields_one_event(self) -> None:
		admin = self.auto.admin_auth()
		ticket = self.auto.ticket("admin")
		response = http(
			"PUT", f"/api/resource/{TICKET}/{ticket}", headers=admin, json_body={"status": "Resolved"}
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertOneNativeResolved(ticket)

	def test_resave_without_transition_and_resolved_to_closed_yield_none(self) -> None:
		staff = self.staff()
		ticket = self.auto.ticket("resave")
		self.assertEqual(self.resolve_set_value(staff.auth, ticket).status, 200)
		first = self.assertOneNativeResolved(ticket)

		frappe.db.rollback()
		doc = frappe.get_doc(TICKET, ticket).as_dict()  # unchanged re-save through Desk
		response = http(
			"POST",
			"/api/method/frappe.desk.form.save.savedocs",
			headers=staff.auth,
			data={"doc": frappe.as_json(doc), "action": "Save"},
		)
		self.assertEqual(response.status, 200, response.body)
		subject = http(
			"PUT",
			f"/api/resource/{TICKET}/{ticket}",
			headers=staff.auth,
			json_body={"subject": unique("edited")},
		)
		self.assertEqual(subject.status, 200, subject.body)
		same = self.resolve_set_value(staff.auth, ticket)  # Resolved -> Resolved
		self.assertEqual(same.status, 200, same.body)
		closed = self.resolve_set_value(staff.auth, ticket, "Closed")  # same "Resolved" category
		self.assertEqual(closed.status, 200, closed.body)
		self.assertEqual([r.name for r in self.auto.deliveries(ticket)], [first.name])

	def test_reopen_then_resolve_yields_second_event_with_new_id(self) -> None:
		staff = self.staff()
		ticket = self.auto.ticket("reopen")
		self.assertEqual(self.resolve_set_value(staff.auth, ticket).status, 200)
		first = self.assertOneNativeResolved(ticket, 1)
		self.assertEqual(self.resolve_set_value(staff.auth, ticket, "Open").status, 200)
		self.assertEqual(len(self.auto.deliveries(ticket)), 1)  # reopening is not a §4 event here
		self.assertEqual(self.resolve_set_value(staff.auth, ticket).status, 200)
		second = self.assertOneNativeResolved(ticket, 2)
		self.assertNotEqual(first.name, second.name)


class TestNativeEventAtomicity(Auto02TestCase):
	"""(c) + (d): same transaction as the change; rollback, concurrency, import and AI-method paths."""

	def test_rollback_yields_no_event(self) -> None:
		ticket = self.auto.ticket("rollback")
		# In-process: the row exists inside the transaction and disappears with it.
		doc = frappe.get_doc(TICKET, ticket)
		doc.status = "Resolved"
		doc.save(ignore_permissions=True)
		self.assertEqual(frappe.db.count(DELIVERY, {"entity_id": ticket}), 1)
		frappe.db.rollback()
		self.assertEqual(self.auto.deliveries(ticket), [])
		self.assertEqual(self.status(ticket), "Open")

		# Over HTTP: a failure after the event row was staged rolls back ticket and event together.
		staff = self.staff()

		def fail(name: str) -> None:
			if name == "native_event_recorded":
				raise RuntimeError(INJECTED_MARKER)

		with patch.object(events, "_checkpoint", side_effect=fail):
			response = self.resolve_set_value(staff.auth, ticket)
		self.assertGreaterEqual(response.status, 400, response.body)
		self.assertEqual(self.auto.deliveries(ticket), [])
		self.assertEqual(self.status(ticket), "Open")

	def test_two_concurrent_resolves_yield_one_event(self) -> None:
		staff = self.staff()
		ticket = self.auto.ticket("race")
		# The loser of this race may be answered with HTTP 500 (MariaDB 1020 ``QueryDeadlockError`` under
		# ``innodb_snapshot_isolation=ON``, the CI server's default); Frappe queues an Error Log snapshot for
		# it. This test provokes that, so it removes exactly those entries (never by predicate, never by a
		# site-wide flush). Registered AFTER ``Auto02Residue.cleanup`` (setUp), so it runs BEFORE that cleanup's
		# ``save_to_db`` turns a still-queued entry into a persisted row.
		diagnostics = RaceErrorLogs()
		self.addCleanup(diagnostics.drop)
		staged, release = threading.Event(), threading.Event()

		def hold(name: str) -> None:
			if name == "native_event_recorded" and not staged.is_set():
				staged.set()
				release.wait(30)  # the first resolve holds its row lock and uncommitted event row

		results: dict[str, object] = {}

		def run(label: str) -> None:
			results[label] = self.resolve_set_value(staff.auth, ticket, on_worker=diagnostics.adopt)

		with diagnostics.capture(), patch.object(events, "_checkpoint", side_effect=hold):
			first = threading.Thread(target=run, args=("first",))
			first.start()
			self.assertTrue(staged.wait(30), "first resolve never reached the event row")
			second = threading.Thread(target=run, args=("second",))
			second.start()
			time.sleep(1.0)  # let the second request reach the ticket row lock (lock wait, not a delay test)
			release.set()
			first.join(60)
			second.join(60)
		self.assertEqual(results["first"].status, 200, results["first"].body)
		self.assertEqual(self.status(ticket), "Resolved")
		self.assertOneNativeResolved(ticket)  # the loser failed or saw no transition: never a 2nd row
		# Every 5xx answer queued exactly one diagnostic, and the only failure this race may cause is the
		# snapshot conflict / deadlock (a different 500 must surface here, not as site residue).
		server_errors = [label for label, response in results.items() if response.status >= 500]
		self.assertEqual(len(diagnostics.records), len(server_errors), server_errors)
		for record in diagnostics.records:
			self.assertIn("QueryDeadlockError", record["payload"].get("error") or "")

	def test_unique_event_id_is_the_race_backstop(self) -> None:
		ticket = self.auto.ticket("backstop")
		event_id = self.auto.track(expected_native_event_id(TICKET, ticket, RESOLVED, 1))

		def insert() -> None:
			events.record_event(
				event_id=event_id,
				event_type=RESOLVED,
				origin="native",
				operation=None,
				entity_type=TICKET,
				entity_id=ticket,
				occurred_at=frappe.utils.now_datetime(),
				correlation_id=unique("corr"),
				metadata={"status": "Resolved"},
				transition_ordinal=1,
			)

		insert()
		frappe.db.commit()
		with self.assertRaises(frappe.DuplicateEntryError):
			insert()
		frappe.db.rollback()
		self.assertEqual(len(self.auto.deliveries(ticket)), 1)

	def test_data_import_emits_no_event_documented_residual(self) -> None:
		ticket = self.auto.ticket("import")
		frappe.flags.in_import = True  # set by frappe/core/doctype/data_import/importer.py:123
		try:
			doc = frappe.get_doc(TICKET, ticket)
			doc.status = "Resolved"
			doc.save(ignore_permissions=True)
			self.assertEqual(frappe.db.count(DELIVERY, {"entity_id": ticket}), 0)
		finally:
			frappe.flags.in_import = False
			frappe.db.rollback()

	def test_inside_an_authorized_ai_method_no_native_event(self) -> None:
		ticket = self.auto.ticket("ai-method")
		spec = boundary.REGISTRY[testonly.journal_probe]
		frappe.local.ai_request = AIRequest(
			method=spec.name, route="internal", canonical=True, correlation_id=unique("corr"), spec=spec
		)
		try:
			doc = frappe.get_doc(TICKET, ticket)
			doc.status = "Resolved"
			doc.save(ignore_permissions=True)
			self.assertEqual(frappe.db.count(DELIVERY, {"entity_id": ticket}), 0)
		finally:
			frappe.local.ai_request = None
			frappe.db.rollback()


class TestRaceErrorLogs(Auto02TestCase):
	"""The exact-identity cleanup of the provoked race diagnostics (``auto02_support.RaceErrorLogs``)."""

	QUEUE = "insert_queue_for_Error Log"

	def test_stamps_and_drops_only_the_adopted_threads_error_logs(self) -> None:
		diagnostics = RaceErrorLogs()
		mine = {"method": "auto02 race probe", "error": "QueryDeadlockError probe"}
		foreign = {"method": "auto02 foreign probe", "error": "keep", "reference_name": "keep-me"}
		foreign_before = dict(foreign)
		delivered: list[tuple[str, object]] = []

		def enqueue(doctype: str, payload: object) -> None:
			# the module attribute, as Frappe's callers use it
			deferred_insert_module.deferred_insert(doctype, payload)

		# The wrapped original is a recorder: the probe threads never touch Redis.
		with patch.object(deferred_insert_module, "deferred_insert", lambda d, r: delivered.append((d, r))):
			with diagnostics.capture():
				race_worker = threading.Thread(target=enqueue, args=("Error Log", mine))
				diagnostics.adopt(race_worker)
				other_worker = threading.Thread(target=enqueue, args=("Error Log", foreign))
				other_doctype = threading.Thread(target=enqueue, args=("Email Queue", {"x": 1}))
				diagnostics.adopt(other_doctype)
				for thread in (race_worker, other_worker, other_doctype):
					thread.start()
					thread.join(10)
				enqueue("Error Log", dict(foreign))  # the calling (test) thread is not adopted either
		self.assertEqual(len(delivered), 4, "every payload still reaches the original function")
		self.assertEqual(foreign, foreign_before, "an unadopted thread's payload is not stamped")
		(record,) = diagnostics.records  # only the adopted thread's Error Log payload
		self.assertTrue(record["marker"].startswith(RACE_MARKER))
		self.assertEqual(mine["reference_name"], record["marker"])
		self.assertEqual(record["raw"], json.dumps(mine))
		# drop(): exactly the recorded string leaves the real queue; a bystander entry stays.
		bystander_raw = json.dumps({"method": "auto02 bystander", "error": "keep"})
		frappe.cache.rpush(self.QUEUE, record["raw"])
		frappe.cache.rpush(self.QUEUE, bystander_raw)
		self.addCleanup(frappe.cache.lrem, frappe.cache.make_key(self.QUEUE), 1, bystander_raw)
		# A row carrying the recorded marker (flushed by another test's ``save_to_db``) goes by name.
		row = frappe.get_doc(
			{
				"doctype": "Error Log",
				"method": "auto02 race probe row",
				"error": "QueryDeadlockError probe",
				"reference_name": record["marker"],
			}
		).insert(ignore_permissions=True)
		bystander = frappe.get_doc(
			{"doctype": "Error Log", "method": "auto02 bystander row", "error": "keep"}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self._delete_row, bystander.name)
		self.assertEqual(diagnostics.drop(), (1, 1))
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Error Log", row.name))
		self.assertTrue(frappe.db.exists("Error Log", bystander.name), "an unrelated row is untouched")
		queued = [bytes(entry).decode() for entry in frappe.cache.lrange(self.QUEUE, 0, -1)]
		self.assertNotIn(record["raw"], queued)
		self.assertIn(bystander_raw, queued, "an unrelated queue entry is untouched")

	@staticmethod
	def _delete_row(name: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("Error Log", {"name": name})
		frappe.db.commit()


class TestOperationEventMirror(Auto02TestCase):
	"""(a): every committed journal operation that emits a §4 event type gets its delivery row(s) in
	the SAME transaction, under the operation event's own id (FND-02 journal unchanged)."""

	def test_committed_operation_event_is_mirrored_and_failure_leaves_none(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		response = http(
			"POST",
			PROBE_PATH,
			headers={**ai.auth, **self.residue.correlation("mirror"), "Idempotency-Key": unique("key")},
			json_body={"title": unique("note")},
		)
		self.assertEqual(response.status, 200, response.body)
		op = response.message["operation_id"]
		frappe.db.rollback()
		(event,) = events_for(op)
		rows = frappe.get_all(DELIVERY, filters={"operation": op}, fields=["*"])
		self.assertEqual([r.name for r in rows], [event.event_id])
		self.auto.track(event.event_id)
		body = json.loads(rows[0].payload)
		self.assertEqual(set(body), EVENT_V1_KEYS)
		self.assertEqual((body["operation_id"], body["event_type"]), (op, "followup.requested"))
		self.assertEqual(rows[0].origin, "operation")

		# Failure inside finalization: no operation, no event row, no delivery row.
		def fail(name: str) -> None:
			if name == "finalized":
				raise RuntimeError("injected")

		before = frappe.db.count(DELIVERY)
		with patch.object(journal, "_checkpoint", side_effect=fail):
			failed = http(
				"POST",
				PROBE_PATH,
				headers={
					**ai.auth,
					**self.residue.correlation("mirror-fail"),
					"Idempotency-Key": unique("key"),
				},
				json_body={"title": unique("note")},
			)
		self.assertEqual(failed.status, 500, failed.body)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(DELIVERY), before)


class TestEventRowsProtected(Auto02TestCase):
	"""(c): event/delivery rows and the delivery settings are written only by the trusted path - for
	every user, Administrator included - via the FND-02 protected-record mechanism (refused + audited)."""

	def assertDenied(self, headers, method, path, *, target, **kwargs) -> None:
		corr = self.residue.correlation("protected")
		response = http(method, path, headers={**headers, **corr}, **kwargs)
		self.assertEqual(response.status, 403, (method, path, response.body))
		rows = self.residue.audit_by_correlation(corr["X-Correlation-ID"])
		self.assertEqual(len(rows), 1, (method, path, rows))
		self.assertEqual((rows[0].outcome, rows[0].target_doctype), ("denied", target), (path, rows[0]))

	def test_native_writes_refused_for_staff_and_administrator(self) -> None:
		staff = self.staff()
		admin = self.auto.admin_auth()
		ticket = self.auto.ticket("protected")
		self.assertEqual(self.resolve_set_value(staff.auth, ticket).status, 200)
		row = self.assertOneNativeResolved(ticket)
		forged = {"event_id": unique("forged"), "event_type": RESOLVED, "origin": "native"}
		settings = "AI Automation Settings"

		for headers in (staff.auth, admin):
			self.assertDenied(headers, "POST", f"/api/resource/{DELIVERY}", target=DELIVERY, json_body=forged)
			self.assertDenied(
				headers,
				"PUT",
				f"/api/resource/{DELIVERY}/{row.name}",
				target=DELIVERY,
				json_body={"delivery_status": "delivered"},
			)
			self.assertDenied(
				headers,
				"PATCH",
				f"/api/v2/document/{DELIVERY}/{row.name}",
				target=DELIVERY,
				json_body={"delivery_status": "delivered"},
			)
			self.assertDenied(headers, "DELETE", f"/api/resource/{DELIVERY}/{row.name}", target=DELIVERY)
			self.assertDenied(
				headers,
				"POST",
				"/api/method/frappe.client.set_value",
				target=DELIVERY,
				data={
					"doctype": DELIVERY,
					"name": row.name,
					"fieldname": "delivery_status",
					"value": "delivered",
				},
			)
			self.assertDenied(
				headers,
				"POST",
				"/api/method/frappe.client.set_value",
				target=settings,
				data={
					"doctype": settings,
					"name": settings,
					"fieldname": "endpoint_url",
					"value": "http://x.test",
				},
			)
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value(DELIVERY, row.name, "delivery_status"), "pending")
			self.assertFalse(frappe.db.exists(DELIVERY, forged["event_id"]))
			self.assertNotEqual(frappe.db.get_single_value(settings, "endpoint_url"), "http://x.test")

		# In-process Administrator without the trusted path: refused by the controller too.
		frappe.set_user("Administrator")
		doc = frappe.get_doc(DELIVERY, row.name)
		doc.delivery_status = "leased"
		with self.assertRaises(ProtectedRecordError):
			doc.save(ignore_permissions=True)
		frappe.db.rollback()
		frappe.local.ai_protected_denial = None

	def test_installer_exemption_is_only_the_empty_single_during_install(self) -> None:
		"""docs/12 §4.1: the only write outside ``trusted_write()`` is Frappe's installer creating the
		still-empty Single (``installer.init_singles`` under ``frappe.flags.in_install``). Without the
		install flag, once the Single has stored values, without the installer's flags or with any
		non-default value, the same in-process Administrator save is refused and recorded for the audit."""
		settings = "AI Automation Settings"

		def installer_save(installer_flags: bool = True, **values) -> None:
			# Exactly what frappe/installer.py init_singles() does for a Single without stored values.
			doc = frappe.new_doc(settings)
			doc.update(values)
			if installer_flags:
				doc.flags.ignore_mandatory = True
				doc.flags.ignore_validate = True
			doc.save()

		def assert_refused(installer_flags: bool = True, **values) -> None:
			with self.assertRaises(ProtectedRecordError):
				installer_save(installer_flags, **values)
			denial = frappe.local.ai_protected_denial
			self.assertIsNotNone(denial, values)
			self.assertEqual(
				(denial["doctype"], denial["result_code"], denial["reason"]),
				(settings, "protected_record", "protected_record_update"),
				values,
			)
			frappe.local.ai_protected_denial = None

		# ``record_denial`` keeps only the FIRST denial of the thread's ``frappe.local``: start from none, so an
		# earlier test's in-process denial (e.g. an AI Session permission check) can never stand in for ours.
		frappe.local.ai_protected_denial = None
		frappe.db.rollback()
		self.assertFalse(frappe.flags.in_install)  # never set outside bench install-app
		stored = frappe.db.get_singles_dict(settings)
		self.assertTrue(stored)  # created by the install of this site
		previous = frappe.flags.in_install
		try:
			# Install flag set, but the Single already has stored values: refused.
			frappe.flags.in_install = "ai_call_center"
			assert_refused()

			frappe.db.delete("Singles", {"doctype": settings})  # empty Single; rolled back below
			frappe.db.value_cache.pop(settings, None)
			# Empty Single, but not during install (Desk/REST/console/migrate): refused.
			frappe.flags.in_install = previous
			assert_refused()
			# During install, empty Single, but not the installer's save or not the empty defaults.
			frappe.flags.in_install = "ai_call_center"
			assert_refused(installer_flags=False)
			assert_refused(enabled=1)
			assert_refused(endpoint_url="http://x.test")
			assert_refused(signing_secret="s" * 40)
			self.assertFalse(frappe.db.get_singles_dict(settings))

			# The installer's own creation of the empty Single: allowed, and it stores safe defaults.
			installer_save()
			self.assertIsNone(frappe.local.ai_protected_denial)
			created = frappe.db.get_singles_dict(settings, cast=True)
			self.assertEqual((created.get("enabled"), created.get("timeout_seconds")), (0, 5))
			self.assertFalse(created.get("endpoint_url"))
			self.assertIsNone(
				get_decrypted_password(settings, settings, "signing_secret", raise_exception=False)
			)
			# Now it has stored values: a second install-time save is refused again.
			assert_refused()
		finally:
			frappe.flags.in_install = previous
			frappe.local.ai_protected_denial = None
			frappe.db.rollback()
			frappe.db.value_cache.pop(settings, None)
			frappe.clear_document_cache(settings, settings)
		self.assertEqual(frappe.db.get_singles_dict(settings), stored)


class TestOpaqueEntityId(Auto02TestCase):
	"""Outbound Event v1 payloads hash Contact- and Appointment-derived ``entity_id`` values with
	the per-site pepper while the local ``AI Event Delivery`` row retains the native document name."""

	HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

	def _record_synthetic(self, *, event_type: str, entity_type: str, entity_id: str, metadata: dict):
		return events.record_event(
			event_id=hashlib.sha256(unique("eid").encode("utf-8")).hexdigest(),
			event_type=event_type,
			origin="operation",
			operation=unique("op"),
			entity_type=entity_type,
			entity_id=entity_id,
			occurred_at=now_datetime(),
			correlation_id=unique("corr"),
			metadata=metadata,
		)

	def test_contact_payload_is_opaque_and_deterministic(self) -> None:
		first_a, customer_a = unique("FirstA"), unique("CustomerA")
		first_b, customer_b = unique("FirstB"), unique("CustomerB")
		contact_a = f"{first_a}-{customer_a}"
		contact_b = f"{first_b}-{customer_b}"
		try:
			doc_a1 = self._record_synthetic(
				event_type="customer.updated",
				entity_type="Contact",
				entity_id=contact_a,
				metadata={"kind": "customer.update_profile_field"},
			)
			doc_a2 = self._record_synthetic(
				event_type="customer.updated",
				entity_type="Contact",
				entity_id=contact_a,
				metadata={"kind": "customer.update_profile_field"},
			)
			doc_b = self._record_synthetic(
				event_type="customer.updated",
				entity_type="Contact",
				entity_id=contact_b,
				metadata={"kind": "customer.update_profile_field"},
			)
			self.assertEqual(doc_a1.entity_id, contact_a)
			self.assertEqual(doc_b.entity_id, contact_b)
			body_a1 = json.loads(doc_a1.payload)
			body_a2 = json.loads(doc_a2.payload)
			body_b = json.loads(doc_b.payload)
			self.assertEqual(set(body_a1), EVENT_V1_KEYS)
			self.assertRegex(body_a1["entity_id"], self.HEX64_RE)
			expected_a = hmac.new(
				sessions._pepper(), f"event.entity_id.contact.v1:{contact_a}".encode(), hashlib.sha256
			).hexdigest()
			self.assertEqual(body_a1["entity_id"], expected_a)
			self.assertEqual(body_a1["entity_id"], body_a2["entity_id"])
			self.assertNotEqual(body_a1["entity_id"], body_b["entity_id"])
			for leaked in (contact_a, first_a, customer_a):
				self.assertNotIn(leaked, doc_a1.payload)
		finally:
			frappe.db.rollback()

	def test_appointment_payload_is_opaque_and_native_row_preserved(self) -> None:
		customer = unique("Patient")
		apmt_name = f"APMT-{customer}-0001"
		try:
			doc = self._record_synthetic(
				event_type="appointment.booked",
				entity_type="Appointment",
				entity_id=apmt_name,
				metadata={"kind": "booking.book"},
			)
			self.assertEqual(doc.entity_id, apmt_name)
			body = json.loads(doc.payload)
			self.assertEqual(set(body), EVENT_V1_KEYS)
			self.assertRegex(body["entity_id"], self.HEX64_RE)
			expected = hmac.new(
				sessions._pepper(), f"event.entity_id.appointment.v1:{apmt_name}".encode(), hashlib.sha256
			).hexdigest()
			self.assertEqual(body["entity_id"], expected)
			self.assertNotIn(apmt_name, doc.payload)
			self.assertNotIn(customer, doc.payload)
		finally:
			frappe.db.rollback()

	def test_correlation_id_payload_is_opaque_deterministic_and_row_keeps_raw(self) -> None:
		"""A name-like ``X-Correlation-ID`` (it passes the boundary's shape check) is replaced on the wire by
		a keyed pseudonym with its own purpose; the local row keeps the client's value (docs/12 §4.1)."""
		marker = unique("Jane.Doe.Synthetic")
		other = unique("John.Roe.Synthetic")
		try:
			docs = [
				events.record_event(
					event_id=hashlib.sha256(unique("eid").encode("utf-8")).hexdigest(),
					event_type="customer.updated",
					origin="operation",
					operation=unique("op"),
					entity_type="Contact",
					entity_id=unique("Contact"),
					occurred_at=now_datetime(),
					correlation_id=raw,
					metadata={"kind": "customer.update_profile_field"},
				)
				for raw in (marker, marker, other, None)
			]
			first, second, different, none = docs
			expected = hmac.new(
				sessions._pepper(), f"event.correlation_id.v1:{marker}".encode(), hashlib.sha256
			).hexdigest()
			body = json.loads(first.payload)
			self.assertEqual(set(body), EVENT_V1_KEYS)
			self.assertRegex(body["correlation_id"], self.HEX64_RE)
			self.assertEqual(body["correlation_id"], expected)
			self.assertEqual(body["correlation_id"], json.loads(second.payload)["correlation_id"])
			self.assertNotEqual(body["correlation_id"], json.loads(different.payload)["correlation_id"])
			self.assertIsNone(json.loads(none.payload)["correlation_id"])
			for doc, raw, name in (
				(first, marker, "Jane.Doe.Synthetic"),
				(different, other, "John.Roe.Synthetic"),
			):
				self.assertEqual(doc.correlation_id, raw)  # the internal row is unchanged
				self.assertNotIn(raw, doc.payload)
				self.assertNotIn(name, doc.payload)
			# Its own purpose: not the entity pseudonym of the same text, and the helper agrees.
			self.assertNotEqual(body["correlation_id"], events.wire_entity_id("Contact", marker))
			self.assertEqual(events.wire_correlation_id(marker), expected)
			self.assertIsNone(events.wire_correlation_id(None))
		finally:
			frappe.db.rollback()

	def test_allowlisted_event_entity_id_is_unchanged(self) -> None:
		ticket_id = unique("ticket")
		try:
			ticket_doc = self._record_synthetic(
				event_type="ticket.resolved",
				entity_type=TICKET,
				entity_id=ticket_id,
				metadata={"status": "Resolved"},
			)
			self.assertEqual(json.loads(ticket_doc.payload)["entity_id"], ticket_id)
		finally:
			frappe.db.rollback()

	def test_unlisted_entity_type_is_hashed(self) -> None:
		"""Fail closed: only the pass-through allowlist keeps a native name; any other DocType is hashed,
		with the entity type in the message, and the local row keeps the native name."""
		self.assertEqual(events.ENTITY_ID_PASS_THROUGH, frozenset({TICKET}))
		note_id = unique("note")
		other_id = unique("other")
		try:
			note_doc = self._record_synthetic(
				event_type="followup.requested",
				entity_type="Note",
				entity_id=note_id,
				metadata={"consent": True},
			)
			other_doc = self._record_synthetic(
				event_type="followup.requested",
				entity_type="Unlisted DocType",
				entity_id=note_id,
				metadata={"consent": True},
			)
			self.assertEqual(note_doc.entity_id, note_id)
			note_body = json.loads(note_doc.payload)
			self.assertRegex(note_body["entity_id"], self.HEX64_RE)
			expected = hmac.new(
				sessions._pepper(), f"event.entity_id.default.v1:Note:{note_id}".encode(), hashlib.sha256
			).hexdigest()
			self.assertEqual(note_body["entity_id"], expected)
			self.assertNotIn(note_id, note_doc.payload)
			other_body = json.loads(other_doc.payload)
			self.assertRegex(other_body["entity_id"], self.HEX64_RE)
			self.assertNotEqual(other_body["entity_id"], note_body["entity_id"])  # same name, other type
			self.assertEqual(
				events.wire_entity_id("Unlisted DocType", other_id),
				events.wire_entity_id("Unlisted DocType", other_id),
			)
			self.assertNotEqual(events.wire_entity_id(None, other_id), other_id)
		finally:
			frappe.db.rollback()
