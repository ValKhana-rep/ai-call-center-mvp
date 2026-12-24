"""L-68: replace the ``filters`` text of ``Access Log`` rows that name the callback name or number field.

Rows written before ``callback_details.mask_access_log`` existed still hold the filter. Only that column of those
rows changes (``modified`` stays, no row is removed, Access Log is not cleared). A masked row names neither field,
so a second run changes nothing. Prints a count only.
"""

import frappe

from ai_call_center.callback_details import FILTER_MARKER, NAME_FIELD, NUMBER_FIELD

# LOCATE, not LIKE: ``_`` is a LIKE wildcard. The column's collation ignores case.
_NAMED = "LOCATE(%(name)s, `filters`) > 0 OR LOCATE(%(number)s, `filters`) > 0"


def execute() -> None:
	params = {"name": NAME_FIELD, "number": NUMBER_FIELD, "marker": FILTER_MARKER}
	count = frappe.db.sql(f"SELECT COUNT(*) FROM `tabAccess Log` WHERE {_NAMED}", params)[0][0]
	if count:
		frappe.db.sql(f"UPDATE `tabAccess Log` SET `filters` = %(marker)s WHERE {_NAMED}", params)
	print(f"callback filter mask: {count} Access Log row(s)")
