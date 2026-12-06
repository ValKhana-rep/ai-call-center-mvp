"""Pure-Python helper for the R11 no-oracle test (no ``frappe`` import, so root pytest loads it by path).

``count_name_leaks`` counts real occurrences of a record name (Helpdesk names HD Tickets with the
pinned ``.####`` series: zero-padded digit strings such as ``0049``, not plain autoincrement integers) in a decoded HTTP response body. A plain ``json.dumps(body).count(name)`` is unsafe for such
names: the digits also occur inside larger numbers and inside the source line numbers of the Python
traceback that Frappe puts in the top-level ``exc`` field of an error response (for example the frame
``File "apps/frappe/frappe/__init__.py", line 1145, in call`` matched ticket 1145).

What counts as an occurrence, in every dict key and every value of the body, however deeply nested:

* any string (key or value) containing the name bounded only by digits, i.e. not preceded or followed by
  another digit: ``HD-1145``, ``ticket1145`` and ``1145abc`` count, ``11450`` and ``21145`` do not;
* a numeric leaf (int or float, never bool) equal to the name's numeric value when the name is numeric
  (``1145`` and ``1145.0`` for ``"1145"``, ``49`` for ``"0049"``); for a non-numeric name the leaf's text is matched instead;
* the same rules inside any text that is itself JSON, decoded (``exc`` and ``_server_messages`` are JSON
  text inside the JSON body).

Two exclusions. First, the random ``__frappe_exc_id``: pinned Frappe (49789a17) stamps each raised
``msgprint`` entry with ``frappe.generate_hash()``, i.e. ``secrets.token_hex(28)[:56]``, 56 lowercase hex
characters, so a zero-padded name like ``0049`` can occur inside it by chance (``a0049b``). Only a value
under that exact key, in a dict that is a direct entry of the top-level ``_server_messages`` list, that
fully matches ``[0-9a-f]{56}`` is neutralised; its key, any malformed value and the key anywhere else
stay searched.

Second, inside the top-level ``exc`` field only (Frappe's server traceback, a JSON list of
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


# frappe.generate_hash(): secrets.token_hex(ceil(56 / 2))[:56] -> exactly 56 lowercase hex characters.
EXC_ID = re.compile(r"[0-9a-f]{56}")
EXC_ID_KEY = "__frappe_exc_id"


def count_name_leaks(body: Any, name: str) -> int:
	"""Number of real occurrences of ``name`` in ``body`` (see the module docstring)."""
	name = str(name)
	if not name:
		raise ValueError("name must not be empty")
	pattern = re.compile(rf"(?<![0-9]){re.escape(name)}(?![0-9])")
	numeric = int(name) if name.isascii() and name.isdigit() else None

	def text_count(text: str, in_exc: bool, srv: int = 0) -> int:
		if text.lstrip()[:1] in ("[", "{"):
			try:
				decoded = json.loads(text)
			except ValueError:
				pass
			else:
				return walk(decoded, in_exc, srv=srv)
		if in_exc:
			text = FRAME_HEADER.sub(r"\g<1><n>", text)
		return len(pattern.findall(text))

	# srv: 0 = ordinary, 1 = the decoded top-level ``_server_messages`` list, 2 = one entry of that list
	def walk(node: Any, in_exc: bool = False, top: bool = False, srv: int = 0) -> int:
		if isinstance(node, dict):
			total = 0
			for key, value in node.items():
				total += text_count(str(key), False)
				if srv == 2 and key == EXC_ID_KEY and isinstance(value, str) and EXC_ID.fullmatch(value):
					continue
				total += walk(
					value,
					in_exc or (top and key == "exc"),
					srv=1 if top and key == "_server_messages" else 0,
				)
			return total
		if isinstance(node, (list, tuple)):
			return sum(walk(item, in_exc, srv=2 if srv == 1 else 0) for item in node)
		if isinstance(node, bool) or node is None:
			return 0
		if isinstance(node, (int, float)):
			if numeric is not None:
				return int(node == numeric)
			return len(pattern.findall(str(node)))
		return text_count(str(node), in_exc, srv)

	return walk(body, top=True)
