"""S1-4c G2: the server's shape rules against the table the worker also tests.

The table is docs/receptionist/contracts/callback-details.vectors.json (the worker's
``agent/tests/test_callback_details.py`` reads the same file). A pure test: no bench record is written.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from frappe.tests.utils import FrappeTestCase

from ai_call_center import callback_details

VECTORS_RELATIVE = Path("docs/receptionist/contracts/callback-details.vectors.json")


def _vectors_path() -> Path:
	roots = []
	if os.environ.get("GITHUB_WORKSPACE"):
		roots.append(Path(os.environ["GITHUB_WORKSPACE"]))
	roots.append(Path(__file__).resolve().parents[4])
	for root in roots:
		candidate = root / VECTORS_RELATIVE
		if candidate.is_file():
			return candidate
	raise FileNotFoundError("the shared callback shape vectors are not in this checkout")


def _vectors() -> dict[str, Any]:
	data: dict[str, Any] = json.loads(_vectors_path().read_text(encoding="utf-8"))
	return data


class SharedShapeVectorsTest(FrappeTestCase):
	def test_names_follow_the_shared_table(self) -> None:
		for index, case in enumerate(_vectors()["name"]):
			with self.subTest(index=index):
				value = callback_details.clean_name(case["input"])
				self.assertEqual(value is not None, case["ok"])
				if case["ok"]:
					self.assertEqual(value, case["value"])

	def test_numbers_follow_the_shared_table(self) -> None:
		for index, case in enumerate(_vectors()["number"]):
			with self.subTest(index=index):
				value = callback_details.clean_number(case["input"])
				self.assertEqual(value is not None, case["ok"])
				if case["ok"]:
					self.assertEqual(value, case["value"])
