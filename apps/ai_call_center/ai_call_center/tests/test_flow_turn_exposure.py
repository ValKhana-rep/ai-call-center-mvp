"""TURN-00 (Flow parity design, Revision 3.4, commit 0a): can the turn guard see a turn's typed text and attachments?

``flow_guard.refuse_flow_session_turn`` (the ``before_request`` turn guard) reads the turn's arguments from
``frappe.local.form_dict``. The parity design (T18, T19, TURN-01) depends on that dict carrying the typed text and the
attachment list of ``frappe.flow.api.api.run``, and the approval answers of ``resume``, on the pinned Frappe 16.65.0.

This module is characterization only: it changes no production code. It drives Frappe's own ``make_form_dict`` with
real werkzeug requests (a JSON body and a form-encoded body) for each turn method, then records **booleans only**
(the probe stores no text). The source facts it relies on are asserted too, so a Frappe upgrade that moves them fails
here first. The probe is not registered in ``hooks.py``.

Expected results (synthetic data only):

* ``run``: the typed ``message`` and the ``attachments`` list are visible, in both body forms (form-encoded attachments
  arrive as a JSON string, which the guard must parse).
* ``resume``: the ``answers`` value is visible.
* ``compact``: takes ``session`` only (no typed text exists). The guard sees the request's arguments; no text is
  expected. TURN-01 must treat compaction as method-specific, or it would refuse every compaction.

Revision 3.5 (R35-11): the probe covers every method of the T20 table (``flow_turn.TABLE``), not only ``run``, ``resume``
and ``compact``: for each method and each declared field, on a JSON body and a form-encoded body, the guard's
``form_dict`` carries exactly the declared fields with the value the method receives (``approval_seq``,
``screen_result`` ``screen``/``error``, ``submit_feedback`` ``comment``, ``set_model`` and ``create_session``
``model``, ...). Characterization only: the values are synthetic and nothing is stored.
"""

from __future__ import annotations

import inspect
import json
import re
from typing import Any, ClassVar

import frappe
from frappe import app as frappe_app
from frappe.app import init_request, make_form_dict
from frappe.flow.api import api as flow_api
from frappe.tests.utils import FrappeTestCase
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from ai_call_center import flow_turn

SESSION = "SYNTHETIC-SESSION-TURN00"
MESSAGE = "Synthetic typed turn for TURN-00"
ATTACHMENTS = ["SYNTHETIC-FILE-TURN00-1", "SYNTHETIC-FILE-TURN00-2"]
ANSWERS = {"synthetic-call-1": "Synthetic typed answer"}


def _json_request(path: str, body: dict[str, Any]) -> Request:
	return Request(EnvironBuilder(method="POST", path=path, json=body).get_environ())


def _form_request(path: str, fields: dict[str, str]) -> Request:
	return Request(EnvironBuilder(method="POST", path=path, data=fields).get_environ())


def _guard_view(request: Request) -> dict[str, Any]:
	"""The ``form_dict`` a ``before_request`` hook sees for ``request`` (Frappe's own ``make_form_dict``)."""
	make_form_dict(request)
	return dict(frappe.local.form_dict)


def _probe(view: dict[str, Any]) -> dict[str, bool]:
	"""Booleans only: whether the guard can read the typed text, the attachment list and the approval answers."""
	attachments = view.get("attachments")
	if isinstance(attachments, str):
		try:
			attachments = json.loads(attachments)
		except ValueError:
			attachments = None
	return {
		"message_readable": isinstance(view.get("message"), str),
		"attachments_readable": isinstance(attachments, list),
		"answers_readable": isinstance(view.get("answers"), dict | str),
		"session_readable": isinstance(view.get("session"), str),
	}


class TestTurn00ExposureOfTurnArguments(FrappeTestCase):
	def setUp(self) -> None:
		super().setUp()
		previous = getattr(frappe.local, "form_dict", None)
		self.addCleanup(self._restore_form_dict, previous)

	@staticmethod
	def _restore_form_dict(previous: Any) -> None:
		frappe.local.form_dict = previous if previous is not None else frappe._dict()

	def test_source_facts_the_probe_relies_on(self) -> None:
		"""Frappe 16.65.0 builds ``form_dict`` before the ``before_request`` hooks and dispatches the method with it."""
		source = inspect.getsource(init_request)
		self.assertLess(source.index("make_form_dict(request)"), source.index('get_hooks("before_request")'))
		self.assertEqual(
			list(inspect.signature(flow_api.run).parameters),
			["session", "message", "attachments"],
		)
		self.assertEqual(list(inspect.signature(flow_api.resume).parameters)[:2], ["session", "answers"])
		self.assertEqual(list(inspect.signature(flow_api.compact).parameters), ["session"])

	def test_run_json_body_exposes_the_message_and_the_attachment_list(self) -> None:
		view = _guard_view(_json_request("/api/method/frappe.flow.api.api.run", {
			"session": SESSION,
			"message": MESSAGE,
			"attachments": ATTACHMENTS,
		}))
		self.assertEqual(view["message"], MESSAGE)
		self.assertEqual(view["attachments"], ATTACHMENTS)
		self.assertEqual(
			_probe(view),
			{"message_readable": True, "attachments_readable": True, "answers_readable": False, "session_readable": True},
		)

	def test_run_form_encoded_body_exposes_the_message_and_a_json_attachment_string(self) -> None:
		view = _guard_view(_form_request("/api/method/frappe.flow.api.api.run", {
			"session": SESSION,
			"message": MESSAGE,
			"attachments": json.dumps(ATTACHMENTS),
		}))
		self.assertEqual(view["message"], MESSAGE)
		self.assertIsInstance(view["attachments"], str)  # the guard parses it, as flow_api._parse_attachments does
		self.assertEqual(json.loads(view["attachments"]), ATTACHMENTS)
		self.assertTrue(_probe(view)["message_readable"])
		self.assertTrue(_probe(view)["attachments_readable"])

	def test_run_v2_path_sees_the_same_arguments(self) -> None:
		view = _guard_view(_json_request("/api/v2/method/frappe.flow.api.api.run", {
			"session": SESSION,
			"message": MESSAGE,
		}))
		self.assertEqual(view["message"], MESSAGE)
		self.assertTrue(_probe(view)["message_readable"])

	def test_run_v2_path_with_a_form_encoded_body_sees_the_same_arguments(self) -> None:
		"""C-2 (Opus review of PR #69): the v2 route with a form-encoded body, which carries attachments as JSON text."""
		view = _guard_view(_form_request("/api/v2/method/frappe.flow.api.api.run", {
			"session": SESSION,
			"message": MESSAGE,
			"attachments": json.dumps(ATTACHMENTS),
		}))
		self.assertEqual(view["message"], MESSAGE)
		self.assertEqual(json.loads(view["attachments"]), ATTACHMENTS)
		self.assertTrue(_probe(view)["message_readable"])
		self.assertTrue(_probe(view)["attachments_readable"])

	def test_run_through_cmd_sees_the_same_arguments_in_every_body_form(self) -> None:
		"""C-2: ``cmd`` dispatches the method on any path (the form-encoded and the JSON body, on a path that is not an API
		route), and the guard reads the same ``form_dict`` fields; the dict carries ``cmd`` beside them."""
		method = "frappe.flow.api.api.run"
		view = _guard_view(_form_request("/", {
			"cmd": method,
			"session": SESSION,
			"message": MESSAGE,
			"attachments": json.dumps(ATTACHMENTS),
		}))
		self.assertEqual(view["cmd"], method)
		self.assertEqual(view["message"], MESSAGE)
		self.assertEqual(json.loads(view["attachments"]), ATTACHMENTS)
		view = _guard_view(_json_request("/", {
			"cmd": method,
			"session": SESSION,
			"message": MESSAGE,
			"attachments": ATTACHMENTS,
		}))
		self.assertEqual(view["cmd"], method)
		self.assertEqual(view["message"], MESSAGE)
		self.assertEqual(view["attachments"], ATTACHMENTS)
		for path in ("/api/method/frappe.flow.api.api.compact", "/api/v2/method/frappe.flow.api.api.compact"):
			view = _guard_view(_form_request(path, {
				"cmd": method,
				"session": SESSION,
				"message": MESSAGE,
			}))
			self.assertEqual((view["cmd"], view["message"]), (method, MESSAGE), path)  # a cmd beside another route's path

	def test_resume_exposes_the_approval_answers(self) -> None:
		view = _guard_view(_json_request("/api/method/frappe.flow.api.api.resume", {
			"session": SESSION,
			"answers": ANSWERS,
		}))
		self.assertEqual(view["answers"], ANSWERS)
		self.assertTrue(_probe(view)["answers_readable"])

	def test_resume_answers_as_a_json_string_are_visible_as_text(self) -> None:
		view = _guard_view(_form_request("/api/method/frappe.flow.api.api.resume", {
			"session": SESSION,
			"answers": json.dumps(ANSWERS),
		}))
		self.assertTrue(_probe(view)["answers_readable"])
		self.assertEqual(json.loads(view["answers"]), ANSWERS)

	def test_compact_takes_the_session_only_and_has_no_typed_text(self) -> None:
		view = _guard_view(_json_request("/api/method/frappe.flow.api.api.compact", {"session": SESSION}))
		self.assertEqual(
			_probe(view),
			{"message_readable": False, "attachments_readable": False, "answers_readable": False, "session_readable": True},
		)
		self.assertNotIn("message", view)
		self.assertNotIn("attachments", view)


class TestTurn00HookOrder(FrappeTestCase):
	"""C-2 (Opus review of PR #69, #68 condition 1c): between ``make_form_dict`` and the turn guard nothing rewrites
	``form_dict``, and nothing after the guard rewrites it before the method runs. Pinned Frappe 16.65.0: ``application`` runs
	``init_request`` (``make_form_dict``, then the ``before_request`` hooks) and only then ``validate_auth`` (the ``auth_hooks``,
	``boundary.enforce`` among them, which runs the guard). The only code between ``boundary.enforce`` and the dispatch is the
	``auth_hooks`` entries after it."""

	WRITES = re.compile(
		r"form_dict\s*(?:=(?!=)|\[[^\]]*\]\s*=(?!=)|\.(?:update|pop|popitem|setdefault|clear)\b)|del\s+[\w.]*form_dict"
	)

	def test_validate_auth_runs_after_init_request_in_application(self) -> None:
		# The module source from ``def application``: the decorated function is a WSGI wrapper, so its own source is not read.
		module = inspect.getsource(frappe_app)
		source = module[module.index("def application(") :]
		self.assertLess(source.index("init_request(request)"), source.index("validate_auth()"))

	def test_the_guard_is_an_auth_hook_and_the_hooks_after_it_never_write_the_form_dict(self) -> None:
		hooks = list(frappe.get_hooks("auth_hooks"))
		guard = "ai_call_center.boundary.enforce"
		self.assertIn(guard, hooks)
		after = hooks[hooks.index(guard) + 1 :]
		self.assertIn("ai_call_center.api.automation.confine_principal", after)
		self.assertIn("ai_call_center.upload_guard.refuse_v2_static_upload_route", after)
		for name in after:
			with self.subTest(hook=name):
				source = inspect.getsource(frappe.get_attr(name))
				self.assertIsNone(self.WRITES.search(source), name)

	def test_the_write_pattern_catches_what_it_is_meant_to_catch(self) -> None:
		for text in (
			"frappe.local.form_dict = {}",
			"frappe.form_dict['message'] = 'x'",
			"frappe.form_dict.update(a=1)",
			"frappe.form_dict.pop('message')",
			"del frappe.form_dict",
		):
			self.assertIsNotNone(self.WRITES.search(text), text)
		for text in ("frappe.form_dict.get('cmd')", "if frappe.form_dict == {}:", "x = frappe.local.form_dict.message"):
			self.assertIsNone(self.WRITES.search(text), text)


class TestTurn00EveryDeclaredField(FrappeTestCase):
	"""R35-11: for each method in the T20 table, the guard can read exactly the declared input fields."""

	OVERRIDES: ClassVar[dict[str, Any]] = {
		"attachments": ATTACHMENTS,
		"answers": ANSWERS,
		"approval_seq": 2,
		"screen": {"rows": [1]},
		"prefs": {"mode": "ask"},
		"limit": 5,
		"since": 0,
		"target_seq": 3,
	}

	def setUp(self) -> None:
		super().setUp()
		previous = getattr(frappe.local, "form_dict", None)
		self.addCleanup(TestTurn00ExposureOfTurnArguments._restore_form_dict, previous)

	def sample(self, param: str) -> Any:
		return self.OVERRIDES.get(param, f"synthetic-{param}")

	def test_every_method_in_the_table_exposes_exactly_its_declared_fields(self) -> None:
		for method, row in flow_turn.TABLE.items():
			body = {param: self.sample(param) for param in row.params}
			path = f"/api/method/frappe.flow.api.api.{method}"
			for kind, request in (("json", _json_request(path, body)), ("form", _form_request(path, _form(body)))):
				with self.subTest(method=method, kind=kind):
					view = _guard_view(request)
					self.assertEqual(set(view) - {"cmd"}, set(row.params))
					for param, value in body.items():
						expected = value if kind == "json" or isinstance(value, str) else json.dumps(value)
						self.assertEqual(view[param], expected, param)

	def test_a_field_the_method_does_not_declare_is_not_in_the_table(self) -> None:
		"""The guard reads declared fields only; the pinned signatures are the declared lists."""
		for method, row in flow_turn.TABLE.items():
			with self.subTest(method=method):
				self.assertEqual(tuple(inspect.signature(getattr(flow_api, method)).parameters), row.params)

	def test_the_selector_and_feedback_and_model_fields_keep_their_types(self) -> None:
		path = "/api/method/frappe.flow.api.api."
		view = _guard_view(_json_request(path + "resume", {"session": SESSION, "answers": ANSWERS, "approval_seq": 2}))
		self.assertIsInstance(view["approval_seq"], int)
		view = _guard_view(_form_request(path + "resume", {"session": SESSION, "answers": json.dumps(ANSWERS), "approval_seq": "2"}))
		self.assertEqual(view["approval_seq"], "2")  # text from a form body: the guard reads digits, never text
		view = _guard_view(_json_request(path + "submit_feedback", {"run_name": "R", "rating": "Down", "comment": "synthetic"}))
		self.assertEqual(view["comment"], "synthetic")
		view = _guard_view(_json_request(path + "set_model", {"session": SESSION, "model": "Synthetic Model"}))
		self.assertEqual(view["model"], "Synthetic Model")
		view = _guard_view(_json_request(path + "create_session", {"agent": "A", "model": "Synthetic Model"}))
		self.assertEqual(view["model"], "Synthetic Model")
		view = _guard_view(_json_request(path + "screen_result", {"session": SESSION, "token": "t", "error": "synthetic"}))
		self.assertEqual(view["error"], "synthetic")


def _form(body: dict[str, Any]) -> dict[str, str]:
	return {key: value if isinstance(value, str) else json.dumps(value) for key, value in body.items()}
