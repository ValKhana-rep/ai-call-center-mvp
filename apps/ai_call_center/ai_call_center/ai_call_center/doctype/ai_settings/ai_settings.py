import frappe
from frappe import _
from frappe.utils import cint

from ai_call_center.boundary import ProtectedDocument, guard_protected_write
from ai_call_center.hold_capability_contract import D04_FIELDS

PEPPER_FIELD = "pepper_secret"
# Configured values: empty in the installer's defaults-only row (Int fields are checked against
# their schema defaults separately).
CONFIG_FIELDS = ("business", "policy_version", PEPPER_FIELD)
# Session limit floors (minutes): the receptionist's session may not idle out sooner than 15 minutes
# or expire sooner than 33 minutes. A stored 0 means unset and resolves to the schema default.
SESSION_FLOORS = (("session_idle_minutes", 15), ("session_absolute_minutes", 33))


class AISettings(ProtectedDocument):
	"""Protected AI Settings (docs/12 §1.2): written only inside ``boundary.trusted_write()``, for every user
	including Administrator; every other insert, update, delete or rename is refused and audited."""

	def before_validate(self) -> None:
		if self._is_framework_install_of_empty_single():
			return
		guard_protected_write(self, "insert" if self.is_new() else "update")

	def _is_framework_install_of_empty_single(self) -> bool:
		"""The one write allowed outside ``trusted_write()``: Frappe's installer (``installer.init_singles``,
		run by ``install_app`` while ``frappe.flags.in_install`` is set) creating this Single's empty
		default row on a site where it has no stored values yet. The seed fills it inside
		``trusted_write()``; every later write goes through the guard.

		Same exemption as ``AI Automation Settings`` (AUTO-02): bound to the installer's flags, to a
		Single with no persisted values (no ``tabSingles`` row and no stored pepper) and to an
		unconfigured defaults-only document. ``frappe.flags`` is reset per request and job and is never
		request input; ``bench migrate`` does not set ``in_install``.
		"""
		return bool(
			self.is_new()
			and frappe.flags.in_install
			and self.flags.ignore_validate
			and self.flags.ignore_mandatory
			and not any(self.get(field) for field in CONFIG_FIELDS)
			and all(
				cint(self.get(df.fieldname)) == cint(df.default)
				for df in self.meta.fields
				if df.fieldtype == "Int"
			)
			and not frappe.db.get_singles_dict(self.doctype)
			and not frappe.db.exists(
				"__Auth", {"doctype": self.doctype, "name": self.doctype, "fieldname": PEPPER_FIELD}
			)
		)

	def validate(self) -> None:
		"""D-04 call hold and recovery bounds (W8c). Runs after ``before_validate``, so the write guard
		has already refused any unauthorised write. A stored 0 means unset: that field is not range-checked
		and resolves to its default for the cross-field rules."""
		for fieldname, floor in SESSION_FLOORS:
			stored = cint(self.get(fieldname))
			if stored and stored < floor:
				frappe.throw(
					_("{0} must be at least {1}.").format(_(fieldname), floor),
					frappe.ValidationError,
				)
		values: dict[str, int] = {}
		for fieldname, default, low, high in D04_FIELDS:
			stored = cint(self.get(fieldname))
			if stored and not low <= stored <= high:
				frappe.throw(
					_("{0} must be between {1} and {2}.").format(_(fieldname), low, high),
					frappe.ValidationError,
				)
			values[fieldname] = stored or default
		invite = values["call_invite_timeout_seconds"]
		initial = values["call_initial_hold_max_seconds"]
		soft = values["call_staff_hold_soft_seconds"]
		hard = values["call_staff_hold_hard_seconds"]
		max_call = values["call_max_minutes"] * 60
		if initial <= invite:
			frappe.throw(
				_("Call initial hold max must be longer than the call invite timeout."),
				frappe.ValidationError,
			)
		if soft >= hard:
			frappe.throw(
				_("Call staff hold soft limit must be shorter than the hard limit."),
				frappe.ValidationError,
			)
		if hard >= max_call:
			frappe.throw(
				_("Call staff hold hard limit must be shorter than the maximum call length."),
				frappe.ValidationError,
			)

	def on_trash(self) -> None:
		guard_protected_write(self, "delete")

	def before_rename(self, old_name: str, new_name: str, merge: bool = False) -> None:
		guard_protected_write(self, "rename")
		frappe.throw(_("AI Settings cannot be renamed."))
