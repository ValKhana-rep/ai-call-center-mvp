from ai_call_center.boundary import ProtectedDocument, guard_protected_write


class AIOperationEvent(ProtectedDocument):
	"""Durable §4 event row, written in the same transaction as its AI Operation (docs/12 §3, §4).

	Rows are written only as children of an ``AI Operation`` saved on the trusted journal path (the
	parent's guard covers parent-mediated writes); a direct write of the child is refused here.
	"""

	def before_validate(self) -> None:
		guard_protected_write(self, "insert" if self.is_new() else "update")

	def on_trash(self) -> None:
		guard_protected_write(self, "delete")
