"""D13: block the ACC desk module for AI principals that already exist.

New and edited Users get the block from ``desk_access.block_acc_module_for_ai_principals`` (a User ``validate``
hook). This adds the same ``Block Module`` row, directly and without saving the User, to every user that already
holds an AI principal role, so the three ACC Workspaces and the Dock rows stay hidden from them.
"""

import frappe

from ai_call_center import desk_access


def execute() -> None:
	roles = sorted(desk_access.ai_principal_roles())
	users = frappe.get_all(
		"Has Role", filters={"role": ["in", roles], "parenttype": "User"}, pluck="parent", distinct=True
	)
	for user in users:
		if user == "Administrator" or frappe.db.exists(
			"Block Module", {"parent": user, "parenttype": "User", "module": desk_access.ACC_MODULE}
		):
			continue
		frappe.get_doc(
			{
				"doctype": "Block Module",
				"parent": user,
				"parenttype": "User",
				"parentfield": "block_modules",
				"module": desk_access.ACC_MODULE,
			}
		).insert(ignore_permissions=True)
		frappe.clear_document_cache("User", user)
