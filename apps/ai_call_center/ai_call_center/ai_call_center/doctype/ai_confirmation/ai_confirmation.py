import frappe
from frappe import _

from ai_call_center.boundary import ProtectedDocument, guard_protected_write

# The binding of a confirmation never changes after insert (docs/12 §3 "BOOK-03 confirmation library").
IMMUTABLE_FIELDS = (
	"principal_id",
	"session",
	"contact",
	"customer",
	"action",
	"service_code",
	"slot_id",
	"resource_id",
	"slot_starts_at",
	"slot_ends_at",
	"target_doctype",
	"target_name",
	"version",
	"canonical_hash",
	"token_hash",
	"proposal_operation",
	"expires_at",
)
# Allowed status transitions; consumed, expired and revoked are terminal.
TRANSITIONS = {
	"pending": {"pending", "confirmed", "expired", "revoked"},
	"confirmed": {"confirmed", "consumed", "expired", "revoked"},
}


class AIConfirmation(ProtectedDocument):
	"""Protected AI Confirmation (docs/12 §1.2, §3): written only by ``ai_call_center.confirmations``
	inside ``boundary.trusted_write()``, for every user including Administrator; every other insert,
	update, delete or rename is refused and audited. Even the trusted path cannot change the binding
	or leave a terminal status."""

	def before_validate(self) -> None:
		guard_protected_write(self, "insert" if self.is_new() else "update")

	def on_trash(self) -> None:
		guard_protected_write(self, "delete")

	def before_insert(self) -> None:
		# The proposing principal is always the authenticated Frappe user, never input (OC-1).
		self.principal_id = frappe.session.user
		self.status = "pending"

	def validate(self) -> None:
		if self.is_new():
			return
		previous = self.get_doc_before_save()
		if previous is None:
			frappe.throw(_("AI Confirmation {0} must be loaded before it is changed.").format(self.name))
		if self.status not in TRANSITIONS.get(previous.status, set()):
			frappe.throw(
				_("AI Confirmation {0} cannot change from {1} to {2}.").format(
					self.name, previous.status, self.status
				)
			)
		for field in IMMUTABLE_FIELDS:
			if self.has_value_changed(field):
				frappe.throw(_("AI Confirmation field '{0}' is immutable after insert.").format(field))

	def before_rename(self, old_name: str, new_name: str, merge: bool = False) -> None:
		guard_protected_write(self, "rename")
		frappe.throw(_("AI Confirmation cannot be renamed."))
