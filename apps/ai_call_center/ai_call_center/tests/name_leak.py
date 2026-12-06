"""Pure-Python helper for the R11 no-oracle test (no ``frappe`` import, so root pytest loads it by path).

``count_name_leaks`` counts real occurrences of a record name (HD Ticket names are autoincrement
integers) in a decoded HTTP response body. A plain ``json.dumps(body).count(name)`` is unsafe for such
names: the digits also occur inside larger numbers and inside the source line numbers of the Python
traceback that Frappe puts in the ``exc`` / ``exception`` fields of an error response (for example the
frame ``File "apps/frappe/frappe/__init__.py", line 1145, in call`` matched ticket 1145).

What counts as an occurrence, in every key and every value of the body, however deeply nested:

* a dict key or a scalar leaf (str, int, float) that equals the name exactly;
* the name inside a text leaf, bounded by non-identifier characters on both sides (so it never matches
  inside a larger number, word or decimal), after the one narrow traceback exclusion below;
* the same rules inside any text leaf that is itself JSON, decoded (``exc`` and ``_server_messages`` are JSON
  text inside the JSON body).

The only text removed before counting is the integer of a traceback frame header, ``, line <N>, in <fn>``.
That integer is a source line number written by Python's traceback formatter; it is never request,
record or user data, so it cannot carry the name. The frame's file path and function name stay in the text
and are still searched. No field is ignored.
"""

from __future__ import annotations

import json
import re
from typing import Any

# ", line 1145, in call": the line number of a traceback frame, written by Python itself.
TRACEBACK_LINE_NUMBER = re.compile(r"(, line )\d+(?=, in \S)")


def _bounded(name: str) -> re.Pattern[str]:
	return re.compile(rf"(?<![0-9A-Za-z_])(?<!\d\.){re.escape(name)}(?![0-9A-Za-z_])(?!\.\d)")


def count_name_leaks(body: Any, name: str) -> int:
	"""Number of real occurrences of ``name`` in ``body`` (see the module docstring)."""
	name = str(name)
	if not name:
		raise ValueError("name must not be empty")
	pattern = _bounded(name)

	def walk(node: Any) -> int:
		if isinstance(node, dict):
			return sum((str(key) == name) + walk(value) for key, value in node.items())
		if isinstance(node, (list, tuple)):
			return sum(walk(item) for item in node)
		if isinstance(node, bool) or node is None:
			return 0
		if isinstance(node, (int, float)):
			return int(str(node) == name)
		text = str(node)
		if text == name:
			return 1
		stripped = text.lstrip()
		if stripped[:1] in ("[", "{"):
			try:
				decoded = json.loads(text)
			except ValueError:
				pass
			else:
				# embedded JSON text (``exc``, ``_server_messages``): its leaves and keys are searched by the
				# same rules, so each occurrence is counted once and an exact leaf is seen without quoting
				return walk(decoded)
		return len(pattern.findall(TRACEBACK_LINE_NUMBER.sub(r"\g<1><n>", text)))

	return walk(body)
