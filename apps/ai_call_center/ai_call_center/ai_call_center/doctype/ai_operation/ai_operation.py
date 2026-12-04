import frappe
from frappe import _

from ai_call_center.boundary import ProtectedDocument, guard_protected_write

# Identity and logical-request fields never change after the claim (docs/12 §3).
IMMUTABLE_FIELDS = (
	"principal_id",
	"session_id",
	"kind",
	"idempotency_key",
	"identity_key",
	"request_fingerprint",
	"external_ref",
)
TERMINAL_STATUSES = ("committed", "failed")


class AIOperation(ProtectedDocument):
	def before_validate(self) -> None:
		# Only the journal writes operations (and, through this parent, their event rows): every
		# other insert/update - native REST, Desk, Administrator included - is refused and audited.
		guard_protected_write(self, "insert" if self.is_new() else "update")

	def on_trash(self) -> None:
		guard_protected_write(self, "delete")

	def before_insert(self) -> None:
		# The principal is always the authenticated Frappe user, never request input (OC-1).
		self.principal_id = frappe.session.user

	def validate(self) -> None:
		from ai_call_center.journal import NO_SESSION, identity_key

		if not self.is_new():
			previous = self.get_doc_before_save()
			if previous and previous.status in TERMINAL_STATUSES:
				frappe.throw(
					_("AI Operation {0} is {1} and cannot be changed.").format(self.name, previous.status)
				)
			for field in IMMUTABLE_FIELDS:
				if self.has_value_changed(field):
					frappe.throw(_("AI Operation field '{0}' is immutable after insert.").format(field))

		self.session_id = self.session_id or NO_SESSION
		self.identity_key = identity_key(self.principal_id, self.session_id, self.kind, self.idempotency_key)

	def before_rename(self, old_name: str, new_name: str, merge: bool = False) -> None:
		# AI Action Log rows snapshot the operation name; a rename (even forced) must never orphan them.
		frappe.throw(_("AI Operation cannot be renamed."))
