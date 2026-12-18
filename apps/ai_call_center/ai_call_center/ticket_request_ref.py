"""Atomic idempotency key for the website reserve form (S3-9b, ``HD Ticket.acc_request_ref``).

The connected reserve form looked a ticket up by its booking reference and created one only when the
lookup found nothing, so a retry during a slow first create could create a second ticket. The unique
index on ``acc_request_ref`` makes the create itself the check: the second insert fails in the
database, not in the browser.

Scope is per signed-in guest. The website sends the plain reference; :func:`scope_request_ref`
(``before_insert``) replaces it with ``sha256(session user, reference)``, so the same reference from
two guests never collides, and the stored value is not the booking reference. The session user is
used, never a client value: Helpdesk's ``new`` sets ``raised_by`` from the session as well. A Guest
session is refused, because every anonymous visitor is the same user and there is no guest to scope to.

A duplicate insert raises ``frappe.UniqueValidationError`` (Frappe's "<label> must be unique"; the
JSON reply carries ``exc_type`` = ``UniqueValidationError``). Empty values are stored as NULL
(Frappe's ``unique`` rule), so tickets without a reference never collide with each other.
"""

from __future__ import annotations

import hashlib
import re

import frappe
from frappe import _

REF_FIELD = "acc_request_ref"
GUEST = "Guest"
# The website's reference is AH-XXXXXX; the server accepts any short upper-case token of this shape.
REF_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{3,63}$")


def guest_scoped_value(user: str, ref: str) -> str:
	"""The stored value for ``ref`` created by ``user``: a 64-character hex digest, not the reference."""
	return hashlib.sha256(f"{user}\x1f{ref}".encode("utf-8")).hexdigest()


def normalise_ref(value: object) -> str | None:
	"""The stored form of a reference: stripped and upper-cased; blank or missing means no reference (None)."""
	text = str(value or "").strip().upper()
	return text or None


def scope_request_ref(doc, method: str | None = None) -> None:
	"""HD Ticket ``before_insert``: replace the reference with the per-guest key the unique index sees."""
	ref = normalise_ref(doc.get(REF_FIELD))
	if ref is None:
		doc.set(REF_FIELD, None)
		return
	user = frappe.session.user
	if not user or user == GUEST:
		frappe.throw(_("A request reference needs a signed-in user."), frappe.ValidationError)
	if not REF_RE.match(ref):
		frappe.throw(_("The request reference is not in the expected form."), frappe.ValidationError)
	doc.set(REF_FIELD, guest_scoped_value(user, ref))


def keep_request_ref(doc, method: str | None = None) -> None:
	"""HD Ticket ``before_save``: the key is fixed at insert; only updates are checked here."""
	if doc.is_new():
		return
	if doc.has_value_changed(REF_FIELD):
		frappe.throw(_("The request reference cannot be changed."), frappe.ValidationError)
