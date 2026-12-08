"""Keeps plaintext API keys out of Frappe's change history (X-03).

Frappe's ``Version`` doctype records every changed field of a tracked DocType in its ``data`` JSON
(``frappe/core/doctype/version/version.py``, ``get_diff``). ``User.api_key`` is a plain Data field,
so each key rotation would write the old and the new key into ``tabVersion``. ``User.api_secret``
is a Password field and is already masked by Frappe. This guard runs on ``Version`` ``before_insert``
(``doc_events`` in hooks.py) and replaces every non-empty ``api_key`` value of a ``User`` version
with :data:`REDACTED` before the row is written. Everything else in the change record is kept as it
is. It never raises into the saving transaction.

Shapes of ``Version.data`` in the pinned Frappe (``get_diff``):

* ``changed``: ``[[fieldname, old, new], ...]``, for top-level fields such as ``api_key``
* ``added`` / ``removed``: ``[[table_fieldname, {child row}], ...]``
* ``row_changed``: ``[[table_fieldname, idx, row_name, [[child_field, old, new], ...]], ...]``

The ``[fieldname, old, new]`` shape and any ``"api_key"`` dict key are masked at any depth.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

import frappe

REDACTED = "[REDACTED]"
FIELD = "api_key"
USER = "User"
# Stored instead of unparseable data that contains ``api_key`` (fail closed; the text is not kept).
UNPARSEABLE = json.dumps({"redacted": REDACTED, "reason": "unparseable version data"}, separators=(",", ":"))


def _redact(value: Any) -> Any:
	return value if value in (None, "") else REDACTED


def _mask(node: Any) -> Any:
	if isinstance(node, dict):
		return {k: (_redact(v) if k == FIELD else _mask(v)) for k, v in node.items()}
	if isinstance(node, list):
		if len(node) >= 2 and node[0] == FIELD:
			return [node[0], *(_redact(v) for v in node[1:])]
		return [_mask(v) for v in node]
	return node


def mask_version_data(data: str | None) -> str | None:
	"""Return ``data`` with every non-empty ``api_key`` value replaced by :data:`REDACTED`.

	Returns the input object unchanged when there is nothing to mask or when it is not a JSON string.
	Fails closed: data that is not parseable JSON but contains ``api_key`` is replaced by
	:data:`UNPARSEABLE` (a redacted placeholder), so the key text is never stored. Never raises (any masking error also yields :data:`UNPARSEABLE`); a
	masking failure is logged by exception type only, never with the data.
	"""
	if not isinstance(data, str) or FIELD not in data:
		return data
	try:
		parsed = json.loads(data)
		masked = _mask(parsed)
		if masked == parsed:
			return data
		return json.dumps(masked, separators=(",", ":"), ensure_ascii=False)
	except ValueError:
		return UNPARSEABLE  # the early return above guarantees FIELD is in data
	except Exception as exc:  # the saving transaction must never fail here
		with contextlib.suppress(Exception):
			frappe.logger("ai_call_center.version_guard").error(
				f"version data replaced (fail closed): {type(exc).__qualname__}"
			)
		return UNPARSEABLE  # fail closed: never store data we could not mask


def mask_user_version(doc: Any, method: str | None = None) -> None:
	"""``Version`` before_insert: mask ``api_key`` in the change record of a ``User`` (X-03).

	Only ``User`` versions are touched. Must return None (a return value would replace the doc).
	"""
	if getattr(doc, "ref_doctype", None) != USER:
		return
	doc.data = mask_version_data(doc.data)
