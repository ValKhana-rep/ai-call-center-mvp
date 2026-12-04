"""FND-02: align FND-01's physical field names with docs/12 §3 (copies existing values).

AI Operation: principal -> principal_id, canonical_request_hash -> request_fingerprint,
external_op_ref -> external_ref; the removed status `rejected` becomes `failed`.
AI Action Log: reference_doctype/reference_name -> target_doctype/target_name.
Old columns are left in place (Frappe never drops columns on migrate) and are no longer used.
"""

import frappe
from frappe.model.utils.rename_field import rename_field

RENAMES = {
	"AI Operation": (
		("principal", "principal_id"),
		("canonical_request_hash", "request_fingerprint"),
		("external_op_ref", "external_ref"),
	),
	"AI Action Log": (
		("reference_doctype", "target_doctype"),
		("reference_name", "target_name"),
	),
}


def execute() -> None:
	for doctype, pairs in RENAMES.items():
		for old, new in pairs:
			if frappe.db.has_column(doctype, old):
				rename_field(doctype, old, new)
	frappe.db.sql("UPDATE `tabAI Operation` SET status = 'failed' WHERE status = 'rejected'")
