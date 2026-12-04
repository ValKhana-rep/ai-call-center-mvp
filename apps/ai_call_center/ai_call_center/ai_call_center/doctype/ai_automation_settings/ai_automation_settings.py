from urllib.parse import urlsplit

import frappe
from frappe import _
from frappe.utils import cint

from ai_call_center.boundary import ProtectedDocument, guard_protected_write


class AIAutomationSettings(ProtectedDocument):
	"""Outbound automation endpoint (n8n) and its signing secret (AUTO-02, docs/12 §4.1).

	Seed-only configuration: written only by ``ai_call_center.delivery.configure`` inside
	``boundary.trusted_write()``; Desk/REST writes are refused for every user, Administrator included.
	To be consolidated into ``AI Settings`` when that DocType lands (SEC-02a).
	"""

	def before_validate(self) -> None:
		if self._is_framework_install_of_empty_single():
			return
		guard_protected_write(self, "update")

	def _is_framework_install_of_empty_single(self) -> bool:
		"""The one write allowed outside ``trusted_write()`` (docs/12 §4.1): Frappe's installer
		(``installer.init_singles``, run by ``install_app`` while ``frappe.flags.in_install`` is set)
		creating this Single's empty default row on a site where it has no stored values yet.

		Same exemption as ``AI Settings`` (SEC-02a), additionally bound to a still-empty Single and to
		safe defaults only (disabled, no endpoint, no secret). ``frappe.flags`` is reset per request
		and job and is never request input; ``bench migrate`` does not set ``in_install``.
		"""
		return bool(
			self.is_new()
			and frappe.flags.in_install
			and self.flags.ignore_validate
			and self.flags.ignore_mandatory
			and not cint(self.enabled)
			and not self.endpoint_url
			and not self.signing_secret
			and not frappe.db.get_singles_dict(self.doctype)
		)

	def on_trash(self) -> None:
		guard_protected_write(self, "delete")

	def validate(self) -> None:
		if not 1 <= cint(self.timeout_seconds) <= 30:
			self.timeout_seconds = 5
		if not self.enabled:
			return
		parts = urlsplit(self.endpoint_url or "")
		if parts.scheme not in ("http", "https") or not parts.hostname:
			frappe.throw(_("AI Automation Settings: the endpoint URL must be an http(s) URL."))
		if parts.username or parts.password:
			frappe.throw(_("AI Automation Settings: the endpoint URL must not carry credentials."))
