"""PR #49 review (Sol, high): the test bench runs the hash-locked Flow packages the image runs.

``frappe`` 16.65 pulls ``frappe-flow`` (and, through it, ``litellm``) without hashes. The image reinstalls both with
``pip install --require-hashes --no-deps --force-reinstall -r deploy/requirements-flow.txt`` and CI does the same
on the test bench (``frappe-tests`` job, step "Install hash-locked Flow packages"). This test fails if a shard runs
against a different version or against the Frappe-source (editable) install of ``frappe-flow``.

The expected versions are read from ``deploy/requirements-flow.txt`` (CI exports ``GITHUB_WORKSPACE``; in a repo
checkout the file is found relative to this module). Only when neither exists (the app copied to a bench without the
repository) do the constants below apply; ``tests/test_deploy_pins.py`` pins the same values against the lock file.
"""

from __future__ import annotations

import json
import os
import re
import unittest
from importlib import metadata
from pathlib import Path

FALLBACK_PINS = {"frappe-flow": "0.1.30", "litellm": "1.103.2"}
LOCK_RELATIVE = Path("deploy") / "requirements-flow.txt"
PIN_LINE = re.compile(r"^([A-Za-z0-9_.-]+)==([0-9][A-Za-z0-9.+!_-]*)(?:\s.*)?$")


def _lock_file() -> Path | None:
	roots = []
	if os.environ.get("GITHUB_WORKSPACE"):
		roots.append(Path(os.environ["GITHUB_WORKSPACE"]))
	roots.append(Path(__file__).resolve().parents[4])
	for root in roots:
		candidate = root / LOCK_RELATIVE
		if candidate.is_file():
			return candidate
	return None


def locked_pins() -> dict[str, str]:
	path = _lock_file()
	if path is None:
		return dict(FALLBACK_PINS)
	pins: dict[str, str] = {}
	for line in path.read_text(encoding="utf-8").splitlines():
		match = PIN_LINE.match(line.strip())
		if match:
			pins[match.group(1).lower()] = match.group(2)
	return pins


class FlowInstallTests(unittest.TestCase):
	def test_lock_file_pins_both_packages(self) -> None:
		pins = locked_pins()
		self.assertEqual(set(pins), {"frappe-flow", "litellm"})

	def test_installed_versions_match_the_hash_locked_pins(self) -> None:
		for name, expected in locked_pins().items():
			with self.subTest(package=name):
				self.assertEqual(metadata.version(name), expected)

	def test_frappe_flow_is_not_an_editable_install(self) -> None:
		dist = metadata.distribution("frappe-flow")
		direct_url = dist.read_text("direct_url.json")
		if direct_url is None:
			return  # installed from an index artifact: no direct_url.json at all
		info = json.loads(direct_url).get("dir_info") or {}
		self.assertFalse(info.get("editable", False), "frappe-flow is an editable (Frappe-source) install")
