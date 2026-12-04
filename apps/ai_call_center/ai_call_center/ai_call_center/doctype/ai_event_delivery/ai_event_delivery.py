import frappe
from frappe import _

from ai_call_center.boundary import ProtectedDocument, guard_protected_write

# The event itself never changes after insert (docs/12 §4.1); only the delivery state moves.
IMMUTABLE_FIELDS = (
	"event_id",
	"event_type",
	"schema_version",
	"origin",
	"operation",
	"entity_type",
	"entity_id",
	"transition_ordinal",
	"occurred_at",
	"correlation_id",
	"payload",
)

# Allowed delivery-state transitions (docs/12 §4, §4.1). `delivered` is terminal: a confirmed
# delivery is never retried or changed; `dead_letter` leaves only through an authorized manual retry.
TRANSITIONS: dict[str, frozenset[str]] = {
	"pending": frozenset({"leased", "dead_letter"}),
	# `leased` -> `delivered`: a signed callback for the active attempt may arrive before the sender
	# has recorded the acceptance (AUTO-02 chunk d); the sender then never overwrites it.
	"leased": frozenset({"accepted", "delivered", "retry_wait", "dead_letter", "unknown"}),
	"accepted": frozenset({"delivered", "retry_wait", "dead_letter", "unknown"}),
	"retry_wait": frozenset({"leased", "retry_wait", "dead_letter"}),
	"unknown": frozenset({"delivered", "retry_wait", "dead_letter", "unknown"}),
	"dead_letter": frozenset({"retry_wait"}),
	"delivered": frozenset(),
}


class AIEventDelivery(ProtectedDocument):
	"""Durable, deduplicated outbound event and its delivery state (AUTO-02, docs/12 §4.1).

	Written only by ``ai_call_center.events`` / ``ai_call_center.delivery`` inside
	``boundary.trusted_write()``; every other insert, update or delete is refused for every user,
	Administrator included, and audited (FND-02 protected-record mechanism).
	"""

	def before_validate(self) -> None:
		guard_protected_write(self, "insert" if self.is_new() else "update")

	def on_trash(self) -> None:
		guard_protected_write(self, "delete")

	def validate(self) -> None:
		if self.is_new():
			return
		previous = self.get_doc_before_save()
		if not previous:
			return
		if previous.delivery_status == "delivered":
			frappe.throw(_("AI Event Delivery {0} is delivered and cannot be changed.").format(self.name))
		for field in IMMUTABLE_FIELDS:
			if self.has_value_changed(field):
				frappe.throw(_("AI Event Delivery field '{0}' is immutable.").format(field))
		if self.delivery_status != previous.delivery_status and self.delivery_status not in TRANSITIONS.get(
			previous.delivery_status, frozenset()
		):
			frappe.throw(
				_("AI Event Delivery cannot move from {0} to {1}.").format(
					previous.delivery_status, self.delivery_status
				)
			)

	def before_rename(self, old_name: str, new_name: str, merge: bool = False) -> None:
		frappe.throw(_("AI Event Delivery cannot be renamed."))
