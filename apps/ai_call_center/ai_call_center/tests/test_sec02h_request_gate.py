"""SEC: a holder of ``AI Receptionist`` / ``AI Trusted Runtime`` acts over HTTP only through the app's own
methods (``boundary.decline_non_app_request``, run first in ``boundary.enforce``; docs/12 §1.1). The gate also
covers ``AI Automation`` (AUTO-02, ``boundary.AI_ROLE_HOLDER_ROLES``); this module tests the two roles above,
and the automation principal's coverage lives in ``test_auto02_callback.py`` (``TestConfinement``).

Committing tests over Frappe's real WSGI application (tests/support.py); everything they create is removed
in ``tearDown`` and the CI residue check asserts nothing is left.

"The handler did not run" is observed where Frappe's ``application`` hands a request over: the spies of
:func:`dispatchers` wrap ``frappe.api.handle`` (every ``/api/`` path), ``frappe.handler.handle`` (a ``cmd``
form key, which Frappe dispatches before any path), ``frappe.utils.response.download_private_file``
(``/private/files/``) and ``frappe.app.get_response`` (website routes). A declined request reaches none of
them; a staff control reaches exactly the one that serves the target. Requests run in worker threads of
this process (``support.http``), so the spies see them.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import frappe
import frappe.api
import frappe.app
import frappe.handler
import frappe.utils.response

from ai_call_center import boundary
from ai_call_center.boundary import AI_RECEPTIONIST
from ai_call_center.tests.support import Principal, http, website_assets_manifest
from ai_call_center.tests.test_sec02b_session import TRUSTED_ROLE, SessionTestCase

PING = "ai_call_center.api.ping"
JSON = {"Accept": "application/json"}
MCP_PING = {
	"jsonrpc": "2.0",
	"id": 1,
	"method": "tools/call",
	"params": {"name": "call_method", "arguments": {"method": "frappe.ping", "args": {}}},
}


@contextmanager
def dispatchers() -> Iterator[dict[str, Any]]:
	"""Spies (``wraps``: the real function still runs) on the four hand-over points of ``frappe.app``."""
	points = {
		"api": (frappe.api, "handle"),
		"cmd": (frappe.handler, "handle"),
		"private": (frappe.utils.response, "download_private_file"),
		"website": (frappe.app, "get_response"),
	}
	with ExitStack() as stack:
		yield {
			name: stack.enter_context(patch.object(module, attr, wraps=getattr(module, attr)))
			for name, (module, attr) in points.items()
		}


def calls(spies: dict[str, Any]) -> dict[str, int]:
	return {name: spy.call_count for name, spy in spies.items()}


@dataclass(frozen=True)
class Target:
	"""One non-app request. ``served_by``: the spy a user the gate does not touch reaches. ``{user}`` in a
	query value is the caller's own user name. ``control``: whether the staff control sends it too (not for
	requests whose staff outcome has side effects or needs a built desk)."""

	label: str
	method: str
	path: str
	served_by: tuple[str, ...]
	query: dict[str, str] = field(default_factory=dict)
	body: Any = None
	headers: dict[str, str] = field(default_factory=dict)
	control: bool = True


# Which spies serve a target for a user the gate does not touch: v1 RPC goes through frappe.api.handle and
# frappe.handler.handle; v2 RPC, resources, documents and MCP through frappe.api.handle alone.
API = ("api",)
RPC = ("api", "cmd")
WEBSITE = ("website",)

TARGETS = (
	Target("v1 RPC", "GET", "/api/method/frappe.ping", RPC),
	Target("v1 RPC under /api/v1", "GET", "/api/v1/method/frappe.ping", RPC),
	Target("v2 RPC", "GET", "/api/v2/method/frappe.ping", API),
	Target("v1 RPC, trailing slash", "GET", "/api/method/frappe.ping/", RPC),
	Target("v1 RPC, percent-encoded dot", "GET", "/api/method/frappe%2Eping", RPC),
	Target(  # overridden to ai_call_center.desk_guard.get_password: judged by the REQUESTED name
		"upstream name overridden to an app wrapper",
		"GET",
		"/api/method/frappe.client.get_password",
		RPC,
		query={"doctype": "User", "name": "{user}", "fieldname": "api_secret"},
	),
	Target("v1 resource", "GET", "/api/resource/ToDo", API),
	Target("v1 resource under /api/v1", "GET", "/api/v1/resource/ToDo", API),
	Target("v2 document", "GET", "/api/v2/document/ToDo", API),
	Target("v2 doctype", "GET", "/api/v2/doctype/ToDo/meta", API),
	Target("bare /api/", "GET", "/api/", API),
	Target("bare /api/v1", "GET", "/api/v1", API),
	Target("bare /api/v2/document", "GET", "/api/v2/document", API),
	Target("upload_file", "POST", "/api/method/upload_file", RPC, control=False),
	Target(
		"download_file",
		"GET",
		"/api/method/download_file",
		RPC,
		query={"file_url": "/private/files/sec-gate-none.txt"},
	),
	Target("private file", "GET", "/private/files/sec-gate-none.txt", ("private",)),
	Target("cmd on a non-API path", "GET", "/", ("cmd",), query={"cmd": "frappe.ping"}),
	Target(  # Frappe dispatches ``cmd`` before the path: the permitted URL does not matter
		"cmd conflicting with an app URL",
		"GET",
		f"/api/method/{PING}",
		("cmd",),
		query={"cmd": "frappe.ping"},
	),
	Target(
		"cmd conflicting with an allowlisted URL",
		"GET",
		"/api/method/ping",
		("cmd",),
		query={"cmd": "frappe.ping"},
	),
	# No staff control for MCP (I3, docs/12 §2.5): a staff user without a Nod role is refused by the default-deny gate
	# (``test_nod_mcp_allowlist``), so no staff identity reaches the API handler for this path any more.
	Target("MCP", "POST", "/api/v2/mcp", API, body=MCP_PING, headers=JSON, control=False),
	Target("MCP, trailing slash", "POST", "/api/v2/mcp/", API, body=MCP_PING, headers=JSON, control=False),
	Target("website page", "GET", "/login", WEBSITE),
	Target("website /mcp", "GET", "/mcp", WEBSITE),
	Target("website /app", "GET", "/app", WEBSITE, control=False),
	Target("upper-case API prefix", "GET", "/API/method/frappe.ping", WEBSITE),
)


class TestAIRoleRequestGate(SessionTestCase):
	def setUp(self) -> None:
		super().setUp()
		# Frappe renders its own HTML 403/404 pages for non-API requests; the CI site has no asset manifest
		# (``bench init --skip-assets``) and would fail while building them. Nothing else is stubbed.
		self.enterContext(website_assets_manifest())

	def request(self, who: Principal, target: Target) -> Any:
		query = {key: value.format(user=who.user) for key, value in target.query.items()}
		return http(
			target.method,
			target.path,
			headers={**who.auth, **target.headers},
			query=query or None,
			json_body=target.body,
		)

	def test_ai_role_holders_are_declined_on_every_non_app_transport(self) -> None:
		identities = {
			"receptionist only": self.ai,
			"runtime only": self.runtime,
			"both AI roles": self.residue.user("both", [AI_RECEPTIONIST, TRUSTED_ROLE]),
			"AI role and a staff role": self.residue.user("mixed", [AI_RECEPTIONIST, "System Manager"]),
		}
		control = self.residue.user("control", ["System Manager"])
		with dispatchers() as spies:
			for target in TARGETS:
				for label, who in identities.items():
					with self.subTest(identity=label, target=target.label):
						for spy in spies.values():
							spy.reset_mock()
						response = self.request(who, target)
						self.assertEqual(response.status, 403, (target.path, response.body))
						self.assertEqual(calls(spies), dict.fromkeys(spies, 0), "a handler ran")
						if isinstance(response.body, str):  # not a JSON envelope: Frappe's own error page
							self.assertIn("403 :", response.body, (target.path, "not the 403 error page"))
						self.assertNotIn("pong", json.dumps(response.body))
						self.assertNotIn(who.api_secret, json.dumps(response.body))
				if not target.control:
					continue
				# Control: a staff user reaches the target's handler, and the gate changes nothing for it.
				with self.subTest(identity="staff control", target=target.label):
					for spy in spies.values():
						spy.reset_mock()
					served = self.request(control, target)
					self.assertEqual(
						calls(spies),
						{name: int(name in target.served_by) for name in spies},
						(target.path, served.status),
					)
					with patch.object(boundary, "is_ai_role_holder", return_value=False):
						ungated = self.request(control, target)
					self.assertEqual(served.status, ungated.status, (target.path, served.body))

	def test_allowlisted_and_app_methods_still_work_for_ai_roles(self) -> None:
		password = frappe.generate_hash(length=24)
		identities = {
			"receptionist only": self.residue.user("rcpt", [AI_RECEPTIONIST], password=password),
			"runtime only": self.residue.user("rt2", [TRUSTED_ROLE], password=password),
			"both AI roles": self.residue.user("both", [AI_RECEPTIONIST, TRUSTED_ROLE], password=password),
		}
		control = self.residue.user("control", ["System Manager"])
		logout_control = http("POST", "/api/method/logout", headers=control.auth)
		for label, who in identities.items():
			with self.subTest(identity=label):
				for path in ("/api/method/ping", "/api/v1/method/ping"):
					pong = http("GET", path, headers=who.auth)
					self.assertEqual((pong.status, pong.message), (200, "pong"), path)
				self.assertEqual(http("GET", "/api/v2/method/ping", headers=who.auth).status, 200)
				logged = http("GET", "/api/method/frappe.auth.get_logged_user", headers=who.auth)
				self.assertEqual((logged.status, logged.message), (200, who.user))
				v2 = http("GET", "/api/v2/method/frappe.auth.get_logged_user", headers=who.auth)
				self.assertEqual((v2.status, v2.body.get("data")), (200, who.user))
				login = http("POST", "/api/method/login", data={"usr": who.user, "pwd": password})
				self.assertEqual(login.status, 200, login.body)
				self.assertTrue(login.cookies.get("sid"))
				logout = http("POST", "/api/method/logout", headers=who.auth)
				self.assertNotEqual(logout.status, 403, logout.body)
				self.assertEqual(logout.status, logout_control.status, logout.body)

		# The app's own methods behave exactly as before (the existing guards decide).
		rcpt, runtime, both = (identities[k] for k in ("receptionist only", "runtime only", "both AI roles"))
		ok = http("GET", f"/api/method/{PING}", headers=rcpt.auth)
		self.assertEqual((ok.status, ok.message["status"]), (200, "ok"), ok.body)
		self.assertEqual(http("GET", f"/api/method/{PING}", headers=both.auth).status, 200)
		self.assertEqual(self.start(self.runtime).status, 200)  # trusted runtime: start_session
		self.assertError(http("GET", f"/api/method/{PING}", headers=runtime.auth), 403, "forbidden")
		refused = self.start(both)  # a user that is also conversational never starts a session
		self.assertError(refused, 403, "forbidden")
		alias = http("GET", "/", headers=rcpt.auth, query={"cmd": PING})
		self.assertError(alias, 404, "route_not_supported")  # the cmd alias is still rejected by the boundary
