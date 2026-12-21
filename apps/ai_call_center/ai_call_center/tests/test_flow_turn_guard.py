"""Flow parity commit 1, part B: the turn guard's method table and own-scope name refusal.

FLOW-PARITY-DESIGN Revision 3.5: T18 (contact data and attachments in typed text), T19 (the caller's own customer and contact
names), T20 (the fixed per-method table, ``flow_turn``) and the tests TURN-01, TURN-01b..d, TURN-02 and NAME-01..07,
NAME-09..11, NAME-13..17, and (integrated commit) NAME-11 with T12, NAME-17 against ``ticket_context``, NAME-12 and the turn-guard part
of EGR-03 with an in-process stub provider. NAME-08 (the pure matcher) is a root test (``tests/test_flow_name_matcher.py``). The
synthetic-site runs of NAME-12 and EGR-03 through the real Flow daemon stay cutover gates.

Every request is built the way Frappe builds it: a werkzeug request (a JSON body, or a form-encoded one) goes through
Frappe's own ``make_form_dict``, then ``flow_guard.gate()`` (the ``auth_hooks`` entry) runs, and only if it does not refuse
does a spy stand in for the Flow method. A refusal must therefore leave the spy uncalled: that is "zero Flow dispatch", and
the spy is also the stand-in for "zero message writes", since Flow writes a message only inside the method. The audit row is
checked for names only. Nothing calls Flow, the daemon, a model or a network; every record is an in-memory row.
"""

from __future__ import annotations

import datetime
import inspect
import json
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import frappe
from frappe.app import make_form_dict
from frappe.tests.utils import FrappeTestCase
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from ai_call_center import (
	booking,
	boundary,
	flow_guard,
	flow_mask,
	flow_names,
	flow_pilot,
	flow_pilot_policy,
	flow_turn,
	flow_verified,
	nod_access,
	nod_read_audit,
)
from ai_call_center.api import management_read
from ai_call_center.tests.test_flow_guard import request_at

AGENT = flow_pilot_policy.MANAGEMENT_AGENT
OTHER_AGENT = "Some Other Agent"
OWNER = "turn.owner@example.test"
SESSION = "FS-TURN"
SUPERVISOR = nod_access.SUPERVISOR_ROLE
MODEL = flow_pilot.MODEL_TITLE
KINDS = ("json", "form")
AUDIT_ACTION = "flow.session_refused"
UNREADABLE = flow_turn.UNREADABLE
CONTACT = flow_turn.CONTACT_REFUSED
ATTACHMENT = flow_turn.ATTACHMENT_REFUSED
NAME = flow_turn.NAME_REFUSED
METHOD = flow_turn.METHOD_REFUSED
FROZEN = flow_pilot_policy.SESSION_FROZEN

# Canaries: none is a real name. The phone is a synthetic fictional-range number.
CUSTOMER_NAME = "Brisa Tolvane"
CONTACT_NAME = "Corwin Halbeck"
PHONE = "876 555 0199"


def _form_fields(body: dict[str, Any]) -> dict[str, str]:
	"""A body as a browser form carries it: text as is, everything else as JSON text; ``None`` is not sent."""
	return {key: (v if isinstance(v, str) else json.dumps(v)) for key, v in body.items() if v is not None}


def _request(path: str, body: dict[str, Any], kind: str) -> Request:
	if kind == "json":
		builder = EnvironBuilder(method="POST", path=path, json=body)
	else:
		builder = EnvironBuilder(method="POST", path=path, data=_form_fields(body))
	return Request(builder.get_environ())


class _TurnCase(FrappeTestCase):
	"""The pilot world with no Flow app: one pilot session owned by ``OWNER``, the audit captured, the model-route and
	state checks (tested elsewhere) answering "fine", and a spy for the Flow method."""

	agent = AGENT
	isolate_names = True  # the TURN tests stay on the table; the NAME tests run T19 for real over a fake site

	def setUp(self) -> None:
		super().setUp()
		previous = getattr(frappe.local, "form_dict", None)
		self.addCleanup(
			lambda: setattr(frappe.local, "form_dict", previous if previous is not None else frappe._dict())
		)
		self.lookups: list[str] = []
		self.session: tuple[str, str | None, str | None] | None = (OWNER, "Manual", self.agent)
		self.roles: dict[str, list[str]] = {OWNER: [nod_access.MANAGER_ROLE, SUPERVISOR]}
		self.run_sessions: dict[str, str | None] = {}

		def lookup(session_id: str) -> tuple[str, str | None, str | None] | None:
			self.lookups.append(session_id)
			return self.session

		stack = ExitStack()
		self.addCleanup(stack.close)
		self.log_action = stack.enter_context(patch.object(boundary, "log_action"))
		stack.enter_context(
			patch.object(boundary, "_commit_audit", side_effect=lambda write: (write(), True)[1])
		)
		stack.enter_context(patch.object(flow_guard, "_session", side_effect=lookup))
		# Frappe's native Flow counter lives in the site cache per user: a budget no test here reaches (as _Audited).
		stack.enter_context(patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 100_000}))
		stack.enter_context(patch.object(frappe, "get_roles", side_effect=lambda u: self.roles.get(u, [])))
		stack.enter_context(patch.object(flow_guard, "_agent_violations", return_value=[]))
		# T11: admission runs Nod's principal rules, which read the enabled flag. The synthetic owners are not User rows, so the
		# account state is the (patched) roles of an enabled account (as in ``test_flow_guard._Audited``).
		stack.enter_context(
			patch.object(
				boundary, "_user_state", side_effect=lambda user, fresh=False: (True, set(frappe.get_roles(user)))
			)
		)
		stack.enter_context(patch.object(nod_access, "reads_protected_fields", return_value=False))
		stack.enter_context(patch.object(flow_guard, "_pilot_turn_refusal", return_value=None))
		stack.enter_context(
			patch.object(
				flow_guard, "_flow_run_session", side_effect=lambda name: self.run_sessions.get(name)
			)
		)
		if self.isolate_names:
			stack.enter_context(patch.object(flow_names, "name_refusal", return_value=None))
		self.audit_rows: list[str] = []
		stack.enter_context(patch.dict(frappe.conf, {flow_pilot_policy.PILOT_ACCOUNTS_KEY: [OWNER]}))
		stack.enter_context(patch.dict(frappe.local.session, {"user": OWNER}))

	# -- driving the guard ---------------------------------------------------------------------------------------

	def body(self, method: str, **fields: Any) -> dict[str, Any]:
		"""A request body: the session first for every method that names one."""
		row = flow_turn.TABLE.get(method)
		base: dict[str, Any] = {"session": SESSION} if row is not None and "session" in row.params else {}
		return {**base, **fields}

	@contextmanager
	def as_user(self, user: str) -> Iterator[None]:
		with patch.dict(frappe.local.session, {"user": user}):
			yield

	def serve(self, method: str, body: dict[str, Any], kind: str, path: str | None = None) -> MagicMock:
		"""Parse the request as Frappe does, run the guard, then call the spy as Frappe would call the method."""
		request = _request(path or f"/api/method/frappe.flow.api.api.{method}", body, kind)
		spy = MagicMock(name=f"flow.api.{method}")
		with patch.object(frappe.local, "request", request, create=True):
			make_form_dict(request)
			flow_guard.gate()
			spy(**frappe.local.form_dict)
		return spy

	def refused(self, method: str, body: dict[str, Any], code: str, *, kinds: tuple[str, ...] = KINDS) -> None:
		"""Refused with ``code`` in every body form: one names-only audit row, and the Flow method never called."""
		for kind in kinds:
			with self.subTest(method=method, kind=kind, code=code):
				self.log_action.reset_mock()
				spy = MagicMock()
				with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
					spy = self.serve(method, body, kind)
				self.assertEqual(caught.exception.reason, code)
				self.assertEqual(self.log_action.call_count, 1)
				row = self.log_action.call_args.kwargs
				self.audit_rows.append(str(self.log_action.call_args))
				self.assertEqual(row["action"], AUDIT_ACTION)
				self.assertEqual(row["outcome"], "denied")
				self.assertEqual(row["result_code"], code)
				self.assertEqual(row["details"], {"refusal": code, "method": flow_turn.label(method)})
				spy.assert_not_called()

	def admitted(self, method: str, body: dict[str, Any], *, kinds: tuple[str, ...] = KINDS) -> None:
		"""Not refused in any body form: no audit row, and the Flow method is called once."""
		for kind in kinds:
			with self.subTest(method=method, kind=kind):
				self.log_action.reset_mock()
				spy = self.serve(method, body, kind)
				self.log_action.assert_not_called()
				spy.assert_called_once()


# --- TURN-01: per-method readability fails closed ---------------------------------------------------------------


class TestTurn01Readability(_TurnCase):
	def test_run_with_an_unreadable_message_or_attachments_is_refused_unreadable(self) -> None:
		cases: list[dict[str, Any]] = [
			{},  # message absent
			{"message": "m", "attachments": "not json"},
			{"message": "m", "attachments": "{}"},
			{"message": "m", "attachments": {"a": 1}},
			{"message": "m", "attachments": [1]},
			{"message": "m", "attachments": ["f", 2]},
			{"message": "m", "attachments": 5},
		]
		for fields in cases:
			self.refused("run", self.body("run", **fields), UNREADABLE)
		for message in (None, 7, ["a"], {"a": 1}):  # a form body can only carry text: JSON only
			self.refused("run", self.body("run", message=message), UNREADABLE, kinds=("json",))

	def test_run_with_attachments_absent_or_empty_is_readable_and_goes_on_to_the_text_checks(self) -> None:
		for fields in (
			{"message": "show the queue"},
			{"message": "show the queue", "attachments": None},
			{"message": "show the queue", "attachments": ""},
			{"message": "show the queue", "attachments": []},
			{"message": "show the queue", "attachments": "[]"},
		):
			self.admitted("run", self.body("run", **fields))
		self.refused("run", self.body("run", message=f"call {PHONE}"), CONTACT)

	def test_run_with_any_attachment_is_refused_with_its_own_code_before_the_text_is_read(self) -> None:
		for attachments in (["FILE-1"], json.dumps(["FILE-1"]), ["a", "b"]):
			self.refused("run", self.body("run", message="hello", attachments=attachments), ATTACHMENT)
		self.refused("run", self.body("run", message=f"{PHONE}", attachments=["FILE-1"]), ATTACHMENT)

	def test_resume_without_answers_is_refused_unreadable(self) -> None:
		self.refused("resume", self.body("resume"), UNREADABLE)
		self.refused("resume", self.body("resume", approval_seq=1), UNREADABLE)

	def test_the_no_text_methods_are_admitted_without_a_content_field_and_refused_with_one(self) -> None:
		for method in ("compact", "abort", "cancel_pending"):
			self.admitted(method, self.body(method))
			for field, value in (("message", "text"), ("answers", {"c": "Approve"}), ("attachments", ["f"])):
				self.refused(method, self.body(method, **{field: value}), UNREADABLE)
		self.refused("compact", self.body("compact", message=None), UNREADABLE, kinds=("json",))

	def test_rewind_keeps_its_frozen_refusal_ahead_of_the_table(self) -> None:
		"""The existing frozen-method rule stays first (R35-5): a rewind is refused as frozen, with or without a field."""
		self.refused("rewind", self.body("rewind", target_seq="3"), FROZEN)
		self.refused("rewind", self.body("rewind", target_seq="3", message="x"), FROZEN)
		self.assertEqual(flow_turn.TABLE["rewind"].rule, flow_turn.NO_TEXT)
		self.assertEqual(
			flow_turn.turn_verdict("rewind", {"message": "x"}, pinned_model=MODEL).reason, UNREADABLE
		)

	def test_a_compact_on_a_session_the_guard_cannot_classify_is_refused_unreadable(self) -> None:
		self.session = None  # an unknown session
		self.refused("compact", self.body("compact"), UNREADABLE)
		self.session = (OWNER, "Manual", self.agent)
		self.admitted("compact", self.body("compact"))

	def test_a_compact_on_a_session_that_is_not_admitted_is_refused_by_admission_first(self) -> None:
		self.session = ("someone.else@example.test", "Manual", self.agent)
		self.refused("compact", self.body("compact"), flow_guard.FLOW_SESSION_NOT_ADMITTED)

	def test_a_method_outside_the_table_is_refused_unreadable_on_a_pilot_session(self) -> None:
		for method in ("run_extra", "internal", "Run"):
			self.refused(method, {"session": SESSION}, UNREADABLE)

	def test_a_method_outside_the_table_with_no_session_to_classify_is_refused(self) -> None:
		self.refused("new_flow_thing", {"x": "1"}, UNREADABLE)

	def test_a_method_outside_the_table_on_another_agents_session_is_left_alone(self) -> None:
		self.session = (OWNER, "Manual", OTHER_AGENT)
		self.admitted("run_extra", {"session": SESSION})

	def test_a_request_that_dispatches_two_different_flow_methods_is_refused_unreadable(self) -> None:
		run, compact = "frappe.flow.api.api.run", "frappe.flow.api.api.compact"
		for kind in KINDS:
			with (
				self.subTest(kind=kind),
				patch.object(
					frappe, "override_whitelisted_method", side_effect=lambda name: compact if name == run else name
				),
			):
				self.log_action.reset_mock()
				with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
					self.serve("run", self.body("run", message="hello"), kind)
				self.assertEqual(caught.exception.reason, UNREADABLE)
				self.assertEqual(self.log_action.call_args.kwargs["details"]["refusal"], UNREADABLE)

	def test_the_table_applies_on_every_route_that_dispatches_a_method(self) -> None:
		run = "frappe.flow.api.api.run"

		def mcp(args: dict[str, Any]) -> dict[str, Any]:
			return {
				"method": "tools/call",
				"params": {"name": "call_method", "arguments": {"method": run, "args": args}},
			}

		routes: tuple[tuple[str, Callable[[dict[str, Any]], dict[str, Any]]], ...] = (
			(f"/api/v1/method/{run}", lambda args: dict(args)),
			(f"/api/v2/method/{run}", lambda args: dict(args)),
			("/api/method/frappe.auth.get_logged_user", lambda args: {"cmd": run, **args}),
			("/api/v2/mcp", mcp),
		)
		for path, form_for in routes:
			for message, code in ((f"call {PHONE}", CONTACT), (None, UNREADABLE)):
				args = {"session": SESSION, **({"message": message} if message is not None else {})}
				with self.subTest(route=path, code=code), request_at(path, form_for(args)):
					with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
						flow_guard.gate()
					self.assertEqual(caught.exception.reason, code)

	def test_other_agents_sessions_keep_their_existing_behaviour(self) -> None:
		"""Not a pilot session: abort and the no-text methods are not checked, the table does not apply."""
		self.session = (OWNER, "Manual", OTHER_AGENT)
		self.admitted("abort", self.body("abort", message="anything"))
		self.admitted("set_title", self.body("set_title", title="x"))
		self.refused("run", self.body("run", message="hello"), flow_guard.FLOW_SESSION_NOT_ADMITTED)

	def test_a_listed_method_with_nothing_to_check_costs_no_lookup(self) -> None:
		for method in ("entries", "session", "sync_session", "set_title", "attach_file", "list_sessions"):
			self.admitted(method, self.body(method), kinds=("json",))
		self.assertEqual(self.lookups, [])


# --- TURN-01b..d: resume answers ---------------------------------------------------------------------------------


class TestTurn01Answers(_TurnCase):
	def resume(self, answers: Any, **extra: Any) -> dict[str, Any]:
		return self.body("resume", answers=answers, **extra)

	def test_resume_answers_with_contact_data_are_refused_leaf_by_leaf(self) -> None:
		"""TURN-01b: a value, a nested value, a key and an integer, each with contact data."""
		for answers in (
			{"call-1": f"reach me on {PHONE}"},
			{"call-1": {"note": ["fine", {"mail": "jane.doe@example.test"}]}},
			{PHONE: "Approve"},
			{"call-1": 8765550199},
		):
			self.refused("resume", self.resume(answers), CONTACT)
		self.admitted("resume", self.resume({"call-1": "Approve"}))
		self.admitted("resume", self.resume({"call-1": "Approve"}, approval_seq=2))

	def test_digits_split_across_leaves_are_not_joined(self) -> None:
		self.admitted("resume", self.resume({"a": "876 555", "b": "0199"}))

	def test_resume_answers_that_cannot_be_read_are_refused_unreadable(self) -> None:
		"""TURN-01d: not an object, malformed, too deep, too long, an unsupported leaf, a bad selector."""
		deep: dict[str, Any] = {"leaf": "x"}
		for _ in range(8):
			deep = {"k": deep}  # depth 9
		unreadable: list[Any] = [
			["a"],
			"Approve",
			"[1]",
			"{broken",
			"null",
			5,
			deep,
			json.dumps(deep),
			{"a": "x" * flow_turn.ANSWERS_MAX_BYTES},
		]
		for answers in unreadable:
			self.refused("resume", self.resume(answers), UNREADABLE)
		self.refused("resume", self.resume({"a": [[[[[[[["x"]]]]]]]]}), UNREADABLE)
		for seq in (1.5, "abc", ["1"], "-1"):
			self.refused("resume", self.resume({"c": "Approve"}, approval_seq=seq), UNREADABLE, kinds=("json",))

	def test_a_leaf_of_an_unsupported_type_cannot_arrive_in_a_body_but_is_unreadable_to_the_table(self) -> None:
		for leaf in (b"bytes", {1, 2}, object()):
			verdict = flow_turn.turn_verdict(
				"resume", {"answers": {"a": leaf}}, pinned_model=MODEL, verified=True
			)
			self.assertEqual(verdict.reason, UNREADABLE)

	def test_the_boundary_values_are_readable(self) -> None:
		eight: dict[str, Any] = {"leaf": "Approve"}
		for _ in range(7):
			eight = {"k": eight}  # depth 8
		self.admitted("resume", self.resume(eight))


# --- TURN-02: one row per Flow method ------------------------------------------------------------------------------


class TestTurn02MethodTable(_TurnCase):
	def test_every_method_is_admitted_or_refused_with_the_stated_code(self) -> None:
		"""Table-driven over :data:`flow_turn.TABLE`: one case per method, the expected outcome written out here."""
		self.run_sessions["RUN-1"] = SESSION
		refused: dict[str, tuple[dict[str, Any], str]] = {
			"run": ({"message": f"call {PHONE}"}, CONTACT),
			"resume": ({"answers": ["x"]}, UNREADABLE),
			"screen_result": ({"token": "t", "screen": {"a": 1}}, METHOD),
			"rewind": ({"target_seq": "1"}, FROZEN),
			"set_model": ({"model": "Other Model"}, FROZEN),
			"submit_feedback": ({"run_name": "RUN-1", "rating": "Down", "comment": "too slow"}, METHOD),
			"create_session": ({"agent": AGENT, "model": "Other Model"}, METHOD),
			"abort": ({"message": "x"}, UNREADABLE),
			"cancel_pending": ({"answers": {}}, UNREADABLE),
			"compact": ({"attachments": []}, UNREADABLE),
			"set_general_access": ({"access": "Everyone"}, METHOD),
		}
		admitted: dict[str, dict[str, Any]] = {
			"run": {"message": "show the queue"},
			"resume": {"answers": {"call-1": "Approve"}},
			"compact": {},
			"abort": {},
			"cancel_pending": {},
			"submit_feedback": {"run_name": "RUN-1", "rating": "Down", "comment": ""},
			"create_session": {"agent": AGENT},
			"boot": {},
			"is_enabled": {},
			"session": {},
			"list_sessions": {"query": "q"},
			"skills": {},
			"save_secret": {"call_id": "c", "password": "pw"},
			"entries": {},
			"system_prompt": {},
			"set_title": {"title": "t"},
			"set_approval_mode": {"mode": "Ask"},
			"set_prefs": {"prefs": {"mode": "ask"}},
			"delete_session": {},
			"list_shares": {},
			"share_session": {"user": "x@example.test"},
			"unshare_session": {"user": "x@example.test"},
			"find_users": {"query": "x"},
			"sync_session": {},
			"attach_file": {"file": "FILE-1", "model": "anything"},
			"cleanup_attachments": {"attachments": []},
		}
		self.assertEqual(set(admitted) | {"screen_result", "set_model", "rewind", "set_general_access"}, set(flow_turn.TABLE))
		for method, (fields, code) in refused.items():
			self.refused(method, self.body(method, **fields), code)
		for method, fields in admitted.items():
			self.admitted(method, self.body(method, **fields))

	def test_the_ruling_on_the_five_unnamed_methods(self) -> None:
		"""Orchestrator ruling: ``set_prefs``, ``delete_session``, ``cleanup_attachments`` (no model input) and
		``unshare_session`` (it only narrows access) are admitted on a pilot session, in both body forms, whatever they carry;
		``set_general_access`` can widen a session to every user and is refused ``flow_turn_method_refused``, for every value
		of ``access``, before any Flow dispatch."""
		self.admitted("set_prefs", {"prefs": {"theme": "dark", "note": f"call {PHONE}"}})
		self.admitted("delete_session", self.body("delete_session"))
		self.admitted("cleanup_attachments", self.body("cleanup_attachments", attachments=["FILE-1"]))
		self.admitted("unshare_session", self.body("unshare_session", user="x@example.test"))
		for access in ("Restricted", "Everyone", "", "anything"):
			self.refused("set_general_access", self.body("set_general_access", access=access), METHOD)
		# another agent's session is left to Flow, as for every table row
		self.session = (OWNER, "Manual", OTHER_AGENT)
		self.admitted("set_general_access", self.body("set_general_access", access="Everyone"))
		self.session = None  # an unknown session: Flow refuses it itself
		self.admitted("set_general_access", self.body("set_general_access", access="Everyone"))

	def test_screen_result_is_refused_before_delivery_in_both_forms(self) -> None:
		for fields in ({"token": "t", "screen": {"rows": [1]}}, {"token": "t", "error": "blocked"}):
			self.refused("screen_result", self.body("screen_result", **fields), METHOD)

	def test_feedback_comments(self) -> None:
		self.run_sessions["RUN-1"] = SESSION
		for comment in (None, "", "   "):
			self.admitted("submit_feedback", {"run_name": "RUN-1", "rating": "Down", "comment": comment}, kinds=("json",))
		self.admitted("submit_feedback", {"run_name": "RUN-1", "rating": "Up"})
		self.refused("submit_feedback", {"run_name": "RUN-1", "rating": "Down", "comment": "text"}, METHOD)
		self.refused("submit_feedback", {"run_name": "RUN-1", "rating": "Down", "comment": " x "}, METHOD)
		# a run of a session that is not a pilot session, and an unknown run, are left alone
		self.session = (OWNER, "Manual", OTHER_AGENT)
		self.admitted("submit_feedback", {"run_name": "RUN-1", "rating": "Down", "comment": "text"})
		self.admitted("submit_feedback", {"run_name": "NO-RUN", "rating": "Down", "comment": "text"})

	def test_models(self) -> None:
		"""create_session: no model or the pinned one, admitted; any other, refused. set_model is frozen first, but the
		table rule stands behind it."""
		for fields in ({"agent": AGENT}, {"agent": AGENT, "model": ""}, {"agent": AGENT, "model": MODEL}):
			self.admitted("create_session", fields, kinds=("json",))
		for model in ("Other Model", MODEL + " ", " " + MODEL, MODEL.lower()):
			self.refused("create_session", {"agent": AGENT, "model": model}, METHOD)
		for agent in (AGENT.lower(), f" {AGENT} ", AGENT.upper()):  # the database matches without case or padding
			self.refused("create_session", {"agent": agent, "model": "Other Model"}, METHOD)
		self.admitted("create_session", {"agent": "frappe/Flow", "model": "Other Model"})  # not a pilot agent
		self.admitted("create_session", {"model": "Other Model"})  # no agent: Flow's own default, not a pilot agent
		self.refused("set_model", self.body("set_model", model=MODEL), FROZEN)
		self.refused("set_model", self.body("set_model", model="Other Model"), FROZEN)
		for model, code in ((MODEL, None), ("Other Model", METHOD), (None, UNREADABLE), ("  ", UNREADABLE)):
			verdict = flow_turn.turn_verdict("set_model", {"model": model}, pinned_model=MODEL)
			self.assertEqual(verdict.reason, code)

	def test_the_pinned_model_is_the_pilot_flow_model(self) -> None:
		self.assertEqual(flow_guard._pinned_model_name(), flow_pilot.MODEL_TITLE)

	def test_the_table_is_pinned_to_the_whitelisted_methods_and_parameters_of_the_pinned_flow_api(self) -> None:
		"""Static check: every whitelisted function of ``frappe/flow/api/api.py`` is in the table with its parameter list,
		and the table lists nothing else, so a Frappe upgrade that adds a method or a parameter fails here."""
		from frappe.flow.api import api as flow_api

		live = {
			fn.__name__: tuple(inspect.signature(fn).parameters)
			for fn in frappe.whitelisted
			if getattr(fn, "__module__", "") == flow_api.__name__
		}
		self.assertTrue(live, "no whitelisted Flow API function was found")
		self.assertEqual(self.table_drift(live), [])

	@staticmethod
	def table_drift(live: dict[str, tuple[str, ...]]) -> list[str]:
		"""The differences between the live API and the table, as short lines (empty when they agree)."""
		drift = [f"not in the table: {name}" for name in sorted(set(live) - set(flow_turn.TABLE))]
		drift += [f"not in the API: {name}" for name in sorted(set(flow_turn.TABLE) - set(live))]
		for name in sorted(set(live) & set(flow_turn.TABLE)):
			if live[name] != flow_turn.TABLE[name].params:
				drift.append(f"parameters of {name}: API {live[name]} table {flow_turn.TABLE[name].params}")
		return drift

	def test_the_static_check_catches_a_new_method_and_a_new_parameter(self) -> None:
		live = {name: row.params for name, row in flow_turn.TABLE.items()}
		self.assertEqual(self.table_drift(live), [])
		self.assertEqual(self.table_drift({**live, "export": ("session",)}), ["not in the table: export"])
		self.assertEqual(
			self.table_drift({**live, "compact": ("session", "note")}),
			["parameters of compact: API ('session', 'note') table ('session',)"],
		)
		dropped = {name: params for name, params in live.items() if name != "boot"}
		self.assertEqual(self.table_drift(dropped), ["not in the API: boot"])

	def test_no_audit_row_carries_typed_text_a_request_chosen_method_or_a_count(self) -> None:
		canary = "CANARY-TYPED-TEXT-Z9"
		self.refused("run", self.body("run", message=f"{canary} {PHONE}"), CONTACT)
		self.refused("run_extra_canary_z9", {"session": SESSION, "message": canary}, UNREADABLE)
		self.refused("resume", self.body("resume", answers={canary: ["x", 1.5, {"deep": PHONE}]}), CONTACT)
		self.assertEqual(len(self.audit_rows), 6)  # three refusals, each in both body forms
		for row in self.audit_rows:
			self.assertNotIn(canary, row)
			self.assertNotIn(PHONE, row)
			self.assertNotIn("canary", row.lower())
			self.assertNotIn("count", row)


# --- T19: own-scope name refusal (NAME-01..07, NAME-09..11, NAME-13..17, TURN-01c) -----------------------------


class FakeSite:
	"""The records T19 reads, in memory, with every query recorded. It also answers the three ``frappe.db`` methods that
	``flow_verified`` uses, so the tests can ask the shared helpers directly (NAME-17)."""

	def __init__(self) -> None:
		self.tickets: dict[str, dict[str, Any]] = {}
		self.hd: dict[str, str | None] = {}
		self.customers: dict[str, str] = {}
		self.contacts: dict[str, dict[str, str]] = {}
		self.links: list[tuple[str, str]] = []
		self.queries: list[str] = []
		self.read_tickets: list[str] = []
		self.fail = False

	# fixtures
	def customer(self, hd: str, erp: str | None, customer_name: str | None = None) -> None:
		self.hd[hd] = erp
		if erp and customer_name:
			self.customers[erp] = customer_name

	def contact(self, name: str, first: str, last: str, *links: str) -> None:
		self.contacts[name] = {"first_name": first, "last_name": last, "full_name": f"{first} {last}"}
		self.links += [(name, link) for link in links]

	def ticket(self, tid: str, hd: str | None, contact: str | None, team: str = "Team A", status: str = "Open") -> None:
		self.tickets[tid] = {"agent_group": team, "status_category": status, "customer": hd, "contact": contact}

	# frappe.get_all
	def get_all(self, doctype: str, filters: Any = None, fields: Any = None, **_: Any) -> list[Any]:
		self.queries.append(doctype)
		if self.fail:
			raise RuntimeError("database unavailable")
		if doctype == nod_access.TICKET:
			return self._tickets(filters)
		wanted = {key: value[1] for key, value in filters.items() if isinstance(value, list)}
		if doctype == flow_verified.HD_CUSTOMER:
			if "name" in wanted:
				return [frappe._dict(name=n, erpnext_customer=e) for n, e in self.hd.items() if n in wanted["name"]]
			return [
				frappe._dict(name=n, erpnext_customer=e)
				for n, e in self.hd.items()
				if e and e in wanted["erpnext_customer"]
			]
		if doctype == flow_verified.CUSTOMER:
			return [frappe._dict(name=e, customer_name=n) for e, n in self.customers.items() if e in wanted["name"]]
		if doctype == flow_verified.DYNAMIC_LINK:
			assert filters["parenttype"] == flow_verified.CONTACT
			assert filters["link_doctype"] == flow_verified.CUSTOMER
			return [frappe._dict(parent=c, link_name=n) for c, n in self.links if c in wanted["parent"]]
		if doctype == flow_verified.CONTACT:
			return [frappe._dict(name=c, **row) for c, row in self.contacts.items() if c in wanted["name"]]
		raise AssertionError(f"unexpected read of {doctype}")

	def _tickets(self, filters: list[list[Any]]) -> list[Any]:
		teams: list[str] = []
		closed: list[str] = []
		for _doctype, field, operator, value in filters:
			if field == "agent_group" and operator == "in":
				teams = value
			if field == "status_category" and operator == "not in":
				closed = value
		pairs: dict[tuple[Any, Any], None] = {}
		for tid, row in self.tickets.items():
			if row["agent_group"] in teams and (row["status_category"] or "") not in closed:
				self.read_tickets.append(tid)
				pairs.setdefault((row["customer"], row["contact"]))
		return [frappe._dict(customer=c, contact=k) for c, k in pairs]

	# the frappe.db reader used by flow_verified
	def get_value(self, doctype: str, name: str, fieldname: str) -> Any:
		assert (doctype, fieldname) == (flow_verified.HD_CUSTOMER, "erpnext_customer")
		return self.hd.get(name)

	def exists(self, doctype: str, name: str) -> Any:
		if doctype == flow_verified.CUSTOMER:
			return name if name in self.customers else None
		return name if name in self.contacts else None

	def reader_get_all(self, doctype: str, filters: Any = None, pluck: str | None = None) -> list[Any]:
		if doctype == flow_verified.HD_CUSTOMER:
			return [n for n, e in self.hd.items() if e == filters["erpnext_customer"]]
		return [link for c, link in self.links if c == filters["parent"]]


def _nae_fixtures(site: FakeSite) -> None:
	"""The mapping fixtures of NAME-13..16 and CTX-02/CTX-09 that NAME-17 sweeps (on top of ``HDC-1`` and ``T1``)."""
	site.customer("Odalys Marn", None)  # no erpnext_customer
	site.customer("Ferran Quist", "CUST-GONE", None)  # names a deleted ERPNext Customer
	site.customer("Sable Quorn", "CUST-0007", "Sable Quorn Holdings")  # two HD Customers, one ERPNext Customer
	site.customer("Sable Quorn Ltd", "CUST-0007", None)
	site.customer("Orla Vensk", "CUST-0006", "Orla Vensk Trading")
	site.contact("CON-A", "Anselm", "Rooke")  # no Customer link
	site.contact("CON-B", "Bertrand", "Sisk", "CUST-OTHER")  # a stale link
	site.contact("CON-D", "Dorian", "Pell", "CUST-0006")
	for tid, hd, contact, status in (
		("T10", "Odalys Marn", None, "Open"),
		("T11", "Ferran Quist", None, "Open"),
		("T12", "Sable Quorn", None, "Open"),
		("T13", "Sable Quorn Ltd", None, "Open"),
		("T14", "Orla Vensk", "CON-D", "Closed"),
		("T20", "HDC-1", "CON-A", "Open"),
		("T21", "HDC-1", "CON-B", "Open"),
	):
		site.ticket(tid, hd, contact, status=status)


# A fixed clock for ``ticket_context_read``: the fake ``frappe.db`` below cannot serve System Settings (the site time zone that
# ``frappe.utils.now_datetime`` and ``rfc3339`` read), so the tests pass an aware datetime and patch ``management_read.now_datetime``.
CONTEXT_NOW = datetime.datetime(2026, 12, 10, 12, 0, 0, tzinfo=datetime.UTC)  # aware: no site time zone is read


class _ContextDb:
	"""``frappe.db`` for ``ticket_context_read`` over the same fake records the T19 build reads (NAME-17). It holds no
	appointment: the booking part of the result is not compared here."""

	def __init__(self, site: FakeSite) -> None:
		self.site = site

	def exists(self, doctype: str, name: Any = None) -> Any:
		if doctype == nod_access.TICKET:
			return name if name in self.site.tickets else None
		return self.site.exists(doctype, name)

	def get_value(self, doctype: str, name: str, fieldname: Any = None, as_dict: bool = False, **_: Any) -> Any:
		if doctype == nod_access.TICKET:
			row = self.site.tickets.get(name)
			if row is None:
				return None
			return SimpleNamespace(
				customer=row["customer"],
				contact=row["contact"],
				status_category=row["status_category"],
				modified=CONTEXT_NOW,
			)
		if doctype == flow_verified.CONTACT and fieldname == "contact_preference":
			return self.site.contacts.get(name, {}).get("contact_preference")
		return self.site.get_value(doctype, name, fieldname)

	def get_all(
		self, doctype: str, filters: Any = None, fields: Any = None, pluck: str | None = None, **_: Any
	) -> list[Any]:
		if doctype == booking.APPOINTMENT:
			return []
		return self.site.reader_get_all(doctype, filters, pluck)


class _SiteReader:
	"""``FakeSite`` through the narrow reader interface of ``flow_verified``."""

	def __init__(self, site: FakeSite) -> None:
		self._site = site
		self.get_value = site.get_value
		self.exists = site.exists
		self.get_all = site.reader_get_all


class _NameCase(_TurnCase):
	"""The T19 world: one open own-team ticket with a verified customer and contact, over the in-memory site."""

	isolate_names = False

	def setUp(self) -> None:
		super().setUp()
		self.site = FakeSite()
		self.teams = ["Team A"]
		self.checks: dict[str, Any] = {"reader": None, "permissions": False, "unrestricted": True}
		self.site.customer("HDC-1", "CUST-0001", CUSTOMER_NAME)
		self.site.contact("CON-1", "Corwin", "Halbeck", "CUST-0001")
		self.site.ticket("T1", "HDC-1", "CON-1")
		stack = ExitStack()
		self.addCleanup(stack.close)
		stack.enter_context(patch.object(frappe, "get_all", side_effect=self.site.get_all))
		stack.enter_context(
			patch.object(management_read, "require_record_reader", side_effect=self._reader_check)
		)
		stack.enter_context(
			patch.object(nod_access, "has_any_user_permission", side_effect=lambda user: self.checks["permissions"])
		)
		stack.enter_context(
			patch.object(
				nod_access, "has_unrestricted_ticket_read", side_effect=lambda user: self.checks["unrestricted"]
			)
		)
		stack.enter_context(patch.object(nod_access, "own_teams", side_effect=lambda user: list(self.teams)))

	def _reader_check(self, user: str) -> None:
		if self.checks["reader"] is not None:
			raise boundary.Forbidden(self.checks["reader"])

	def say(self, text: str, *, kinds: tuple[str, ...] = ("json",)) -> None:
		self.refused("run", self.body("run", message=text), NAME, kinds=kinds)

	def pass_(self, text: str, *, kinds: tuple[str, ...] = ("json",)) -> None:
		self.admitted("run", self.body("run", message=text), kinds=kinds)


class TestNameRefusal(_NameCase):
	# NAME-01
	def test_a_full_name_of_the_verified_customer_is_refused_in_every_spelling_form(self) -> None:
		self.say(f"what is open for {CUSTOMER_NAME}?", kinds=KINDS)
		for text in (
			"brisa tolvane",
			"BRISA TOLVANE",
			"Brisa   Tolvane",
			"Br\u00edsa Tolvane",  # an accent the record does not have
			"\uff22\uff52\uff49\uff53\uff41 \uff34\uff4f\uff4c\uff56\uff41\uff4e\uff45",  # full-width
			"Bri\u200bsa Tol\u200dvane",  # zero-width characters inserted
		):
			self.say(text)

	def test_the_verified_contact_is_refused_by_full_name_and_by_each_name_token(self) -> None:
		for text in (CONTACT_NAME, "corwin halbeck", "Is Halbeck in?", "Ask Corwin"):
			self.say(text)

	# NAME-02
	def test_single_name_tokens_need_three_letters_and_an_initial_capital(self) -> None:
		self.say("Is Tolvane on the list?")
		self.say("ask Brisa")
		self.pass_("is tolvane on the list")  # residual: lower case
		self.pass_("ask brisa")
		self.site.customer("HDC-2", "CUST-0002", "Li Wu")
		self.site.ticket("T2", "HDC-2", None)
		self.pass_("Ask Li about Wu")  # residual: a name token of two letters
		self.say("is li wu in")  # the full name is matched in any case

	# NAME-03
	def test_only_the_callers_own_team_counts_and_revoking_the_team_ends_the_match(self) -> None:
		self.site.customer("HDC-9", "CUST-0009", "Mirela Quennel")
		self.site.ticket("T9", "HDC-9", None, team="Team B")
		self.pass_("What about Mirela Quennel?")  # residual: another team's customer
		self.teams = []
		self.pass_(f"What about {CUSTOMER_NAME}?")  # the team membership is revoked
		self.teams = ["Team A"]
		self.say(f"What about {CUSTOMER_NAME}?")

	# NAME-04
	def test_misspellings_nicknames_initials_hyphens_scripts_and_descriptions_are_admitted(self) -> None:
		for text in (
			"Brysa Tolvene",
			"Bri from the clinic",
			"B. T. rang",
			"Bri-sa Tol-vane",
			"\u0411\u0440\u0438\u0441\u0430 \u0422\u043e\u043b\u0432\u0430\u043d\u0435",
			"the dentist on Market Street whose appointment moved",
		):
			self.pass_(text)

	# NAME-05
	def test_a_sentence_word_equal_to_a_customer_name_is_a_visible_false_positive(self) -> None:
		self.site.customer("HDC-3", "CUST-0003", "Will May")
		self.site.ticket("T3", "HDC-3", None)
		self.say("Will the queue clear?")
		self.pass_("When will the queue clear in may?")
		self.pass_("status of ticket HD-1042")

	# NAME-06
	def test_a_refusal_leaves_no_name_count_or_log_line(self) -> None:
		with self.assertNoLogs(level="WARNING"):
			self.say(f"{CUSTOMER_NAME} and {CONTACT_NAME}", kinds=KINDS)
		for row in self.audit_rows:
			for canary in ("Brisa", "Tolvane", "Corwin", "Halbeck", "HDC-1", "CUST-0001", "CON-1"):
				self.assertNotIn(canary, row)
			self.assertNotIn("count", row)

	# NAME-07
	def test_a_cap_a_query_error_and_a_matcher_error_each_refuse_the_turn_like_a_match(self) -> None:
		match = self._audit_for(f"What about {CUSTOMER_NAME}?")
		self.site.customer("HDC-4", "CUST-0004", "Odalys Marn")
		self.site.customer("HDC-5", "CUST-0005", "Ferran Quist")
		self.site.ticket("T4", "HDC-4", None)
		self.site.ticket("T5", "HDC-5", None)
		with patch.object(flow_names, "FLOW_NAME_SET_CAP", 2):
			self.assertEqual(self._audit_for("show the queue"), match)  # three customers, cap two
		with patch.object(flow_names, "FLOW_NAME_ROW_CAP", 2):
			self.assertEqual(self._audit_for("show the queue"), match)  # three pairs, cap two
		self.site.fail = True
		self.assertEqual(self._audit_for("show the queue"), match)
		self.site.fail = False
		with patch.object(flow_mask.NameMatcher, "matches", side_effect=RuntimeError("boom Brisa")):
			self.assertEqual(self._audit_for("show the queue"), match)
		self.pass_("show the queue")  # and nothing refuses a turn that names no one

	def _audit_for(self, text: str) -> str:
		"""The refused turn's audit row, as text (it must be the same for a match, the cap and an error)."""
		self.log_action.reset_mock()
		with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
			self.serve("run", self.body("run", message=text), "json")
		self.assertEqual(caught.exception.reason, NAME)
		self.assertNotIn("Brisa", str(caught.exception))
		return str(self.log_action.call_args)

	# NAME-09
	def test_the_name_set_costs_a_fixed_number_of_queries_whatever_the_number_of_tickets(self) -> None:
		self.pass_("show the queue")
		small = len(self.site.queries)
		self.assertEqual(sorted(set(self.site.queries)), sorted({"HD Ticket", "HD Customer", "Customer", "Contact", "Dynamic Link"}))
		for n in range(30):
			self.site.customer(f"HDC-X{n}", f"CUST-X{n}", f"Given{n} Family{n}")
			self.site.contact(f"CON-X{n}", f"Given{n}", f"Family{n}", f"CUST-X{n}")
			self.site.ticket(f"TX{n}", f"HDC-X{n}", f"CON-X{n}")
		self.site.queries.clear()
		self.pass_("show the queue")
		self.assertEqual(len(self.site.queries), small)
		self.assertEqual(small, 6)

	# NAME-10
	def test_every_turn_method_runs_t19_on_its_text_and_compact_has_none(self) -> None:
		self.say(f"about {CUSTOMER_NAME}", kinds=KINDS)
		self.refused("resume", self.body("resume", answers={"call-1": f"{CUSTOMER_NAME} please"}), NAME)
		self.assertEqual(self.site.read_tickets.count("T1"), 4)  # one build per refused turn, two bodies each
		self.site.queries.clear()
		self.admitted("compact", self.body("compact"))
		self.assertEqual(self.site.queries, [])  # compaction carries no new text: no scan, no query
		self.admitted("abort", self.body("abort"))
		self.assertEqual(self.site.queries, [])

	# NAME-11
	def test_t18_runs_before_t19_and_admission_runs_before_both(self) -> None:
		self.refused("run", self.body("run", message=CUSTOMER_NAME, attachments=["FILE-1"]), ATTACHMENT)
		self.refused("run", self.body("run", message=f"{CUSTOMER_NAME} {PHONE}"), CONTACT)
		self.assertEqual(self.site.queries, [])  # neither refusal built a name set
		self.session = ("someone.else@example.test", "Manual", self.agent)
		self.refused("run", self.body("run", message=CUSTOMER_NAME), flow_guard.FLOW_SESSION_NOT_ADMITTED)
		self.assertEqual(self.site.queries, [])

	# NAME-11 (T12 part): admission, then the shared-session rule, both before T18 and T19
	def test_a_shared_session_turn_is_refused_after_admission_and_before_t18_and_t19(self) -> None:
		other = "other.supervisor@example.test"
		self.roles[other] = [nod_access.MANAGER_ROLE, SUPERVISOR]
		shared = flow_guard.FLOW_SHARED_SESSION_REFUSAL
		accounts = {flow_pilot_policy.PILOT_ACCOUNTS_KEY: [OWNER, other]}
		with patch.dict(frappe.conf, accounts), self.as_user(other):
			for fields in (
				{"message": CUSTOMER_NAME},  # T19 would refuse
				{"message": f"call {PHONE}"},  # T18 would refuse
				{"message": "hello", "attachments": ["FILE-1"]},  # the attachment rule would refuse
				{"message": "show the queue"},  # nothing would refuse: the session is still not the caller's
			):
				self.refused("run", self.body("run", **fields), shared, kinds=KINDS)
			self.refused("resume", self.body("resume", answers={"c": CUSTOMER_NAME}), shared)
			self.refused("abort", self.body("abort"), shared)
			self.assertEqual(self.site.queries, [])  # the refusal came before any name set was built
		with self.as_user("stranger@example.test"):  # admission comes first: not admitted, not "shared"
			self.refused("run", self.body("run", message=CUSTOMER_NAME), flow_guard.FLOW_SESSION_NOT_ADMITTED)
		self.assertEqual(self.site.queries, [])
		# the owner's own turn is no shared turn: T18 first, then T19
		self.refused("run", self.body("run", message=f"{CUSTOMER_NAME} {PHONE}"), CONTACT)
		self.say(CUSTOMER_NAME)

	# NAME-13
	def test_closed_tickets_contribute_nothing_and_closing_the_last_open_one_ends_the_match(self) -> None:
		self.site.customer("HDC-6", "CUST-0006", "Orla Vensk")
		self.site.ticket("T6", "HDC-6", None, status="Closed")
		self.site.ticket("T7", "HDC-6", None, status="Resolved")
		self.pass_("What about Orla Vensk?")  # residual: a customer with closed tickets only
		self.assertNotIn("T6", self.site.read_tickets)
		self.assertNotIn("T7", self.site.read_tickets)
		self.say(f"What about {CUSTOMER_NAME}?")
		self.site.tickets["T1"]["status_category"] = "Resolved"
		self.pass_(f"What about {CUSTOMER_NAME}?")
		self.site.tickets["T1"]["status_category"] = "Paused"  # any other category is open, as in ticket_context
		self.say(f"What about {CUSTOMER_NAME}?")
		self.site.tickets["T1"]["status_category"] = ""
		self.say(f"What about {CUSTOMER_NAME}?")

	# NAME-14
	def test_an_unverified_or_ambiguous_mapping_contributes_nothing_not_even_the_contact(self) -> None:
		self.site.customer("Odalys Marn", None)  # no erpnext_customer
		self.site.customer("Ferran Quist", "CUST-GONE", None)  # names a deleted ERPNext Customer
		self.site.customer("Sable Quorn", "CUST-0007", "Sable Quorn Holdings")  # two HD Customers, one ERPNext
		self.site.customer("Sable Quorn Ltd", "CUST-0007", None)
		self.site.customer("Unrelated", "CUST-0008", "Odalys Marn")  # an ERPNext Customer equal in text; mapped to no ticket
		self.site.contact("CON-2", "Pavel", "Kryzak", "CUST-0007", "CUST-0001")
		for tid, hd in (("T10", "Odalys Marn"), ("T11", "Ferran Quist"), ("T12", "Sable Quorn"), ("T13", "Sable Quorn Ltd")):
			self.site.ticket(tid, hd, "CON-2")
		for text in (
			"Odalys Marn",
			"Ferran Quist",
			"Sable Quorn",
			"Sable Quorn Ltd",
			"Sable Quorn Holdings",
			"Pavel Kryzak",
		):
			self.pass_(f"Tell me about {text}")
		self.say(f"Tell me about {CUSTOMER_NAME}")

	# NAME-15
	def test_a_mismatched_contact_contributes_nothing_but_its_verified_customer_still_does(self) -> None:
		self.site.contact("CON-A", "Anselm", "Rooke")  # no Customer link
		self.site.contact("CON-B", "Bertrand", "Sisk", "CUST-OTHER")  # a stale link
		self.site.contact("CON-C", "Cosima", "Tarn", "CUST-0001", "CUST-OTHER")  # two Customers
		for tid, contact in (("T20", "CON-A"), ("T21", "CON-B"), ("T22", "CON-C")):
			self.site.ticket(tid, "HDC-1", contact)
		for full in ("Anselm Rooke", "Bertrand Sisk", "Cosima Tarn"):
			self.pass_(f"Ask {full}")
			self.pass_(f"Ask {full.split()[0]}")
		self.say(f"Ask {CUSTOMER_NAME}")

	# NAME-16
	def test_every_verified_name_is_refused_with_the_same_row_as_a_cap_and_an_error(self) -> None:
		self.site.customer("Venn Ardal Group", "CUST-0010", "Ivo Kestrel")
		self.site.contact("CON-3", "Mara", "Delacroix", "CUST-0010")
		self.site.ticket("T30", "Venn Ardal Group", "CON-3")
		rows = {self._audit_for(f"Look up {name}") for name in (
			"Venn Ardal Group", "Ivo Kestrel", "CUST-0010", "Mara Delacroix",
		)}
		self.assertEqual(len(rows), 1)
		with patch.object(flow_names, "FLOW_NAME_SET_CAP", 1):
			self.assertEqual({self._audit_for("show the queue")}, rows)
		self.site.fail = True
		self.assertEqual({self._audit_for("show the queue")}, rows)

	# NAME-17
	def test_t19_and_the_shared_helpers_agree_on_every_fixture_ticket(self) -> None:
		"""A ticket's customer names are in the set if and only if the ticket is open and ``verified_customer`` holds; its
		contact's names only if ``verified_contact`` holds too. (The ``ticket_context`` half of NAME-17 runs where that
		method exists, in the integrated commit.)"""
		site = self.site
		_nae_fixtures(site)
		reader = _SiteReader(site)
		expectations: list[tuple[str, bool]] = []
		for row in site.tickets.values():
			hd, contact = row["customer"], row["contact"]
			erp = flow_verified.verified_customer(hd, reader)
			customer_in_set = row["status_category"] not in ("Resolved", "Closed") and erp is not None
			sample = str(site.customers.get(erp or "", hd))
			expectations.append((f"About {sample}", customer_in_set))
			if contact in site.contacts:
				contact_in_set = customer_in_set and flow_verified.verified_contact(contact, erp, reader)
				expectations.append((f"About {site.contacts[contact]['full_name']}", contact_in_set))
		with (
			patch.object(flow_verified, "verified_customer", wraps=flow_verified.verified_customer) as customer,
			patch.object(flow_verified, "verified_contact", wraps=flow_verified.verified_contact) as contact_check,
		):
			for text, refused in expectations:
				with self.subTest(text=text):
					(self.say if refused else self.pass_)(text)
			self.assertGreater(customer.call_count, 0)  # T19 asked the shared helpers, it did not re-implement them
			self.assertGreater(contact_check.call_count, 0)
		self.assertIn(("About " + CUSTOMER_NAME, True), expectations)
		self.assertIn(("About Sable Quorn", False), expectations)

	# NAME-17, the ``ticket_context`` half
	def test_t19_agrees_with_what_ticket_context_says_for_every_fixture_ticket(self) -> None:
		"""Over the NAME-13..16 and CTX-02/CTX-09 fixtures: a ticket's customer names are refused by T19 if and only if the
		ticket is open and ``ticket_context`` returns ``customer_on_file: true``; its contact's names if and only if
		additionally the contact check behind ``contact_preference`` holds (every fixture contact has a valid preference, so a
		non-null ``contact_preference`` is exactly ``verified_contact``). Both sides call the two shared helpers."""
		site = self.site
		_nae_fixtures(site)
		for contact in site.contacts:
			site.contacts[contact]["contact_preference"] = "Phone"
		expectations: list[tuple[str, bool]] = []
		with (
			patch.object(frappe, "db", _ContextDb(site)),
			patch.object(management_read, "now_datetime", return_value=CONTEXT_NOW),
			patch.object(
				nod_access,
				"ticket_in_nod_scope",
				side_effect=lambda user, ticket: site.tickets[ticket]["agent_group"] in self.teams,
			),
			patch.object(nod_read_audit, "note_read"),
			patch.object(flow_verified, "verified_customer", wraps=flow_verified.verified_customer) as customer,
			patch.object(flow_verified, "verified_contact", wraps=flow_verified.verified_contact) as contact_check,
		):
			for tid, row in site.tickets.items():
				context = management_read.ticket_context_read(tid)
				on_file = bool(context["customer_on_file"])
				hd, contact = row["customer"], row["contact"]
				erp = flow_verified.verified_customer(hd, _SiteReader(site)) if on_file else None
				expectations.append((f"About {site.customers.get(erp or '', hd)}", on_file))
				if contact in site.contacts:
					expectations.append(
						(f"About {site.contacts[contact]['full_name']}", on_file and context["contact_preference"] is not None)
					)
			self.assertGreater(customer.call_count, 0)  # ticket_context asked the shared helpers
			self.assertGreater(contact_check.call_count, 0)
		customer_expectations = [flag for text, flag in expectations if text.startswith("About ") and flag]
		self.assertTrue(customer_expectations)  # a non-vacuous run: some names are in the set ...
		self.assertFalse(all(flag for _text, flag in expectations))  # ... and some are not
		for text, refused in expectations:
			with self.subTest(text=text):
				(self.say if refused else self.pass_)(text)

	# the caller predicate
	def test_a_caller_without_an_authorized_ticket_has_an_empty_set(self) -> None:
		for change in (
			lambda: self.checks.update(reader="ai_service_role_refused"),
			lambda: self.checks.update(permissions=True),
			lambda: self.checks.update(unrestricted=False),
			lambda: self.roles.update({OWNER: [nod_access.MANAGER_ROLE]}),  # a manager reads no individual ticket
		):
			self.checks.update(reader=None, permissions=False, unrestricted=True)
			self.roles[OWNER] = [nod_access.MANAGER_ROLE, SUPERVISOR]
			change()
			self.site.queries.clear()
			self.pass_(f"What about {CUSTOMER_NAME}?")
			self.assertEqual(self.site.queries, [])

	# TURN-01c
	def test_resume_answers_naming_a_verified_customer_are_refused_leaf_by_leaf(self) -> None:
		for answers in (
			{"call-1": f"{CUSTOMER_NAME} please"},
			{CUSTOMER_NAME: "Approve"},
			{"call-1": ["fine", {"note": f"cc {CUSTOMER_NAME}"}]},
		):
			self.refused("resume", self.body("resume", answers=answers), NAME)
		self.refused("resume", self.body("resume", answers={"c": CUSTOMER_NAME}, approval_seq=2), NAME)
		self.admitted("resume", self.body("resume", answers={"call-1": "Approve"}))
		# a name split across two leaves is admitted (residual, asserted)
		self.admitted("resume", self.body("resume", answers={"a": "brisa", "b": "tolvane"}))


# --- NAME-12 and the turn-guard part of EGR-03, with a local stub provider --------------------------------------------


class StubFlow:
	"""The Flow methods the guard lets through, and the stub provider behind them (EGR-01's local stub, in process).

	Like Flow's own ``run``, ``resume`` and ``compact``, every call keeps what it was given in the session history and
	sends the whole history to the provider: ``payloads`` is the list of actual outbound model payloads. A tool result
	enters the history only after the response masker (``flow_mask.mask_callback_body``), as it does on the callback."""

	def __init__(self) -> None:
		self.history: list[str] = []
		self.payloads: list[str] = []

	def _send(self) -> None:
		self.payloads.append(json.dumps(self.history))

	def run(self, session: str, message: str, attachments: Any = None, **_: Any) -> None:
		self.history.append(message)
		self._send()

	def resume(self, session: str, answers: Any, approval_seq: Any = None, **_: Any) -> None:
		self.history.append(json.dumps(answers))
		self._send()

	def compact(self, session: str, **_: Any) -> None:
		self._send()  # the helper model gets the session history to summarise

	def tool_result(self, body: dict[str, Any]) -> None:
		masked, _count = flow_mask.mask_callback_body(json.dumps(body))
		self.history.append(masked.decode("utf-8"))


class TestStubProviderEgress(_NameCase):
	"""NAME-12 (a typed own-team name sends nothing; an out-of-scope or misspelled name reaches the stub, the residual
	asserted exactly) and the turn-guard part of EGR-03 (contact data, attachments and names send nothing; admitted history
	and compaction carry no canary from ACC records). The synthetic-site run through the real Flow daemon is a cutover gate;
	here the stub sits where Flow's method would, behind the real gate."""

	def setUp(self) -> None:
		super().setUp()
		self.flow = StubFlow()
		self.site.customer("HDC-9", "CUST-0009", "Mirela Quennel")  # another team's customer
		self.site.ticket("T9", "HDC-9", None, team="Team B")

	def turn(self, method: str, body: dict[str, Any]) -> None:
		request = _request(f"/api/method/frappe.flow.api.api.{method}", body, "json")
		with patch.object(frappe.local, "request", request, create=True):
			make_form_dict(request)
			flow_guard.gate()
			getattr(self.flow, method)(**frappe.local.form_dict)

	def sends_nothing(self, method: str, body: dict[str, Any], code: str) -> None:
		before = (list(self.flow.history), list(self.flow.payloads))
		with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
			self.turn(method, body)
		self.assertEqual(caught.exception.reason, code)
		self.assertEqual((self.flow.history, self.flow.payloads), before)  # nothing stored, nothing sent

	# NAME-12
	def test_an_own_team_name_sends_nothing_and_an_out_of_scope_or_misspelled_name_reaches_the_stub(self) -> None:
		self.sends_nothing("run", self.body("run", message=f"what is open for {CUSTOMER_NAME}?"), NAME)
		self.sends_nothing("run", self.body("run", message=f"{CONTACT_NAME} called"), NAME)
		self.assertEqual(self.flow.payloads, [])
		typed = ["What about Mirela Quennel?", "Brysa Tolvene rang again", "ask brisa about it"]
		for text in typed:
			self.turn("run", self.body("run", message=text))
		# the residual, exactly: the typed text reached the stub, and it is the only thing that did
		self.assertEqual(self.flow.payloads[-1], json.dumps(typed))
		self.assertEqual(len(self.flow.payloads), len(typed))
		self.assertNotIn(CUSTOMER_NAME, self.flow.payloads[-1])
		self.assertNotIn(CONTACT_NAME, self.flow.payloads[-1])

	# EGR-03
	def test_contact_data_attachments_and_names_send_nothing_to_the_stub(self) -> None:
		self.sends_nothing("run", self.body("run", message=f"call {PHONE}"), CONTACT)
		self.sends_nothing("run", self.body("run", message="mail jane@example.test"), CONTACT)
		self.sends_nothing("run", self.body("run", message="account 12345678901"), CONTACT)
		self.sends_nothing("run", self.body("run", message="hello", attachments=["FILE-1"]), ATTACHMENT)
		self.sends_nothing("run", self.body("run", message=CUSTOMER_NAME), NAME)
		self.sends_nothing("resume", self.body("resume", answers={"call-1": f"{CUSTOMER_NAME} please"}), NAME)
		self.sends_nothing("resume", self.body("resume", answers={"call-1": f"call {PHONE}"}), CONTACT)
		self.assertEqual((self.flow.history, self.flow.payloads), ([], []))

	def test_the_residuals_reach_the_stub_and_nothing_else_does(self) -> None:
		"""EGR-03: a typed name T19 does not match (closed-only ticket, unverified mapping, mismatched contact, another team,
		a misspelling) does reach the stub. The test passes only because the payload is exactly the typed text."""
		site = self.site
		site.customer("HDC-C", "CUST-0006", "Orla Vensk")  # closed tickets only
		site.ticket("TC", "HDC-C", None, status="Closed")
		site.customer("Odalys Marn", None)  # no erpnext_customer
		site.ticket("TU", "Odalys Marn", None)
		site.contact("CON-B", "Bertrand", "Sisk", "CUST-OTHER")  # a stale link
		site.ticket("TM", "HDC-1", "CON-B")
		typed = [
			"What about Orla Vensk?",
			"Tell me about Odalys Marn",
			"Ask Bertrand Sisk",
			"What about Mirela Quennel?",
			"Brysa Tolvene",
		]
		for text in typed:
			self.turn("run", self.body("run", message=text))
		self.assertEqual(self.flow.payloads[-1], json.dumps(typed))
		self.assertEqual(self.flow.history, typed)  # no ACC record value was added to the history

	def test_resumed_history_and_compaction_payloads_carry_no_canary_from_acc_records(self) -> None:
		canaries = (CUSTOMER_NAME, CONTACT_NAME, "HDC-1", "CUST-0001", "CON-1", PHONE, "jane@example.test")
		self.turn("run", self.body("run", message="show the queue"))
		# a producer result that carries contact data is masked before it enters the history (#55)
		self.flow.tool_result(
			{
				"status": "ok",
				"data": {"ticket_id": "0001", "reason": f"call {PHONE} or jane@example.test", "version": "x"},
			}
		)
		self.turn("resume", self.body("resume", answers={"call-1": "Approve"}))
		self.turn("compact", self.body("compact"))
		self.assertEqual(len(self.flow.payloads), 3)
		for payload in self.flow.payloads:
			for canary in canaries:
				self.assertNotIn(canary, payload)
		self.assertIn("[redacted:phone]", self.flow.payloads[-1])  # the masked result is what compaction re-sends
		self.assertIn("[redacted:email]", self.flow.payloads[-1])
		# a compaction on a session the guard cannot verify is never admitted, so nothing is re-sent
		self.session = None
		before = list(self.flow.payloads)
		self.sends_nothing("compact", self.body("compact"), UNREADABLE)
		self.assertEqual(self.flow.payloads, before)
