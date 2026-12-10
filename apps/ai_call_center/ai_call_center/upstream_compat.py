"""Import helper for upstream modules that a Frappe app version may have removed (I6, Helpdesk v16.2.0).

:func:`optional_module` returns the module, or None only when the module named is itself absent. Every other import
error propagates, so a broken install or a missing parent package still fails the import of the guard module rather
than silently dropping a guard (fail closed).
"""

from __future__ import annotations

import importlib
from types import ModuleType


def optional_module(name: str) -> ModuleType | None:
	"""``importlib.import_module(name)``, or None when exactly ``name`` does not exist."""
	try:
		return importlib.import_module(name)
	except ModuleNotFoundError as exc:
		if exc.name == name:
			return None
		raise
