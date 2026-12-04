import frappe
from frappe import _

from ai_call_center.boundary import ProtectedDocument, guard_protected_write

# The binding of a grant never changes after insert (docs/12 §1.10).
IMMUTABLE_FIELDS = (
	"session",
	"ticket",
	"staff_user",
	"escalation_operation",
	"token_hash",
	"expires_at",
)
# Allowed status transitions; consumed and revoked are terminal. Expiry is derived from expires_at.
TRANSITIONS = {"pending": {"pending", "consumed", "revoked"}}


class AIHandoffGrant(ProtectedDocument):
	"""Protected AI Handoff Grant (docs/12 §1.2, §1.10): written only by ``ai_call_center.handoff`` inside
	``boundary.trusted_write()``, for every user including Administrator; every other insert, update,
	delete or rename is refused and audited. Even the trusted path cannot change the binding or leave a
	terminal status."""

	def before_validate(self) -> None:
		guard_protected_write(self, "insert" if self.is_new() else "update")

	def on_trash(self) -> None:
		guard_protected_write(self, "delete")

	def before_insert(self) -> None:
		# The grantee is always the authenticated Frappe user who asked for it, never input (OC-1).
		self.staff_user = frappe.session.user
		self.status = "pending"

	def validate(self) -> None:
		if self.is_new():
			return
		previous = self.get_doc_before_save()
		if previous is None:
			frappe.throw(_("AI Handoff Grant {0} must be loaded before it is changed.").format(self.name))
		if self.status not in TRANSITIONS.get(previous.status, set()):
			frappe.throw(
				_("AI Handoff Grant {0} cannot change from {1} to {2}.").format(
					self.name, previous.status, self.status
				)
			)
		for field in IMMUTABLE_FIELDS:
			if self.has_value_changed(field):
				frappe.throw(_("AI Handoff Grant field '{0}' is immutable after insert.").format(field))

	def before_rename(self, old_name: str, new_name: str, merge: bool = False) -> None:
		guard_protected_write(self, "rename")
		frappe.throw(_("AI Handoff Grant cannot be renamed."))
