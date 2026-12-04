"""Current-approved-revision knowledge base (KB-TKT chunk KB-1, OC-14, owner decision K1).

Helpdesk 16.1.0 publishes ``HD Article`` edits immediately (no revision workflow), so AI approval is
kept beside the article: custom fields created by :mod:`ai_call_center.kb_tkt_setup` record the
SHA-256 of the approved content (:func:`content_hash` over ``title`` + ``content``, the only article
text ``kb.search_kb`` returns), who approved it and when. ``kb.search_kb`` returns an article only
while it is ``Published`` AND that stored hash equals the hash of its CURRENT title/content,
recomputed in SQL on every call (:data:`SQL_CONTENT_HASH`), so edited text is never returned before
it is re-approved - even when the edit bypassed every controller (raw ``frappe.db`` writes).

The Desk approve action is native: an authorized approver ticks **Approve current version for AI**
(``ai_kb_approve``) or **Revoke AI approval** (``ai_kb_revoke``) on the HD Article form and saves
(any native save path works: Desk ``savedocs``, ``frappe.client.set_value``/``save``, REST, MCP). The
controller override :class:`AIApprovedHDArticle` (``override_doctype_class``) enforces, for every
save and insert by every user (Administrator included):

* the check boxes are actions, never stored (reset to 0 before the row is written);
* approve/revoke only by :data:`APPROVER_ROLES` holders that are neither ``Administrator`` nor an AI
  principal; approve only while the article is ``Published``;
* the approval fields themselves can never be written through a native path (forging): any change
  outside :func:`ai_call_center.boundary.trusted_write` is refused (HTTP 403) - not silently reset
  (docs/12 §6 E-10) - and recorded for the durable ``AI Action Log`` denial row written by
  ``boundary.after_request``;
* any change of title/content, and any move away from ``Published`` (unpublish/archive), clears an
  existing approval in the same transaction (one ``AI Action Log`` row records why);
* a refused write-type document permission check on ``HD Article`` (e.g. by the AI principal, which
  holds no Helpdesk role) is recorded for the same durable denial audit, also where the caller
  swallows the error (``frappe.client.bulk_update``), like FND-02's ``ProtectedDocument``.

Ordering (Frappe v16.56.0 ``Document.insert``/``_save``): refusals happen in ``before_validate``
(which runs even when ``flags.ignore_validate`` skips ``validate``); the approved hash is computed
after ``Document._validate``, because that step still rewrites Text Editor HTML (image extraction,
XSS sanitization) and the hash must cover the content actually stored.
"""

from __future__ import annotations

import hashlib
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, get_datetime, now_datetime
from helpdesk.helpdesk.doctype.hd_article.hd_article import HDArticle

from ai_call_center.boundary import _correlation_id, is_ai_role_holder, log_action, record_denial

DOCTYPE = "HD Article"
PUBLISHED = "Published"

# Custom fields (created by kb_tkt_setup.ensure_custom_fields).
APPROVE = "ai_kb_approve"  # action check box, never stored as 1
REVOKE = "ai_kb_revoke"  # action check box, never stored as 1
APPROVED_HASH = "ai_kb_approved_hash"
APPROVED_BY = "ai_kb_approved_by"
APPROVED_ON = "ai_kb_approved_on"
APPROVAL_FIELDS = (APPROVED_HASH, APPROVED_BY, APPROVED_ON)
# The approved knowledge-base content: every article text field kb.search_kb returns.
CONTENT_FIELDS = ("title", "content")

# Default pending owner confirmation (docs/12 "KB article approval"): Frappe's System Manager and
# Helpdesk's own manager role. Administrator and AI principals are always refused.
APPROVER_ROLES = frozenset({"System Manager", "Agent Manager"})
WRITE_PERMTYPES = frozenset({"write", "create", "delete", "submit", "cancel", "amend"})

# AI Action Log actions written by this module.
ACTION_APPROVED = "kb.article_approved"
ACTION_REVOKED = "kb.article_approval_revoked"
ACTION_INVALIDATED = "kb.article_approval_invalidated"
ACTIONS = (ACTION_APPROVED, ACTION_REVOKED, ACTION_INVALIDATED)
SEED_APPROVER = "Administrator"  # approved_by of the synthetic seed approvals (kb_tkt_setup)
DENIAL_CODE = "kb_approval_refused"

# MariaDB twin of content_hash(): CHAR_LENGTH counts code points like Python's len(), and SHA2 hashes
# the utf8mb4 bytes of the concatenation like .encode("utf-8"). Bound by a test on the pinned site.
SQL_CONTENT_HASH = (
	"SHA2(CONCAT(CHAR_LENGTH(IFNULL(`title`, '')), ':', IFNULL(`title`, ''), IFNULL(`content`, '')), 256)"
)


class KBApprovalDenied(frappe.PermissionError):
	"""An approval action or approval-field write that the KB approval policy refuses (HTTP 403)."""


def content_hash(title: str | None, content: str | None) -> str:
	"""SHA-256 of the article text, unambiguous between title and content (length-prefixed title)."""
	title, content = title or "", content or ""
	return hashlib.sha256(f"{len(title)}:{title}{content}".encode()).hexdigest()


def is_approver(user: str) -> bool:
	if not user or user in ("Guest", "Administrator") or is_ai_role_holder(user):
		return False
	return bool(APPROVER_ROLES & set(frappe.get_roles(user)))


def _normalized(fieldname: str, value: Any) -> Any:
	if value in (None, ""):
		return None
	if fieldname == APPROVED_ON:
		return get_datetime(value)
	return str(value)


def _deny(doc: Any, reason: str, message: str) -> None:
	record_denial(DOCTYPE, doc.get("name"), result_code=DENIAL_CODE, reason=reason)
	raise KBApprovalDenied(message)


def _audit(doc: Any, action: str, reason: str, before_hash: str | None, after_hash: str | None) -> None:
	"""One AI Action Log row in the save's own transaction (rolled back with it on failure)."""
	log_action(
		action=action,
		result_code="ok",
		outcome="success",
		reason=reason,
		target_doctype=DOCTYPE,
		target_name=doc.name,
		allowed_diff={APPROVED_HASH: [before_hash, after_hash]},
		correlation_id=_correlation_id(),
		details={"status": doc.get("status")},
	)


def check(doc: Any) -> None:
	"""Phase 1 (``before_validate``): take the action check boxes and refuse what is not allowed."""
	approve, revoke = cint(doc.get(APPROVE)), cint(doc.get(REVOKE))
	doc.set(APPROVE, 0)
	doc.set(REVOKE, 0)
	doc.flags.ai_kb_action = None
	if cint(frappe.flags.get("ai_trusted_write")) > 0:
		return  # the app's own server-side path

	before = None if doc.is_new() else doc.get_doc_before_save()
	for fieldname in APPROVAL_FIELDS:
		old = _normalized(fieldname, before.get(fieldname) if before else None)
		if _normalized(fieldname, doc.get(fieldname)) != old:
			_deny(
				doc,
				"approval_fields_write",
				_("The AI approval fields are set only by the approve action of an authorized approver."),
			)
	if (approve or revoke) and not is_approver(frappe.session.user):
		_deny(
			doc,
			"approval_action_not_authorized",
			_("Only an authorized approver can approve or revoke an article for AI use."),
		)
	if approve and revoke:
		frappe.throw(_("Choose either approve or revoke, not both."))
	doc.flags.ai_kb_action = "approve" if approve else "revoke" if revoke else None


def apply(doc: Any) -> None:
	"""Phase 2 (after ``Document._validate``): set, clear or invalidate the approval on the final
	(sanitized) title/content that is about to be stored."""
	if cint(frappe.flags.get("ai_trusted_write")) > 0:
		return
	action = doc.flags.get("ai_kb_action")
	before = None if doc.is_new() else doc.get_doc_before_save()
	previous_hash = (before.get(APPROVED_HASH) if before else None) or None
	if action == "approve":
		if doc.get("status") != PUBLISHED:
			frappe.throw(_("Only a published article can be approved for AI use."))
		new_hash = content_hash(doc.get("title"), doc.get("content"))
		doc.set(APPROVED_HASH, new_hash)
		doc.set(APPROVED_BY, frappe.session.user)
		doc.set(APPROVED_ON, now_datetime())
		_audit(doc, ACTION_APPROVED, "approved_by_authorized_staff", previous_hash, new_hash)
		return
	if not previous_hash:
		return
	if action == "revoke":
		reason, action_name = "revoked_by_authorized_staff", ACTION_REVOKED
	elif any((before.get(f) or "") != (doc.get(f) or "") for f in CONTENT_FIELDS):
		reason, action_name = "content_changed", ACTION_INVALIDATED
	elif doc.get("status") != PUBLISHED:
		reason, action_name = "status_not_published", ACTION_INVALIDATED
	else:
		return
	for fieldname in APPROVAL_FIELDS:
		doc.set(fieldname, None)
	_audit(doc, action_name, reason, previous_hash, None)


class AIApprovedHDArticle(HDArticle):
	"""Helpdesk's HD Article controller plus the KB approval policy (``override_doctype_class``)."""

	def before_validate(self) -> None:
		parent = getattr(super(), "before_validate", None)
		if parent:
			parent()
		check(self)

	def _validate(self) -> None:
		super()._validate()
		apply(self)

	def check_permission(self, permtype: str = "read", permlevel: Any = None) -> None:
		try:
			super().check_permission(permtype, permlevel)
		except frappe.PermissionError:
			if permtype in WRITE_PERMTYPES:
				record_denial(
					DOCTYPE, self.get("name"), result_code="permission_denied", reason="native_permission_layer"
				)
			raise


def seed_approvals(names: list[str]) -> list[str]:
	"""Approve the seeded synthetic articles once (insert-if-missing semantics for approval state):
	only a ``Published`` article whose approval was never touched - no approval value and no staff
	approve/revoke/invalidation row in ``AI Action Log`` - is approved, with ``approved_by`` =
	:data:`SEED_APPROVER`, on the app's server-side path. No audit row: install/migrate leave the
	``AI Action Log`` empty (WF-02 residue check); the approval fields themselves record the origin."""
	approved: list[str] = []
	for name in names:
		row = frappe.db.get_value(DOCTYPE, name, ["status", "title", "content", APPROVED_HASH], as_dict=True)
		if not row or row.status != PUBLISHED or row.get(APPROVED_HASH):
			continue
		if frappe.db.exists(
			"AI Action Log", {"target_doctype": DOCTYPE, "target_name": name, "action": ["in", ACTIONS]}
		):
			continue  # staff decided about this article before: never re-approve it on migrate
		frappe.db.set_value(
			DOCTYPE,
			name,
			{
				APPROVED_HASH: content_hash(row.title, row.content),
				APPROVED_BY: SEED_APPROVER,
				APPROVED_ON: now_datetime(),
			},
			update_modified=False,
		)
		approved.append(name)
	return approved
