import frappe
from frappe import _

from ai_call_center.boundary import ProtectedDocument, guard_protected_write


class AIActionLog(ProtectedDocument):
	def before_validate(self) -> None:
		# Only the app's server-side audit path writes rows, for every user incl. Administrator.
		guard_protected_write(self, "insert" if self.is_new() else "update")

	def before_save(self) -> None:
		if not self.is_new():
			frappe.throw(_("AI Action Log is append-only and cannot be modified."))

	def before_rename(self, old_name: str, new_name: str, merge: bool = False) -> None:
		frappe.throw(_("AI Action Log is append-only and cannot be renamed."))

	def on_trash(self) -> None:
		guard_protected_write(self, "delete")
		frappe.throw(_("AI Action Log is append-only and cannot be deleted."))
