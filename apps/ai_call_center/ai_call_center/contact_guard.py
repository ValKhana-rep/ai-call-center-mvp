"""Contact field protection and native-denial audit (SEC-02c, OC-10 for Contact; docs/12 §1.6).

The guard ADDS NO PERMISSIONS. Frappe's own role/document permissions decide whether a caller may
save a Contact at all; on top of that, a change to a sensitive field (owner decision S5) is allowed
only for:

1. **Authorized staff:** Administrator, or a user who is not an AI principal, holds the permission
   type (``create`` for an insert, ``write`` otherwise) on Contact through a role permission that is
   NOT owner-only (``if_owner``), and passes Frappe's own document check
   (``frappe.has_permission("Contact", ptype, doc)``, share permissions ignored). The owner-only rule
   that Frappe grants the automatic ``All`` role on Contact therefore never authorizes a sensitive
   change, and holding a staff role is not enough without the document-level permission. One
   native-preserving exception: a desk (System) user holding the Helpdesk ``Agent`` role may CREATE
   a Contact with sensitive fields when Frappe's own ``create`` check passes - Helpdesk 16.1.0 lets
   every agent create contacts (``helpdesk.api.contact.create_contact``, ungated "Create" button),
   relying on ``All``'s create, which Frappe never restricts to owners. Editing stays as above.
2. **Native system automation:** ``doc.flags.ignore_permissions`` (``User.create_contact``,
   Communication auto-create, CRM lead/deal conversion, ...) or ``frappe.flags.in_import`` /
   ``in_migrate`` / ``in_patch`` / ``in_install`` (Data Import, migrations, the app's seed).
3. **The app's trusted profile path** (SEC-02f ``update_profile_field``): a document marked with
   :func:`mark_profile_update` may change only ``first_name`` (display name; ``full_name`` follows) and
   the custom ``contact_preference`` (plus the ``ai_operation`` reference) - nothing else, whoever
   the caller is and whatever other flag is set. ``doc.flags`` can never be set from request input
   (Frappe reserves the ``flags`` key).

Everyone else (AI principals, portal/website users, Guest, owner-only users, staff without the
document permission) is refused: :class:`ContactFieldProtected` (``frappe.PermissionError``, HTTP
403), nothing is written, and the refusal is recorded through :func:`boundary.record_denial` so that
``boundary.after_request`` writes exactly one durable ``AI Action Log`` row in its own transaction,
naming the Contact and the refused field NAMES (never values), even when Frappe answers HTTP 200
(``frappe.client.bulk_update``, MCP tool errors).

Why ``validate`` and not permlevels: Frappe silently resets unauthorized permlevel changes
(``Document.validate_higher_perm_levels`` -> ``reset_values_if_no_permlevel_access``), which leaves
nothing to refuse or audit. :func:`validate_contact` runs after the Contact controller's own
``validate`` (derived ``full_name``/``email_id``/``phone``/``mobile_no`` already recomputed) and
compares the document with ``get_doc_before_save()`` (an insert is compared with an empty Contact).
Direct child-row writes (``/api/resource/Contact Email`` etc.) never run the parent's ``validate``,
so the child DocTypes are hooked as well (:func:`validate_contact_child`, :func:`on_contact_child_trash`).
Rename and merge bypass ``validate``: :func:`before_contact_rename` applies the same rule.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.model import no_value_fields, table_fields
from frappe.model.document import Document
from frappe.utils import cint, cstr

from ai_call_center import boundary

CONTACT = "Contact"
CUSTOMER = "Customer"
# S5: name fields, email addresses, phone numbers (incl. the values Contact derives from its rows).
SENSITIVE_SCALARS = (
	"first_name",
	"middle_name",
	"last_name",
	"full_name",
	"email_id",
	"phone",
	"mobile_no",
)
# Sensitive child tables -> the row fields that matter (``links``: only rows linking a Customer).
SENSITIVE_ROWS: dict[str, tuple[str, ...]] = {
	"email_ids": ("email_id", "is_primary"),
	"phone_nos": ("phone", "is_primary_phone", "is_primary_mobile_no"),
	"links": ("link_doctype", "link_name"),
}
# Child DocType of a Contact table -> its parentfield (direct child-row writes).
CHILD_TABLES = {"Contact Email": "email_ids", "Contact Phone": "phone_nos", "Dynamic Link": "links"}
CHILD_DOCTYPES = {table: child for child, table in CHILD_TABLES.items()}
# AI principals never edit sensitive Contact fields natively, whatever other roles they hold.
AI_ROLES = frozenset({boundary.AI_RECEPTIONIST, "AI Trusted Runtime"})
# Staff roles whose NATIVE create (Helpdesk agents: via the automatic All role) is preserved for an
# insert only; they never authorize a sensitive edit, rename or merge (docs/12 §1.6).
NATIVE_CREATE_ROLES = frozenset({"Agent"})
# The SEC-02f trusted profile path (update_profile_field): the only fields it may change.
PROFILE_UPDATE_FLAG = "ai_profile_update"
PROFILE_FIELDS = frozenset({"first_name", "full_name", "contact_preference", "ai_operation"})
AUTOMATION_FLAGS = ("in_import", "in_migrate", "in_patch", "in_install")
RESULT_CODE = "protected_field"


class ContactFieldProtected(frappe.PermissionError):
	"""A sensitive Contact field change by a caller the guard does not authorize (HTTP 403)."""


# --- helpers for the trusted profile path (used by SEC-02f) ----------------------------------------


def set_updater_reference(doc: Document, correlation_id: str) -> None:
	"""Make Frappe's ``Version`` row of this save carry the request's correlation id
	(``Version.data.updater_reference``; Contact has ``track_changes`` via the seeded Property Setter).
	Same shape as Frappe's own references (Data Import, Assignment Rule): a dict with a ``label``."""
	doc.flags.updater_reference = {
		"label": f"via ai_call_center ({correlation_id})",
		"correlation_id": correlation_id,
	}


def mark_profile_update(doc: Document, correlation_id: str) -> None:
	"""Mark ``doc`` as written by the trusted profile path: only :data:`PROFILE_FIELDS` may change."""
	doc.flags.ai_profile_update = True
	set_updater_reference(doc, correlation_id)


# --- change detection --------------------------------------------------------------------------


def _scalar(value: Any) -> str:
	return "" if value is None else cstr(value)


def _get(doc: Any, fieldname: str) -> Any:
	return None if doc is None else doc.get(fieldname)


def _sensitive_rows(doc: Any, fieldname: str) -> list[tuple[str, ...]]:
	if doc is None:
		return []
	rows = []
	for row in doc.get(fieldname) or []:
		if fieldname == "links" and row.get("link_doctype") != CUSTOMER:
			continue
		# ``idx`` is persisted position: Frappe keeps a truthy client ``idx`` on a parent save and
		# ``customer_of`` orders by it, so list order alone is not enough.
		rows.append(
			(
				*(_scalar(row.get(f)) for f in SENSITIVE_ROWS[fieldname]),
				_scalar(cint(row.get("idx"))),
				_scalar(row.get("name")),
			)  # position and row identity
		)
	# Row ORDER is identifying (``customer_of`` / ``Contact.autoname`` take the first Customer link,
	# the primary e-mail/phone follows the rows): never sort.
	return rows


def foreign_row_tables(doc: Any, before: Any) -> set[str]:
	"""Tables of the sensitive child tables (every row, whatever its ``link_doctype``) whose row NAMES are
	not this Contact's own. Frappe's ``update_child_table`` deletes the parent's rows whose name is absent
	from the save, then ``UPDATE``s each submitted row by ``name`` alone (no parent filter; an insert only
	for ``__islocal``), so a duplicate name, a name of another Contact's row (re-parented / overwritten), a
	fabricated name (rows silently erased) or a "new" row reusing an existing name must never reach it.
	Names of new rows are assigned (``set_name_in_children``) before ``validate`` runs."""
	bad = set()
	for table, child in CHILD_DOCTYPES.items():
		known = {row.get("name") for row in (before.get(table) or [])} if before is not None else set()
		seen = set()
		for row in doc.get(table) or []:
			name = row.get("name")
			is_new = bool(row.get("__islocal"))
			if name in seen or (is_new and name in known) or (not is_new and name not in known):
				bad.add(table)
			seen.add(name)
		# A new row's name must not exist in the child table under ANY parent: a duplicate-key error is
		# swallowed per item by ``frappe.client.bulk_update`` without a rollback, after the row deletes.
		# Every ``__islocal`` row is checked: ``__temporary_name`` (which marks rows Frappe named) is
		# client-controllable, so it cannot exempt anything; names Frappe assigns are fresh hashes that are
		# not in the table yet at ``validate`` time, and a desk form's ``new-<doctype>-<hash>`` names never
		# exist either.
		named = [row.get("name") for row in doc.get(table) or [] if row.get("__islocal") and row.get("name")]
		if named and frappe.db.sql_list(f"SELECT name FROM `tab{child}` WHERE name IN %s", (tuple(named),)):
			bad.add(table)
	return bad


def sensitive_changes(doc: Any, before: Any) -> set[str]:
	"""Names of the sensitive fields (scalars and the three tables) that differ from ``before``
	(``None`` = an insert, compared with an empty Contact)."""
	changed = {f for f in SENSITIVE_SCALARS if _scalar(doc.get(f)) != _scalar(_get(before, f))}
	changed |= {t for t in SENSITIVE_ROWS if _sensitive_rows(doc, t) != _sensitive_rows(before, t)}
	return changed


def _all_rows(doc: Any, fieldname: str, child_meta: Any) -> list[tuple[str, ...]]:
	if doc is None:
		return []
	names = [df.fieldname for df in child_meta.fields if df.fieldtype not in no_value_fields]
	return sorted(tuple(_scalar(row.get(n)) for n in names) for row in doc.get(fieldname) or [])


def all_changes(doc: Any, before: Any) -> set[str]:
	"""Names of every value field / child table of the Contact that differs from ``before``."""
	changed = set()
	for df in doc.meta.fields:
		if df.fieldtype in table_fields:
			child_meta = frappe.get_meta(df.options)
			if _all_rows(doc, df.fieldname, child_meta) != _all_rows(before, df.fieldname, child_meta):
				changed.add(df.fieldname)
		elif df.fieldtype not in no_value_fields:
			if _scalar(doc.get(df.fieldname)) != _scalar(_get(before, df.fieldname)):
				changed.add(df.fieldname)
	return changed


# --- authorization (adds no permission) --------------------------------------------------------


def is_system_automation(doc: Any) -> bool:
	return bool(doc.flags.ignore_permissions) or any(frappe.flags.get(f) for f in AUTOMATION_FLAGS)


def _staff_role_grants(roles: set[str], ptype: str) -> bool:
	"""Some permlevel-0 Contact role permission of ``roles`` grants ``ptype`` without ``if_owner``
	(DocPerm, or Custom DocPerm where the site customised Contact: ``Meta.permissions``)."""
	return any(
		perm.role in roles
		and not cint(perm.permlevel)
		and cint(perm.get(ptype))
		and not cint(perm.get("if_owner"))
		for perm in frappe.get_meta(CONTACT).permissions
	)


def is_authorized_staff(doc: Any, ptype: str, user: str | None = None) -> bool:
	"""Rule 1: Administrator, or a non-AI user whose native permissions allow ``ptype`` on ``doc``
	through a staff (non-owner-only) role permission - or, for ``create`` only, a desk user holding a
	:data:`NATIVE_CREATE_ROLES` role whose native create check passes."""
	user = user or frappe.session.user or "Guest"
	if user == "Administrator":
		return True  # Frappe grants Administrator every Contact permission (docs/12 §1.6)
	if user == "Guest":
		return False
	roles = set(frappe.get_roles(user))
	if roles & AI_ROLES:
		return False
	if not _staff_role_grants(roles, ptype) and not (
		ptype == "create"
		and roles & NATIVE_CREATE_ROLES
		and frappe.db.get_value("User", user, "user_type") == "System User"
	):
		return False
	return frappe.has_permission(CONTACT, ptype, doc=doc, user=user, ignore_share_permissions=True)


def _refuse(contact: str | None, fields: set[str], reason: str) -> None:
	names = sorted(fields)
	boundary.record_denial(CONTACT, contact, result_code=RESULT_CODE, reason=reason, fields=names)
	raise ContactFieldProtected(
		frappe._("Not permitted to change these Contact fields: {0}").format(", ".join(names))
	)


# --- doc_events ---------------------------------------------------------------------------------


def validate_contact(doc: Document, method: str | None = None) -> None:
	"""``Contact`` validate: refuse (and audit) unauthorized sensitive-field changes."""
	if doc.doctype != CONTACT:
		return
	is_new = doc.is_new()
	before = None if is_new else doc.get_doc_before_save()
	if before is None and not is_new:
		before = frappe.get_doc(CONTACT, doc.name)
	target = None if is_new else doc.name

	if not is_system_automation(doc):
		bad = foreign_row_tables(doc, before)
		if bad:
			_refuse(target, bad, "protected_row_identity")

	if doc.flags.get(PROFILE_UPDATE_FLAG):
		outside = (all_changes(doc, before) - PROFILE_FIELDS) if not is_new else {"name"}
		if outside:
			_refuse(target, outside, "protected_field_profile")
		return

	if _scalar(doc.get("ai_operation")) != _scalar(_get(before, "ai_operation")) and not is_system_automation(
		doc
	):
		# Reserved to the trusted profile path above (``read_only`` only hides it in the UI).
		_refuse(target, {"ai_operation"}, "protected_field_change")

	changed = sensitive_changes(doc, before)
	if not changed or is_system_automation(doc):
		return
	if is_authorized_staff(doc, "create" if is_new else "write"):
		return
	_refuse(target, changed, "protected_field_change")


def before_contact_rename(doc: Document, method: str | None = None, *args: Any, **kwargs: Any) -> None:
	"""``Contact`` before_rename (Frappe passes ``old, new, merge``): renaming or merging a Contact is
	a sensitive change (rename/merge bypass ``validate``). Must return None (a return value would
	replace the new name)."""
	if doc.doctype != CONTACT:
		return
	merge = bool(args[2] if len(args) > 2 else kwargs.get("merge"))
	if is_system_automation(doc) or is_authorized_staff(doc, "write"):
		return
	_refuse(doc.name, {"name"}, "protected_field_merge" if merge else "protected_field_rename")


CHILD_POSITION = ("parenttype", "parent", "parentfield", "idx")


def _child_change(doc: Document, on_trash: bool) -> bool:
	before = None if on_trash or doc.is_new() else doc.get_doc_before_save()
	if doc.doctype == "Dynamic Link" and CUSTOMER not in (
		doc.get("link_doctype"),
		_get(before, "link_doctype"),
	):
		return False
	if on_trash or doc.is_new():
		return True
	if before is None:
		return True
	# Moving a row (``parent``/``parenttype``/``parentfield``) or reordering it (``idx``) is as
	# identifying as editing its value.
	fields = SENSITIVE_ROWS[CHILD_TABLES[doc.doctype]] + CHILD_POSITION
	return any(_scalar(doc.get(f)) != _scalar(before.get(f)) for f in fields)


def _guard_child(doc: Document, on_trash: bool) -> None:
	if doc.doctype not in CHILD_TABLES:
		return
	before = None if on_trash or doc.is_new() else doc.get_doc_before_save()
	parents = []
	for source in (doc, before):  # the new parent first, then the one the row is leaving
		if source is not None and source.get("parenttype") == CONTACT and source.get("parent"):
			if source.get("parent") not in parents:
				parents.append(source.get("parent"))
	if not parents or not _child_change(doc, on_trash) or is_system_automation(doc):
		return
	for parent in parents:
		if not frappe.db.exists(CONTACT, parent):
			continue  # Frappe's own parent validation refuses an orphan row
		if not is_authorized_staff(frappe.get_doc(CONTACT, parent), "write"):
			_refuse(parent, {CHILD_TABLES[doc.doctype]}, "protected_field_change")


def validate_contact_child(doc: Document, method: str | None = None) -> None:
	"""``Contact Email`` / ``Contact Phone`` / ``Dynamic Link`` validate: a direct child-row insert or
	update (REST v1/v2 on the child DocType) never runs the parent's validate."""
	_guard_child(doc, on_trash=False)


def on_contact_child_trash(doc: Document, method: str | None = None) -> None:
	"""Same rows, on_trash: a direct child-row delete (REST v1 ``DELETE /api/resource/<child>``)."""
	_guard_child(doc, on_trash=True)
