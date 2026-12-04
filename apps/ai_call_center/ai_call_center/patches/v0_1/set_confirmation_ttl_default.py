"""BOOK-03: give already-seeded sites the seed-only ``AI Settings.confirmation_ttl_minutes``.

The seed (``seed/07_ai_settings.json``) only fills an unconfigured ``AI Settings``, so a site seeded
before the field existed keeps it empty. This sets the docs/12 §2 default (5 minutes) once, inside
``boundary.trusted_write()``; a value already present is never changed.
"""

import frappe

from ai_call_center.boundary import trusted_write
from ai_call_center.confirmations import DEFAULT_TTL_MINUTES, SETTINGS, TTL_FIELD


def execute() -> None:
	if frappe.db.get_single_value(SETTINGS, TTL_FIELD):
		return
	settings = frappe.get_single(SETTINGS)
	if not settings.business:
		return  # not seeded yet: the seed sets every field, this one included
	settings.set(TTL_FIELD, DEFAULT_TTL_MINUTES)
	settings.flags.ignore_links = True
	with trusted_write():
		settings.save(ignore_permissions=True)
