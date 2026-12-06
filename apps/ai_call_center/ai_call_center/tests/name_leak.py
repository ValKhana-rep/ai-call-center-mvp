"""Pure-Python helper for the R11 no-oracle test (no ``frappe`` import, so root pytest loads it by path).

``count_name_leaks`` counts real occurrences of a record name (HD Ticket names are autoincrement
integers) in a decoded HTTP response body. A plain ``json.dumps(body).count(name)`` is unsafe for such
names: the digits also occur inside larger numbers and inside the source line numbers of the Python
traceback that Frappe puts in the top-level ``exc`` field of an error response (for example the frame
``File "apps/frappe/frappe/__init__.py", line 1145, in call`` matched ticket 1145).

What counts as an occurrence, in every dict key and every value of the body, however deeply nested:

* any string (key or value) containing the name bounded only by digits, i.e. not preceded or followed by
  another digit: ``HD-1145``, ``ticket1145`` and ``1145abc`` count, ``11450`` and ``21145`` do not;
* a numeric leaf (int or float, never bool) equal to the name's numeric value when the name is numeric
  (``1145`` and ``1145.0`` for ``"1145"``); for a non-numeric name the leaf's text is matched instead;
* the same rules inside any text that is itself JSON, decoded (``exc`` and ``_server_messages`` are JSON
  text inside the JSON body).

The single exclusion: inside the top-level ``exc`` field only (Frappe's server traceback, a JSON list of
traceback text), the line number of a genuine Python frame header, a whole line matching
``File "<path>", line <N>, in <function>``. That integer is a source position written by Python's
traceback formatter, never request, record or user data. The frame's path, function and every other line
(including the exception message line) stay searched. Everywhere else, including ``exception``,
``_server_messages`` and any text that merely looks like a frame header, nothing is excluded.
"""

from __future__ import annotations

import json
import re
from typing import Any

# A whole traceback frame header line; only its line number is neutralised, and only inside ``exc``.
FRAME_HEADER = re.compile(r'^([ \t]*File "[^"\n]*", line )\d+(?=, in [^\n]+$)', re.MULTILINE)


def count_name_leaks(body: Any, name: str) -> int:
	"""Number of real occurrences of ``name`` in ``body`` (see the module docstring)."""
	name = str(name)
	if not name:
		raise ValueError("name must not be empty")
	pattern = re.compile(rf"(?<![0-9]){re.escape(name)}(?![0-9])")
	numeric = int(name) if name.isascii() and name.isdigit() else None

	def text_count(text: str, in_exc: bool) -> int:
		if text.lstrip()[:1] in ("[", "{"):
			try:
				decoded = json.loads(text)
			except ValueError:
				pass
			else:
				return walk(decoded, in_exc)
		if in_exc:
			text = FRAME_HEADER.sub(r"\g<1><n>", text)
		return len(pattern.findall(text))

	def walk(node: Any, in_exc: bool = False, top: bool = False) -> int:
		if isinstance(node, dict):
			return sum(
				text_count(str(key), False) + walk(value, in_exc or (top and key == "exc"))
				for key, value in node.items()
			)
		if isinstance(node, (list, tuple)):
			return sum(walk(item, in_exc) for item in node)
		if isinstance(node, bool) or node is None:
			return 0
		if isinstance(node, (int, float)):
			if numeric is not None:
				return int(node == numeric)
			return len(pattern.findall(str(node)))
		return text_count(str(node), in_exc)

	return walk(body, top=True)
