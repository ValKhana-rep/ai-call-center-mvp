"""I6 upstream compatibility helpers, without a Frappe site (no ``frappe`` import anywhere in this module).

* :func:`ai_call_center.session_ids.stored_sid`: the stored form of a session id on both Frappe versions. Frappe
  v16.65.0 exposes ``frappe.sessions.hash_sid`` and stores sha256; v16.56.0 has no helper and stores the raw sid.
  Both paths are driven by a stub ``frappe.sessions`` module.
* :func:`ai_call_center.upstream_compat.optional_module`: only a module that is itself absent becomes None (Helpdesk
  v16.2.0 removed ``helpdesk.api.settings.email``); any other import failure propagates (fail closed).

Run without bench: ``python -I -m unittest ai_call_center.tests.test_i6_upstream_compat`` with ``apps/ai_call_center``
on ``sys.path``.
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from ai_call_center import session_ids, upstream_compat

RAW = "2c1f0e9a-raw-session-id"


def _sha256_hash_sid(sid: str) -> str:
	"""Same contract as ``frappe.sessions.hash_sid`` (v16.65.0 sessions.py:30-40)."""
	if not sid or sid == "Guest":
		return sid
	return hashlib.sha256(sid.encode()).hexdigest()


def _sessions_stub(*, with_helper: bool) -> ModuleType:
	module = ModuleType("frappe.sessions")
	if with_helper:
		module.hash_sid = _sha256_hash_sid  # type: ignore[attr-defined]
	return module


class StoredSidTests(unittest.TestCase):
	def _with_frappe_sessions(self, module: ModuleType):
		stubs = {"frappe": ModuleType("frappe"), "frappe.sessions": module}
		return patch.dict(sys.modules, stubs)

	def test_v16_56_without_helper_stores_the_raw_sid(self) -> None:
		with self._with_frappe_sessions(_sessions_stub(with_helper=False)):
			self.assertIsNone(session_ids.upstream_hash_sid())
			self.assertEqual(session_ids.stored_sid(RAW), RAW)

	def test_v16_65_with_helper_stores_the_upstream_hash(self) -> None:
		with self._with_frappe_sessions(_sessions_stub(with_helper=True)):
			self.assertIs(session_ids.upstream_hash_sid(), _sha256_hash_sid)
			stored = session_ids.stored_sid(RAW)
			self.assertEqual(stored, hashlib.sha256(RAW.encode()).hexdigest())
			self.assertNotEqual(stored, RAW)

	def test_guest_and_empty_pass_through_on_both_paths(self) -> None:
		for with_helper in (False, True):
			with (
				self.subTest(with_helper=with_helper),
				self._with_frappe_sessions(_sessions_stub(with_helper=with_helper)),
			):
				self.assertEqual(session_ids.stored_sid("Guest"), "Guest")
				self.assertEqual(session_ids.stored_sid(""), "")

	def test_a_non_callable_attribute_is_not_the_helper(self) -> None:
		module = _sessions_stub(with_helper=False)
		module.hash_sid = "not callable"  # type: ignore[attr-defined]
		with self._with_frappe_sessions(module):
			self.assertIsNone(session_ids.upstream_hash_sid())
			self.assertEqual(session_ids.stored_sid(RAW), RAW)

	def test_helper_is_resolved_on_every_call_not_cached_at_import(self) -> None:
		with self._with_frappe_sessions(_sessions_stub(with_helper=False)):
			self.assertEqual(session_ids.stored_sid(RAW), RAW)
		with self._with_frappe_sessions(_sessions_stub(with_helper=True)):
			self.assertNotEqual(session_ids.stored_sid(RAW), RAW)

	def test_upstream_helper_is_used_as_is(self) -> None:
		calls: list[str] = []

		def spy(sid: str) -> str:
			calls.append(sid)
			return "stored:" + sid

		module = _sessions_stub(with_helper=False)
		module.hash_sid = spy  # type: ignore[attr-defined]
		with self._with_frappe_sessions(module):
			self.assertEqual(session_ids.stored_sid(RAW), "stored:" + RAW)
		self.assertEqual(calls, [RAW])


class OptionalModuleTests(unittest.TestCase):
	def test_an_existing_module_is_returned(self) -> None:
		self.assertIs(upstream_compat.optional_module("json"), __import__("json"))

	def test_an_absent_leaf_module_is_none(self) -> None:
		# Helpdesk >= 16.2.0: ``helpdesk.api.settings`` still exists, ``email`` does not.
		package = ModuleType("i6pkg")
		package.__path__ = []  # type: ignore[attr-defined]
		with patch.dict(sys.modules, {"i6pkg": package}):
			self.assertIsNone(upstream_compat.optional_module("i6pkg.email"))

	def test_an_absent_top_level_module_is_none(self) -> None:
		self.assertIsNone(upstream_compat.optional_module("i6_no_such_top_level_module"))

	def test_a_missing_dependency_of_an_existing_module_propagates(self) -> None:
		# An existing module whose own import fails must not be mistaken for an absent one (fail closed).
		with tempfile.TemporaryDirectory() as root:
			package = Path(root) / "i6tmp_pkg"
			package.mkdir()
			(package / "__init__.py").write_text("", encoding="utf-8")
			(package / "email.py").write_text(
				textwrap.dedent(
					"""
					import i6_missing_dependency_for_test  # noqa: F401
					"""
				),
				encoding="utf-8",
			)
			sys.path.insert(0, root)
			try:
				with self.assertRaises(ModuleNotFoundError) as raised:
					upstream_compat.optional_module("i6tmp_pkg.email")
				self.assertEqual(raised.exception.name, "i6_missing_dependency_for_test")
			finally:
				sys.path.remove(root)
				for key in [k for k in sys.modules if k.startswith("i6tmp_pkg")]:
					del sys.modules[key]


class RemovedHelpdeskEndpointTests(unittest.TestCase):
	"""``upstream_guard`` cannot be imported without Frappe, so the refusal it installs for a removed endpoint is
	checked with the same contract: a function that raises for every caller and is never a pass-through."""

	def test_removed_endpoint_stand_in_contract(self) -> None:
		source = (Path(session_ids.__file__).parent / "upstream_guard.py").read_text(encoding="utf-8")
		self.assertIn("optional_module(HELPDESK_EMAIL_MODULE)", source)
		self.assertIn("helpdesk_create_email_account = _removed_upstream", source)
		self.assertIn(
			'raise frappe.PermissionError("helpdesk_create_email_account_removed_upstream")', source
		)


if __name__ == "__main__":
	unittest.main()
