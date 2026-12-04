import frappe
from frappe import _

from ai_call_center.boundary import ProtectedDocument, guard_protected_write


class AIVerificationChallenge(ProtectedDocument):
	"""Protected AI Verification Challenge (docs/12 §1.2): written only inside ``boundary.trusted_write()``, for every user
	including Administrator; every other insert, update, delete or rename is refused and audited."""

	def before_validate(self) -> None:
		guard_protected_write(self, "insert" if self.is_new() else "update")

	def on_trash(self) -> None:
		guard_protected_write(self, "delete")

	def before_rename(self, old_name: str, new_name: str, merge: bool = False) -> None:
		guard_protected_write(self, "rename")
		frappe.throw(_("AI Verification Challenge cannot be renamed."))
