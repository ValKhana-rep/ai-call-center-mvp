"""Upstream method guards (X-11; ACC guard, docs/12 §1.11): CRM, ERPNext, Helpdesk and Telephony methods that Frappe
apps whitelist without the role check their data or effect needs. Each guard refuses the session user before the
native method runs, and otherwise runs the native method unchanged.

PR #26 (X-11 part 1), kept as it was:

* ``telephony.twilio.api.fetch_applications`` (Telephony's Twilio application list, which writes ``TP Twilio Settings``)
  is replaced through ``override_whitelisted_methods`` (hooks.py) by :func:`fetch_applications`, which calls
  :func:`refuse_unless_system_manager` first and otherwise delegates unchanged (same verbs, no arguments).
* ``FCRM Settings.restore_defaults`` and ``restore_demo_data`` are controller methods: Frappe dispatches them through
  ``run_doc_method`` on the document, so ``override_doctype_class`` (hooks.py) loads :class:`GuardedFCRMSettings`, whose
  methods refuse non-System-Manager callers before calling the CRM method.

X-11b (this module, docs/12 §1.11, assessment ``X11-ASSESSMENT-2026-12-08``):

* ERPNext CRM Settings (a CRM DocType; ``override_doctype_class`` -> :class:`GuardedERPNextCRMSettings`):
  ``reset_erpnext_form_script``, ``run_product_sync`` and ``get_external_companies`` refuse every caller except System
  Manager, Sales Manager and Administrator (G-3). Sales User can read these settings, so the read gate alone is not enough.
* ``prefill_quotation_items(crm_deal)`` (CRM, no permission check): needs read on that CRM Deal (G-4).
* ``create_email_account`` in CRM (``crm.api.settings``) and in Helpdesk (``helpdesk.api.settings.email``) creates an
  inbound and outbound mailbox with caller-supplied credentials. Only System Manager (and Administrator) may call it
  (G-5). Helpdesk's own check allowed Agent Manager, which holds create on Email Account.
* Telephony ``get_call_log`` (read of a TP Call Log by name), ``get_contact_by_phone_number`` (a partial-number
  Contact lookup; refused unless the caller holds Sales User, Sales Manager or System Manager, then filtered per
  record with unreadable Contacts returning the native ``{"mobile_no": ...}`` not-found shape) and
  ``create_call_log`` (inserts a TP Call Log with ``ignore_permissions``): ``get_call_log`` and ``create_call_log``
  require read or create on TP Call Log, the permission the record already has (F-1, F-2, F-3). ACC's own TP Call Log
  write path does not use ``create_call_log``: ``ai_call_center.api.calls.log_call`` writes inside
  ``boundary.trusted_write`` and is refused for the AI principals by ``call_guard``, so it is unaffected.
* User Invitation (Frappe core ``invite_by_email`` with Helpdesk's ``allowed_roles``, which lets Agent Manager invite
  Agent Manager): ``before_insert`` and ``validate`` hooks (:func:`guard_user_invitation`, hooks.py ``doc_events``)
  refuse an invitation that grants Agent Manager or System Manager on insert unless the session is System Manager (F-5).
  On an existing invitation that carries either privileged role before or after, non-System-Manager sessions are
  restricted, with no other field changes, to ``Pending -> Cancelled`` (``cancel_invite``), ``Pending -> Expired``
  (``expire``; it grants nothing) or ``Pending -> Accepted`` from Frappe's native accept path only (``accept`` saves
  with ``flags.ignore_permissions``, which a client or REST save cannot set).

X-11b addendum (assessment items A22, A12, A14):

* CRM ``integrations.get_contact_by_phone_number`` and ``get_contact_lead_or_deal_from_number`` (a partial-number lookup
  over Contact Phone and Lead, with no permission check in CRM): refused unless the caller holds Sales User, Sales Manager
  or System Manager (A22). ``crm_get_contact_by_phone_number`` runs the native and filters the returned dict per record;
  ``crm_get_contact_lead_or_deal_from_number`` calls the dict-returning ``get_contact_by_phone_number``, filters that one
  match via ``filter_crm_contact``, and derives ``(docname, doctype)`` from the filtered dict (so an unreadable Contact
  never reveals its Deal, and a readable Contact with an unreadable Deal returns ``(contact, "Contact")``). Otherwise the
  native's own not-found shape is returned, so a refused record is indistinguishable from one that does not exist.
* CRM's call-log formatter (the list ``crm.api.doc.get_data``, the ``crm.api.activities`` feeds and
  ``crm_call_log.get_call_log``): for a call with no CRM Lead or CRM Deal reference CRM names the other party from the
  same phone lookup, called directly, and for a Deal call it names the Deal's primary Contact with no Contact check.
  :func:`install_identity_filters` wraps ``get_call_contact`` and ``get_reference_contact``, which the formatter
  resolves as module globals, so every caller of it is covered (A22). ``crm_get_call_log`` runs the native unchanged.
* Telephony ``create_call_log`` links the phone-matched Contact only for Sales User, Sales Manager or System Manager with
  read on that Contact (F-1, F-3). ``get_call_log`` names the Contact only with read on it (Helpdesk's rule, no role
  gate) and returns the stored ``links`` rows unchanged, because Helpdesk's call-log editor saves them back. The link step is
  wrapped in ``telephony.api`` only, so the Twilio and Exotel webhook handlers keep their own native import.
* Helpdesk's call-log formatter (``helpdesk.utils.parse_call_log``: its call-log list and a ticket's calls) names the
  phone-matched Contact and a ticket's calls carry their link rows: both now need read on that Contact. No role gate,
  because Helpdesk grants Agent read on Contact.
* Frappe ``sidebar.reset_app_sidebar``, ``sidebar.unmark_as_standard`` and ``dock.unmark_as_standard`` (developer mode
  is their only gate): refused unless the caller holds Workspace Manager or System Manager (A12, A14). The native's own
  developer-mode check still runs after the role check.

Insights row reads (owner ruling 2026-12-10 ~15:20 EST, Option C-M; ``INSIGHTS-OPTION-C-EVALUATION.md`` §3-§4):

* A chart's rows beyond the chart as saved (a page past the first, the reader's own sort or card filter, the count, a
  drill, filter and card value lists, and the Builder's authoring reads) need Insights' own ``can_download`` (administrators)
  or a role in :data:`INSIGHTS_ROW_READ_ROLES` (``AI Operations Manager``). Everyone else sees the chart as saved
  (``get_chart_data`` page 1, no sort, no card filter); the Builder's authoring reads are administrators only.
* Every row reader is capped at :data:`INSIGHTS_MAX_PAGE` pages (administrators too). A row reader who is not an
  administrator is also counted per user: :data:`INSIGHTS_ROW_CALLS_PER_MINUTE` and :data:`INSIGHTS_ROW_CALLS_PER_DAY`
  (one shared Frappe counter across every wrapped endpoint). Downloads and images keep ``can_download`` only.
* The same rows are also reachable as document methods, which ``override_whitelisted_methods`` does not cover:
  ``Insights Query v3`` ``execute`` / ``get_count`` / ``get_distinct_column_values`` / ``get_column_range`` /
  ``profile_column`` (administrators only) and ``Insights Dashboard v3`` ``get_distinct_column_values`` /
  ``get_filter_column_range`` (row readers within the same windows). :func:`check_insights_doc_methods` closes them in
  ``boundary.refuse_query_doc_methods`` on every document-method route.

Insights table listing (final OMEN rehearsal F-1, PR #71): ``insights.api.data_sources.update_data_source_tables`` (POST;
the "Update Tables" button) lists every site table with ``frappe.db.bulk_insert``, which fires no document event, so
``tabAI Action Log`` would come back as an ``Insights Table v3`` row that the next Desk-side read could queue a Data
Store import of. :data:`insights_update_data_source_tables` runs the native unchanged (its own permission check
included) and then ``insights_security.purge_action_log_tables``; a native that raises is not followed by the purge
and Frappe rolls the request back.

Insights controls (owner decisions 3 and 4, 2026-12-10; ``deploy/README.md`` §5.1; Insights 3.51.2 ``5e46a016``):

* ``insights.api.view.get_dashboard_image`` and ``get_dashboard_preview`` draw or serve a dashboard as a JPEG and never
  call Insights' ``can_export``, so ``Insights Settings.allow_download = 0`` (setting 6) does not cover them. Both are
  refused unless the caller passes Insights' own ``insights.permissions.can_download`` (Administrator, an Insights admin-team
  member and every System Manager keep access, per Insights 3.51.2 ``is_admin``; nobody else does while ``allow_download`` is 0), then run the native unchanged. Same HTTP
  verbs as the natives (POST for the image, GET for the preview).
* ``insights.api.ai.*`` (``search_content``, ``search_columns``, ``describe_query``, ``verify_workbook``) are whitelisted
  to ``Insights User`` and no Insights screen calls them. They are refused for every caller, System Manager and
  Administrator included: AI access comes only from the separately authorized Flow role (setting 7).
* Insights is not imported here. The natives are named by dotted path and resolved by ``frappe.call`` when a caller
  passes the check, so a site without a working Insights import still loads this module and the other guards.
* The re-exports of these natives in Insights' own test modules are in ``reexports.py``.

Each guard is a whitelisted wrapper (:func:`guard_native`) or a whitelisted controller subclass method. The wrapper
holds the native function in a closure and calls it directly, so no module attribute of this module is a native
function (the upload handler resolves names with ``frappe.get_attr``; see upload_guard).

Upload route (upload_guard): ``frappe.handler.upload_file`` calls a zero-argument method. Every target in
:data:`GUARDED_UPSTREAM_CALLS` requires at least one argument, so the native method cannot run through that route with
no arguments (the test suite asserts this for each target). Only zero-argument targets belong in
``upload_guard.UPLOAD_FILE_GUARDS`` (``fetch_applications``).

Residuals not guarded here (docs/12 §1.11): ``telephony.twilio.api.generate_access_token`` (Twilio unused; latent),
``crm.api.accept_invitation`` (a guest route; latent, no ACC principal can create an invitation), and
``helpdesk...hd_agent.update_agent_role`` (refused today by Frappe's User write check; latent).

The setup wizard guards (:mod:`ai_call_center.setup_guard`) do not import this module. This module imports only the
guard factory from there, so the wizard guards never depend on the CRM, ERPNext, Helpdesk or Telephony packages.

Verified upstream paths (pinned, deploy/pins.json): CRM ``e113ab98`` (``crm/api/settings.py``,
``crm/fcrm/doctype/fcrm_settings``, ``crm/fcrm/doctype/erpnext_crm_settings``); Helpdesk ``e3269863``
(``helpdesk/api/settings/email.py``, ``helpdesk/overrides``); Telephony ``9447577`` (``telephony/api.py``,
``telephony/twilio/api.py``). Read from the pinned commits; the Frappe suite imports them in CI.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from functools import wraps
from typing import Any, NoReturn

import frappe
from crm.api import settings as crm_api_settings
from crm.fcrm.doctype.crm_call_log import crm_call_log as crm_call_log_doctype
from crm.fcrm.doctype.erpnext_crm_settings import erpnext_crm_settings as crm_erpnext_crm_settings
from crm.fcrm.doctype.fcrm_settings import fcrm_settings as crm_fcrm_settings
from crm.integrations import api as crm_integrations_api
from crm.utils import parse_phone_number as crm_parse_phone_number
from frappe.desk.doctype.dock import dock as frappe_dock
from frappe.desk.doctype.sidebar import sidebar as frappe_sidebar
from frappe.rate_limiter import rate_limit
from frappe.utils import cint
from helpdesk import utils as helpdesk_utils
from telephony import api as telephony_api
from telephony.twilio import api as telephony_twilio_api
from telephony.utils import parse_phone_number as telephony_parse_phone_number

from ai_call_center import insights_security
from ai_call_center.setup_guard import ADMINISTRATOR, guard_method
from ai_call_center.upstream_compat import optional_module

SYSTEM_MANAGER = "System Manager"
SALES_MANAGER = "Sales Manager"
SALES_USER = "Sales User"
WORKSPACE_MANAGER = "Workspace Manager"
AGENT_MANAGER = "Agent Manager"
OWNER = __name__
TELEPHONY_TWILIO_API = "telephony.twilio.api"
TELEPHONY_API = "telephony.api"
CRM_SETTINGS_API = "crm.api.settings"
HELPDESK_EMAIL_MODULE = "helpdesk.api.settings.email"
HELPDESK_EMAIL_API = HELPDESK_EMAIL_MODULE
ERPNEXT_CRM_SETTINGS_MODULE = "crm.fcrm.doctype.erpnext_crm_settings.erpnext_crm_settings"
CRM_INTEGRATIONS_API = "crm.integrations.api"
FRAPPE_SIDEBAR = "frappe.desk.doctype.sidebar.sidebar"
FRAPPE_DOCK = "frappe.desk.doctype.dock.dock"
INSIGHTS_VIEW = "insights.api.view"
INSIGHTS_AI_SEARCH = "insights.api.ai.search"
INSIGHTS_AI_LINEAGE = "insights.api.ai.lineage"
INSIGHTS_AI_VERIFY = "insights.api.ai.verify"
INSIGHTS_AUTHORING = "insights.api.authoring"
INSIGHTS_DATA_SOURCES = "insights.api.data_sources"
# Option C-M (owner ruling 2026-12-10): the row-reader role, the page cap for every reader, and the per-user budget of
# a row reader who is not an administrator. Tests patch these module constants; the counters read them at each call.
INSIGHTS_ROW_READ_ROLES = ("AI Operations Manager",)
INSIGHTS_MAX_PAGE = 10
INSIGHTS_ROW_CALLS_PER_MINUTE = 20
INSIGHTS_ROW_CALLS_PER_DAY = 300
INSIGHTS_ROW_ENDPOINT = "ai_call_center.upstream_guard.insights_rows"
INSIGHTS_ROW_REFUSED = (
	"Reading more rows of this chart than the saved chart shows is not available to your account."
)


def _holds(*roles: str) -> bool:
	# Administrator holds every role; the explicit check keeps that true whatever Frappe returns for it.
	return frappe.session.user == ADMINISTRATOR or any(role in frappe.get_roles() for role in roles)


def refuse_unless_system_manager() -> None:
	if not _holds(SYSTEM_MANAGER):
		raise frappe.PermissionError("This method is available only to System Manager.")


def refuse_unless_settings_manager() -> None:
	if not _holds(SYSTEM_MANAGER, SALES_MANAGER):
		raise frappe.PermissionError("This method is available only to System Manager and Sales Manager.")


def guarded_call(
	native: Callable[..., Any] | str,
	check: Callable[..., None],
	after: Callable[..., Any] | None = None,
) -> Callable[..., Any]:
	"""The plain (not whitelisted) guard: ``check(**kwargs)`` first, then ``native`` with the same keyword arguments.
	``native`` is held by the closure only. Tests build stand-in guards with it, so no probe is ever whitelisted.
	``native`` may be a dotted path: ``frappe.call`` resolves it only after ``check`` passes (the Insights guards).
	``after(result, **kwargs)``, when given, filters what the native returned (X-11b A22); it runs only after a native call."""

	def wrapper(**kwargs: Any) -> Any:
		check(**kwargs)
		result = frappe.call(native, **kwargs)
		return after(result, **kwargs) if after is not None else result

	return wrapper


def guard_native(
	name: str,
	native: Callable[..., Any] | str,
	check: Callable[..., None],
	owner_module: str = OWNER,
	after: Callable[..., Any] | None = None,
	methods: list[str] | None = None,
) -> Callable[..., Any]:
	"""Whitelist :func:`guarded_call` as ``owner_module.name``. The wrapper keeps the native function's HTTP verbs; it
	takes keyword arguments only, as Frappe passes them. A native named by dotted path is not imported here, so its
	verbs cannot be read: pass ``methods`` (the native's own verbs, or ``None`` for Frappe's default)."""
	wrapper = guarded_call(native, check, after)
	wrapper.__name__ = wrapper.__qualname__ = name
	wrapper.__module__ = owner_module
	if not isinstance(native, str):
		wrapper.__doc__ = native.__doc__
		native_methods = frappe.allowed_http_methods_for_whitelisted_func.get(native)
		methods = list(native_methods) if native_methods else None
	return frappe.whitelist(methods=methods)(wrapper)


# PR #26: Telephony's Twilio application list (zero-argument; also in upload_guard.UPLOAD_FILE_GUARDS).
fetch_applications = guard_method(
	"fetch_applications", telephony_twilio_api, refuse_unless_system_manager, owner_module=OWNER
)


class GuardedFCRMSettings(crm_fcrm_settings.FCRMSettings):
	"""CRM's ``FCRM Settings`` controller (``override_doctype_class``): the two destructive methods are refused for
	every session user except System Manager and Administrator, and otherwise run the CRM method unchanged.

	``run_doc_method`` resolves these through ``getattr(doc, method)``, so the subclass methods are what Frappe calls.
	Both keep ``@frappe.whitelist()`` (Frappe refuses a method that is not whitelisted) and are therefore listed in
	:data:`DOCTYPE_METHOD_GUARDS`, which the boundary test accepts as guards.
	"""

	@frappe.whitelist()
	def restore_defaults(self, force: bool = False) -> None:
		refuse_unless_system_manager()
		super().restore_defaults(force=force)

	@frappe.whitelist()
	def restore_demo_data(self) -> None:
		refuse_unless_system_manager()
		super().restore_demo_data()


class GuardedERPNextCRMSettings(crm_erpnext_crm_settings.ERPNextCRMSettings):
	"""CRM's ``ERPNext CRM Settings`` controller (``override_doctype_class``). Sales User may read these settings, so the
	read gate that ``run_doc_method`` applies is not enough: these three methods also need System Manager or Sales
	Manager. Each keeps ``@frappe.whitelist()`` and is listed in :data:`DOCTYPE_METHOD_GUARDS`."""

	@frappe.whitelist()
	def reset_erpnext_form_script(self) -> Any:
		refuse_unless_settings_manager()
		return super().reset_erpnext_form_script()

	@frappe.whitelist()
	def get_external_companies(self) -> Any:
		refuse_unless_settings_manager()
		return super().get_external_companies()

	@frappe.whitelist()
	def run_product_sync(self) -> Any:
		refuse_unless_settings_manager()
		return super().run_product_sync()


def _require(doctype: str, ptype: str, doc: str | None = None) -> None:
	"""Refuse unless the session user holds ``ptype`` on ``doctype`` (and on ``doc``, when named). The doctype-level
	check runs first, so a caller without the role is refused before any document is loaded (no existence oracle).
	Existence is checked via ``frappe.db.exists`` before ``has_permission(..., doc=doc)`` so a missing record never
	queues Frappe's "not found" ``msgprint``; a missing ``doc`` raises the exact same ``PermissionError`` as an
	unreadable one, so existence cannot be probed."""
	frappe.has_permission(doctype, ptype=ptype, throw=True)
	if doc:
		permitted = False
		if frappe.db.exists(doctype, doc):
			msg_count = len(getattr(frappe.local, "message_log", ()) or ())
			try:
				permitted = bool(frappe.has_permission(doctype, ptype=ptype, doc=doc))
			except frappe.DoesNotExistError:
				message_log = getattr(frappe.local, "message_log", None)
				if isinstance(message_log, list) and len(message_log) > msg_count:
					del message_log[msg_count:]
				permitted = False
		if not permitted:
			frappe.throw(f"Not permitted to {ptype} {doctype}.", frappe.PermissionError)


def check_prefill_quotation_items(crm_deal: str | None = None, **_: Any) -> None:
	"""Refuse callers without ``CRM Deal`` read; for callers with read, a missing deal keeps the native's ``[]``
	return while an existing unreadable deal is refused."""
	frappe.has_permission("CRM Deal", ptype="read", throw=True)
	if crm_deal and frappe.db.exists("CRM Deal", crm_deal):
		_require("CRM Deal", "read", crm_deal)


def check_get_call_log(name: str | None = None, **_: Any) -> None:
	_require("TP Call Log", "read", name)


def check_create_call_log(**_: Any) -> None:
	_require("TP Call Log", "create")


def check_create_email_account(**_: Any) -> None:
	refuse_unless_system_manager()


def _refuse(message: str) -> None:
	frappe.throw(message, frappe.PermissionError)


def check_crm_contact_lookup(**_: Any) -> None:
	if not _holds(SALES_USER, SALES_MANAGER, SYSTEM_MANAGER):
		_refuse("This lookup is available only to Sales User, Sales Manager and System Manager.")


def check_workspace_manager(**_: Any) -> None:
	if not _holds(WORKSPACE_MANAGER, SYSTEM_MANAGER):
		_refuse("This method is available only to Workspace Manager and System Manager.")


def check_insights_download(**_: Any) -> None:
	"""Refuse unless Insights' own download rule lets the session user download. Insights is imported only here, when a
	caller reaches the check."""
	from insights.permissions import can_download

	if not can_download():
		_refuse("Downloading dashboard data as an image is not available to your account.")


def check_insights_ai_off(**_: Any) -> None:
	"""Refuse every caller: AI access comes only from the separately authorized Flow role (owner decision 4)."""
	_refuse("The Insights AI endpoints are not enabled on this site.")


@rate_limit(
	limit=lambda: INSIGHTS_ROW_CALLS_PER_MINUTE,
	seconds=60,
	user_based=True,
	ip_based=False,
	endpoint=INSIGHTS_ROW_ENDPOINT,
)
def _count_insights_row_minute() -> None:
	"""Native frappe.rate_limiter counter: a row reader's calls per minute, across every wrapped Insights row endpoint."""


@rate_limit(
	limit=lambda: INSIGHTS_ROW_CALLS_PER_DAY,
	seconds=24 * 60 * 60,
	user_based=True,
	ip_based=False,
	endpoint=INSIGHTS_ROW_ENDPOINT,
)
def _count_insights_row_day() -> None:
	"""Native frappe.rate_limiter counter: a row reader's calls per day (the same endpoint name, a separate window)."""


def _insights_page(page: Any) -> int:
	# Frappe passes form values, so a page arrives as text; anything that is not a whole number reads as 0 and is refused.
	return 1 if page is None else cint(page)


def _insights_row_access(page: int, row_readers: bool) -> None:
	"""Option C-M: refuse unless the session user may read rows beyond the chart as saved. Insights' ``can_download``
	passes with no rate limit; a row reader (``row_readers``, and a role in INSIGHTS_ROW_READ_ROLES) passes within the
	per-user budget. Every caller is held to INSIGHTS_MAX_PAGE pages."""
	from insights.permissions import can_download

	if not can_download():
		if not (row_readers and any(role in frappe.get_roles() for role in INSIGHTS_ROW_READ_ROLES)):
			_refuse(INSIGHTS_ROW_REFUSED)
		_count_insights_row_minute()
		_count_insights_row_day()
	if page < 1 or page > INSIGHTS_MAX_PAGE:
		_refuse(INSIGHTS_ROW_REFUSED)


def check_insights_chart_data(
	page: Any = None, order_by: Any = None, card_filters: Any = None, **_: Any
) -> None:
	"""``get_chart_data``: the chart as saved (page 1, the saved order, no card filter) is open to every reader."""
	number = _insights_page(page)
	if number == 1 and not order_by and not card_filters:
		return
	_insights_row_access(number, row_readers=True)


def check_insights_row_reads(page: Any = None, **_: Any) -> None:
	"""The count, drill, filter and card lists: row-level answers, so only administrators and row readers."""
	_insights_row_access(_insights_page(page), row_readers=True)


def check_insights_authoring_rows(page: Any = None, **_: Any) -> None:
	"""The Builder's authoring reads run an ad hoc pipeline with its own limits, so only administrators may run them."""
	_insights_row_access(_insights_page(page), row_readers=False)


# Option C-M, document methods (PR #66 review round 1, F1). Frappe's document-method runners (v1 ``run_doc_method``, v2
# ``run_doc_method`` and ``/document/<dt>/<dn>/method/<m>``, v1 resource ``run_method``, the legacy ``cmd``) never consult
# ``override_whitelisted_methods``, so the wrappers above do not cover the controller methods that return the same rows. The
# gate runs where the boundary already resolves a document method (``boundary.refuse_query_doc_methods``) and is keyed on the
# DocType and the method name, both read from the request the way Frappe reads them. Insights 3.51.2 (``5e46a016``):
#
# * ``Insights Dashboard v3`` ``get_distinct_column_values`` / ``get_filter_column_range`` are ``view.get_filter_values`` /
#   ``get_filter_range`` by another door: row readers within the same windows (:func:`_insights_row_access`).
# * ``Insights Query v3`` ``execute`` (any ``page_size``, may cut before aggregation), ``get_count``,
#   ``get_distinct_column_values``, ``get_column_range`` and ``profile_column`` are the Builder's reads: administrators only.
#   ``download_results`` stays on Insights' own ``can_export`` (a download: Insights' own gate, as for the ``download_*`` natives).
#
# A request that names one of these DocTypes with a method name that cannot be resolved (missing, empty, not a string) is
# refused for everyone who is not an administrator. Any other method name is left to Frappe (its whitelist decides); the
# pin test in ``test_insights_row_doc_methods`` fails when a new Insights version adds a whitelisted method to these
# controllers, so a new row method cannot arrive unclassified.
INSIGHTS_DASHBOARD_DOCTYPE = "Insights Dashboard v3"
INSIGHTS_QUERY_DOCTYPE = "Insights Query v3"
# canonical DocType -> (row-returning document methods, whether a row reader within the budget may call them)
INSIGHTS_ROW_DOC_METHODS: dict[str, tuple[frozenset[str], bool]] = {
	INSIGHTS_DASHBOARD_DOCTYPE: (frozenset({"get_distinct_column_values", "get_filter_column_range"}), True),
	INSIGHTS_QUERY_DOCTYPE: (
		frozenset(
			{"execute", "get_count", "get_distinct_column_values", "get_column_range", "profile_column"}
		),
		False,
	),
}
_INSIGHTS_ROW_DOC_METHODS_BY_FOLDED_NAME = {
	name.casefold(): rule for name, rule in INSIGHTS_ROW_DOC_METHODS.items()
}


def check_insights_doc_methods(doctypes: Iterable[Any], methods: Iterable[Any]) -> None:
	"""Refuse a document-method request that reads Insights rows without the right to. ``doctypes`` are every candidate
	DocType the request names (a decoy cannot shadow the real one: any match counts), ``methods`` every method name it
	carries (the form ``method`` and ``run_method`` values, the v2 path segment). Does nothing for other DocTypes, and
	imports Insights only when an Insights DocType is named."""
	rules = [
		rule
		for doctype in doctypes
		if isinstance(doctype, str)
		and (rule := _INSIGHTS_ROW_DOC_METHODS_BY_FOLDED_NAME.get(doctype.strip().casefold()))
	]
	if not rules:
		return
	names = list(methods)
	if not names or not all(isinstance(name, str) and name.strip() for name in names):
		_insights_row_access(1, row_readers=False)  # unresolvable method: an administrator only
		return
	hit = [row_readers for row_methods, row_readers in rules if any(name in row_methods for name in names)]
	if hit:
		# The strictest rule wins: one administrator-only method among the candidates makes the request administrator-only.
		_insights_row_access(1, row_readers=all(hit))


def _can_read(doctype: str, name: str | None) -> bool:
	"""Whether the session user may read this one record. A name that does not exist is not readable."""
	if not name:
		return False
	try:
		return bool(frappe.has_permission(doctype, ptype="read", doc=name))
	except frappe.DoesNotExistError:
		return False


def _contact_not_found(
	phone_number: Any, parse_fn: Callable[[Any], dict[str, Any]] = crm_parse_phone_number
) -> dict[str, Any]:
	"""The native's not-found shape for ``phone_number``: the national number of a valid number, else the input.
	Both CRM and Telephony return ``{"mobile_no": ...}`` when nothing matches; a refused record returns this too, so
	a refusal cannot be told from an absent record."""
	number = parse_fn(phone_number)
	return {"mobile_no": number.get("national_number") if number.get("is_valid") else phone_number}


def filter_crm_contact(result: Any, phone_number: Any = None, **_: Any) -> Any:
	if not isinstance(result, dict):
		return result
	if result.get("lead"):
		permitted = _can_read("CRM Lead", result.get("lead"))
	elif result.get("name"):
		permitted = _can_read("Contact", result.get("name"))
	elif result.get("deal"):
		permitted = _can_read("CRM Deal", result.get("deal"))
	else:
		return result  # the native's not-found shape: it names no record
	if not permitted:
		return _contact_not_found(phone_number)
	if result.get("deal") and not _can_read("CRM Deal", result.get("deal")):
		result = {key: value for key, value in result.items() if key != "deal"}
	return result


def filter_telephony_contact(result: Any, phone_number: Any = None, **_: Any) -> Any:
	"""Filter ``telephony.api.get_contact_by_phone_number`` per record; an unreadable Contact gets the native not-found
	shape (``{"mobile_no": ...}``)."""
	if isinstance(result, dict):
		if not result.get("name"):
			return result
		if _can_read("Contact", result.get("name")):
			return result
	return _contact_not_found(phone_number, telephony_parse_phone_number)


crm_get_contact_by_phone_number = guard_native(
	"crm_get_contact_by_phone_number",
	crm_integrations_api.get_contact_by_phone_number,
	check_crm_contact_lookup,
	after=filter_crm_contact,
)


@frappe.whitelist(
	methods=list(
		frappe.allowed_http_methods_for_whitelisted_func.get(
			crm_integrations_api.get_contact_lead_or_deal_from_number
		)
		or []
	)
	or None
)
def crm_get_contact_lead_or_deal_from_number(number: str) -> tuple[str, str] | tuple[None, None]:
	"""Guard ``crm.integrations.api.get_contact_lead_or_deal_from_number`` (and its WhatsApp alias).

	Calls the dict-returning ``get_contact_by_phone_number``, filters that one match through :func:`filter_crm_contact`,
	and derives ``(docname, doctype)`` from the filtered dict so an unreadable Contact never reveals its Deal and a
	readable Contact with an unreadable Deal returns ``(contact, "Contact")``.
	"""
	check_crm_contact_lookup()
	raw = frappe.call(crm_integrations_api.get_contact_by_phone_number, phone_number=number)
	contact = filter_crm_contact(raw, phone_number=number)
	if isinstance(contact, dict) and contact.get("name"):
		doctype = "Contact"
		docname = contact.get("name")
		if contact.get("lead"):
			doctype = "CRM Lead"
			docname = contact.get("lead")
		elif contact.get("deal"):
			doctype = "CRM Deal"
			docname = contact.get("deal")
		return docname, doctype
	return None, None


def check_native_permission_only(**_: Any) -> None:
	"""No extra role check: the native checks read on the record itself, and its formatter helpers are filtered by
	:func:`install_identity_filters`."""


crm_get_call_log = guard_native(
	"crm_get_call_log", crm_call_log_doctype.get_call_log, check_native_permission_only
)


def _filtered_call_contact(native: Callable[..., Any]) -> Callable[..., Any]:
	def get_call_contact(call: Any, phone_number: Any) -> Any:
		contact = native(call, phone_number)
		if call.get("reference_doctype") in ("CRM Lead", "CRM Deal") and call.get("reference_docname"):
			return contact  # the native checked read on the referenced record
		return filter_crm_contact(contact, phone_number=phone_number)

	return get_call_contact


def _filtered_reference_contact(native: Callable[..., Any]) -> Callable[..., Any]:
	def get_reference_contact(doctype: str, name: str) -> Any:
		if doctype == "CRM Deal":
			primary = {"parenttype": "CRM Deal", "parent": name, "is_primary": 1}
			contact = frappe.db.get_value("CRM Contacts", primary, "contact")
			if contact and not _can_read("Contact", contact):
				# What the native returns for a Deal with no primary Contact: the Deal's own name fields.
				fields = ["lead_name", "organization", "organization_name"]
				deal = frappe.db.get_value("CRM Deal", name, fields, as_dict=True)
				deal_name = deal and (deal.lead_name or deal.organization or deal.organization_name)
				return deal_name and {"full_name": deal_name}
		return native(doctype, name)

	return get_reference_contact


def _may_identify_telephony_contact(contact: str | None) -> bool:
	"""The F-2 rule: a lookup role, and read on this Contact."""
	return _holds(SALES_USER, SALES_MANAGER, SYSTEM_MANAGER) and _can_read("Contact", contact)


def _telephony_match_refused(phone_number: Any) -> bool:
	match = telephony_api.get_contact_by_phone_number(phone_number)
	return bool(match.get("name")) and not _may_identify_telephony_contact(match.get("name"))


def _filtered_link_call_with_contact(native: Callable[..., Any]) -> Callable[..., Any]:
	def link_call_with_contact(
		contact_number: Any, call_log: Any, doctype: str | None = None, docname: str | None = None
	) -> Any:
		if _telephony_match_refused(contact_number):
			contact_number = ""  # the native matches nothing for an empty number
		return native(contact_number, call_log, doctype, docname)

	return link_call_with_contact


def _telephony_naming_refused(phone_number: Any) -> bool:
	"""Helpdesk's naming rule: the phone-matched Contact is named only to a caller with read on it (no role gate;
	Helpdesk grants Agent read on Contact), so the detail view agrees with Helpdesk's call-log list."""
	match = telephony_api.get_contact_by_phone_number(phone_number)
	return bool(match.get("name")) and not _can_read("Contact", match.get("name"))


def filter_telephony_call_log(call: Any, **_: Any) -> Any:
	"""Show a refused phone match as Telephony shows an unmatched number. The stored ``links`` rows are returned
	unchanged: Helpdesk's call-log editor loads a call through ``get_call_log`` and saves ``links`` back with
	``frappe.client.set_value``, so dropping a row here would delete the stored Contact link of an editor who cannot read
	that Contact. Stored-link readability by other routes is the documented limitation (docs/12 §1.11)."""
	party, number = {"Incoming": ("_caller", "from"), "Outgoing": ("_receiver", "to")}.get(
		call.get("type"), (None, None)
	)
	if party and _telephony_naming_refused(call.get(number)):
		call[party] = {"label": "Unknown", "image": None}
	return call


def _filtered_helpdesk_lookup(native: Callable[..., Any]) -> Callable[..., Any]:
	def get_contact_by_phone_number(phone_number: Any) -> Any:
		contact = native(phone_number)
		if contact.get("name") and not _can_read("Contact", contact.get("name")):
			return _contact_not_found(phone_number, helpdesk_utils.parse_phone_number)
		return contact

	return get_contact_by_phone_number


def _filtered_helpdesk_call_log(native: Callable[..., Any]) -> Callable[..., Any]:
	def parse_call_log(call: Any) -> Any:
		if call.get("links"):
			call["links"] = [
				row
				for row in call["links"]
				if row.get("link_doctype") != "Contact" or _can_read("Contact", row.get("link_name"))
			]
		return native(call)

	return parse_call_log


_IDENTITY_FILTER = "_ai_call_center_identity_filter"

# (module, helper name, wrapper factory). Each helper is looked up as a global of that module when it is called.
IDENTITY_FILTERS = (
	(crm_call_log_doctype, "get_call_contact", _filtered_call_contact),
	(crm_call_log_doctype, "get_reference_contact", _filtered_reference_contact),
	(telephony_api, "link_call_with_contact", _filtered_link_call_with_contact),
	(helpdesk_utils, "get_contact_by_phone_number", _filtered_helpdesk_lookup),
	(helpdesk_utils, "parse_call_log", _filtered_helpdesk_call_log),
)


def install_identity_filters() -> None:
	"""Wrap the upstream helpers in :data:`IDENTITY_FILTERS`, once per process. Runs when this module is imported and as
	a ``before_request`` hook (hooks.py), so a web worker has the filters before it dispatches its first request. The
	marker on the wrapper makes a repeat call, or a reload of this module, a no-op; ``wraps`` keeps the signature."""
	for module, name, build in IDENTITY_FILTERS:
		native = getattr(module, name)
		if getattr(native, _IDENTITY_FILTER, False):
			continue
		wrapper = wraps(native)(build(native))
		setattr(wrapper, _IDENTITY_FILTER, True)
		setattr(module, name, wrapper)


install_identity_filters()

reset_app_sidebar = guard_native(
	"reset_app_sidebar", frappe_sidebar.reset_app_sidebar, check_workspace_manager
)
sidebar_unmark_as_standard = guard_native(
	"sidebar_unmark_as_standard", frappe_sidebar.unmark_as_standard, check_workspace_manager
)
dock_unmark_as_standard = guard_native(
	"dock_unmark_as_standard", frappe_dock.unmark_as_standard, check_workspace_manager
)

# Insights (owner decisions 3 and 4). The natives are dotted paths, so Insights is not imported when this module loads;
# `methods` repeats each native's own verbs (Insights 3.51.2: the image is POST, the preview GET, `verify_workbook` POST,
# the other three AI endpoints take Frappe's default verbs).
insights_dashboard_image = guard_native(
	"insights_dashboard_image",
	f"{INSIGHTS_VIEW}.get_dashboard_image",
	check_insights_download,
	methods=["POST"],
)
insights_dashboard_preview = guard_native(
	"insights_dashboard_preview",
	f"{INSIGHTS_VIEW}.get_dashboard_preview",
	check_insights_download,
	methods=["GET"],
)
insights_search_content = guard_native(
	"insights_search_content", f"{INSIGHTS_AI_SEARCH}.search_content", check_insights_ai_off
)
insights_search_columns = guard_native(
	"insights_search_columns", f"{INSIGHTS_AI_SEARCH}.search_columns", check_insights_ai_off
)
insights_describe_query = guard_native(
	"insights_describe_query", f"{INSIGHTS_AI_LINEAGE}.describe_query", check_insights_ai_off
)
insights_verify_workbook = guard_native(
	"insights_verify_workbook",
	f"{INSIGHTS_AI_VERIFY}.verify_workbook",
	check_insights_ai_off,
	methods=["POST"],
)

# Option C-M row reads. The natives take Frappe's default verbs (no ``methods=``), so the wrappers do too; the tests
# compare them with the verbs Frappe stores for each wrapper. The chart as saved stays open (page 1, no sort).
insights_chart_data = guard_native(
	"insights_chart_data", f"{INSIGHTS_VIEW}.get_chart_data", check_insights_chart_data
)
insights_chart_count = guard_native(
	"insights_chart_count", f"{INSIGHTS_VIEW}.get_chart_count", check_insights_row_reads
)
insights_drill_data = guard_native(
	"insights_drill_data", f"{INSIGHTS_VIEW}.get_drill_data", check_insights_row_reads
)
insights_drill_rows_values = guard_native(
	"insights_drill_rows_values", f"{INSIGHTS_VIEW}.get_drill_rows_values", check_insights_row_reads
)
insights_drill_rows_range = guard_native(
	"insights_drill_rows_range", f"{INSIGHTS_VIEW}.get_drill_rows_range", check_insights_row_reads
)
insights_filter_values = guard_native(
	"insights_filter_values", f"{INSIGHTS_VIEW}.get_filter_values", check_insights_row_reads
)
insights_filter_range = guard_native(
	"insights_filter_range", f"{INSIGHTS_VIEW}.get_filter_range", check_insights_row_reads
)
insights_card_values = guard_native(
	"insights_card_values", f"{INSIGHTS_VIEW}.get_card_values", check_insights_row_reads
)
insights_card_range = guard_native(
	"insights_card_range", f"{INSIGHTS_VIEW}.get_card_range", check_insights_row_reads
)
insights_authoring_chart_data = guard_native(
	"insights_authoring_chart_data", f"{INSIGHTS_AUTHORING}.get_chart_data", check_insights_authoring_rows
)
insights_authoring_chart_count = guard_native(
	"insights_authoring_chart_count", f"{INSIGHTS_AUTHORING}.get_chart_count", check_insights_authoring_rows
)
insights_authoring_drill_data = guard_native(
	"insights_authoring_drill_data", f"{INSIGHTS_AUTHORING}.get_drill_data", check_insights_authoring_rows
)
insights_authoring_drill_rows_values = guard_native(
	"insights_authoring_drill_rows_values",
	f"{INSIGHTS_AUTHORING}.get_drill_rows_values",
	check_insights_authoring_rows,
)
insights_authoring_drill_rows_range = guard_native(
	"insights_authoring_drill_rows_range",
	f"{INSIGHTS_AUTHORING}.get_drill_rows_range",
	check_insights_authoring_rows,
)


def purge_action_log_after_update_tables(result: Any, **_: Any) -> Any:
	"""``after`` of :data:`insights_update_data_source_tables`: Insights' "Update Tables" call has just listed every site
	table with ``frappe.db.bulk_insert`` (no document event), so the unstored ``tabAI Action Log`` listing is deleted in
	the same request, before the response. The native's own result is returned unchanged. ``insights_security`` is looked
	up at call time (the tests patch the purge); it does not import Insights."""
	insights_security.purge_action_log_tables()
	return result


# Final OMEN rehearsal F-1 (PR #71 review B-1): the one Insights entry point that lists the site tables outside a
# data-source save. The native runs first and keeps its own permission check (so ``check_native_permission_only``), then
# the AI Action Log listing is purged. Native verbs: POST (Insights 3.51.2 ``api/data_sources.py``).
insights_update_data_source_tables = guard_native(
	"insights_update_data_source_tables",
	f"{INSIGHTS_DATA_SOURCES}.update_data_source_tables",
	check_native_permission_only,
	after=purge_action_log_after_update_tables,
	methods=["POST"],
)

prefill_quotation_items = guard_native(
	"prefill_quotation_items",
	crm_erpnext_crm_settings.prefill_quotation_items,
	check_prefill_quotation_items,
)
get_call_log = guard_native(
	"get_call_log", telephony_api.get_call_log, check_get_call_log, after=filter_telephony_call_log
)
get_contact_by_phone_number = guard_native(
	"get_contact_by_phone_number",
	telephony_api.get_contact_by_phone_number,
	check_crm_contact_lookup,
	after=filter_telephony_contact,
)
create_call_log = guard_native("create_call_log", telephony_api.create_call_log, check_create_call_log)
crm_create_email_account = guard_native(
	"crm_create_email_account", crm_api_settings.create_email_account, check_create_email_account
)


# I6: Helpdesk v16.2.0 removed ``helpdesk.api.settings.email`` (and its ``create_email_account``; v16.3.0 has no
# replacement endpoint). On Helpdesk 16.1.0 the module exists and its endpoint keeps the same guard. Where it is absent
# the mapped name has no native function left: nothing can reach it, and it refuses every caller if it is ever called.
def _removed_upstream(**_: Any) -> NoReturn:
	"""Stands in for a Helpdesk endpoint that no longer exists (see the note above): refuses every caller."""
	raise frappe.PermissionError("helpdesk_create_email_account_removed_upstream")


helpdesk_api_email = optional_module(HELPDESK_EMAIL_MODULE)
if helpdesk_api_email is not None:
	helpdesk_create_email_account = guard_native(
		"helpdesk_create_email_account", helpdesk_api_email.create_email_account, check_create_email_account
	)
else:
	helpdesk_create_email_account = _removed_upstream

# Frappe `doc_events` before_insert and validate on User Invitation (hooks.py): the roles an invitation may not grant
# unless the session is System Manager. Helpdesk lets Agent Manager invite Agent Manager (its allowed_roles), which
# mints an approver; the guard keeps the rest of Helpdesk's allowed roles open to Agent Manager. On an existing
# invitation that carries a privileged role (before or after), non-System-Manager sessions may only perform, with no
# other field changes, Pending -> Cancelled (`cancel_invite`), Pending -> Expired (`expire`) or Pending -> Accepted
# through `accept`.
PRIVILEGED_INVITE_ROLES = frozenset({AGENT_MANAGER, SYSTEM_MANAGER})


def _invitation_roles(target: Any) -> list[str]:
	return sorted((row.get("role") or "") for row in (target.get("roles") or []))


def _table_rows_equal(doc: Any, before: Any, fieldname: str) -> bool:
	if fieldname == "roles":
		return _invitation_roles(doc) == _invitation_roles(before)
	curr = [r.as_dict() if hasattr(r, "as_dict") else r for r in (doc.get(fieldname) or [])]
	prev = [r.as_dict() if hasattr(r, "as_dict") else r for r in (before.get(fieldname) or [])]
	return curr == prev


def guard_user_invitation(doc: Any, method: str | None = None, *args: Any, **kwargs: Any) -> None:
	granted = {row.get("role") for row in doc.get("roles") or []}
	if method == "before_insert" or doc.is_new():
		if granted & PRIVILEGED_INVITE_ROLES and not _holds(SYSTEM_MANAGER):
			raise frappe.PermissionError(
				"Only System Manager can invite a user with the Agent Manager or System Manager role."
			)
		return
	before = doc.get_doc_before_save()
	previous = {row.get("role") for row in (before.get("roles") if before else None) or []}
	if not ((granted | previous) & PRIVILEGED_INVITE_ROLES) or _holds(SYSTEM_MANAGER):
		return
	if before is None:
		_refuse("Only System Manager can modify a privileged User Invitation.")
	for df in doc.meta.fields:
		if df.fieldtype in frappe.model.table_fields and not _table_rows_equal(doc, before, df.fieldname):
			_refuse("Only System Manager can modify a privileged User Invitation.")
	changed = {
		df.fieldname
		for df in doc.meta.fields
		if df.fieldtype not in frappe.model.NO_VALUE_FIELDS
		and df.fieldtype not in frappe.model.table_fields
		and doc.has_value_changed(df.fieldname)
	}
	if doc.has_value_changed("docstatus"):
		changed.add("docstatus")
	prev_status = before.get("status")
	curr_status = doc.get("status")
	is_cancel = prev_status == "Pending" and curr_status == "Cancelled" and changed == {"status"}
	is_expire = prev_status == "Pending" and curr_status == "Expired" and changed == {"status"}
	# `accept_invitation` saves with ignore_permissions; client and REST saves cannot set doc.flags. Not a Guest check:
	# a logged-in invitee may accept.
	is_accept = (
		bool(doc.flags.ignore_permissions)
		and prev_status == "Pending"
		and curr_status == "Accepted"
		and bool(doc.get("accepted_at"))
		and doc.get("user") == before.get("email")
		and not doc.get("key")
		and changed <= {"status", "accepted_at", "user", "key"}
	)
	if not (is_cancel or is_expire or is_accept):
		_refuse("Only System Manager can modify a privileged User Invitation.")


# Upstream module functions guarded by name and zero-argument (hooks.py `override_whitelisted_methods` lists these, with
# GUARDED_UPSTREAM_CALLS). Also listed in upload_guard.UPLOAD_FILE_GUARDS: the upload route can call them with no arguments.
GUARDED_UPSTREAM = {
	f"{TELEPHONY_TWILIO_API}.fetch_applications": f"{OWNER}.fetch_applications",
}

# Upstream module functions guarded by name that take required arguments (the upload route cannot reach them; see the
# module docstring). hooks.py `override_whitelisted_methods` lists exactly these with GUARDED_UPSTREAM.
GUARDED_UPSTREAM_CALLS = {
	f"{ERPNEXT_CRM_SETTINGS_MODULE}.prefill_quotation_items": f"{OWNER}.prefill_quotation_items",
	f"{TELEPHONY_API}.get_call_log": f"{OWNER}.get_call_log",
	f"{TELEPHONY_API}.get_contact_by_phone_number": f"{OWNER}.get_contact_by_phone_number",
	f"{TELEPHONY_API}.create_call_log": f"{OWNER}.create_call_log",
	f"{CRM_SETTINGS_API}.create_email_account": f"{OWNER}.crm_create_email_account",
	f"{HELPDESK_EMAIL_API}.create_email_account": f"{OWNER}.helpdesk_create_email_account",
	f"{CRM_INTEGRATIONS_API}.get_contact_by_phone_number": f"{OWNER}.crm_get_contact_by_phone_number",
	f"{CRM_INTEGRATIONS_API}.get_contact_lead_or_deal_from_number": (
		f"{OWNER}.crm_get_contact_lead_or_deal_from_number"
	),
	# Re-export alias of the CRM phone lookup above (B2: override_whitelisted_methods matches exact dotted names). CRM
	# 16.8 no longer re-exports the whitelisted lookups from crm.integrations.twilio.api, crm.integrations.exotel.handler
	# or crm.api.whatsapp: those import the non-whitelisted server-side find_* variants, so there is no attribute to
	# override there (test_crm_16_8_phone_lookup_names_are_gone_and_find_variants_are_not_whitelisted pins that).
	"crm.fcrm.doctype.crm_call_log.crm_call_log.get_contact_by_phone_number": (
		f"{OWNER}.crm_get_contact_by_phone_number"
	),
	"crm.fcrm.doctype.crm_call_log.crm_call_log.get_call_log": f"{OWNER}.crm_get_call_log",
	f"{FRAPPE_SIDEBAR}.reset_app_sidebar": f"{OWNER}.reset_app_sidebar",
	f"{FRAPPE_SIDEBAR}.unmark_as_standard": f"{OWNER}.sidebar_unmark_as_standard",
	f"{FRAPPE_DOCK}.unmark_as_standard": f"{OWNER}.dock_unmark_as_standard",
	# Insights (owner decisions 3 and 4). Each native takes a required argument (`dashboard`, `term`, `query`, `workbook`).
	f"{INSIGHTS_VIEW}.get_dashboard_image": f"{OWNER}.insights_dashboard_image",
	f"{INSIGHTS_VIEW}.get_dashboard_preview": f"{OWNER}.insights_dashboard_preview",
	f"{INSIGHTS_AI_SEARCH}.search_content": f"{OWNER}.insights_search_content",
	f"{INSIGHTS_AI_SEARCH}.search_columns": f"{OWNER}.insights_search_columns",
	f"{INSIGHTS_AI_LINEAGE}.describe_query": f"{OWNER}.insights_describe_query",
	f"{INSIGHTS_AI_VERIFY}.verify_workbook": f"{OWNER}.insights_verify_workbook",
	# Option C-M row reads (see the module docstring). The view natives, then the Builder's authoring twins.
	f"{INSIGHTS_VIEW}.get_chart_data": f"{OWNER}.insights_chart_data",
	f"{INSIGHTS_VIEW}.get_chart_count": f"{OWNER}.insights_chart_count",
	f"{INSIGHTS_VIEW}.get_drill_data": f"{OWNER}.insights_drill_data",
	f"{INSIGHTS_VIEW}.get_drill_rows_values": f"{OWNER}.insights_drill_rows_values",
	f"{INSIGHTS_VIEW}.get_drill_rows_range": f"{OWNER}.insights_drill_rows_range",
	f"{INSIGHTS_VIEW}.get_filter_values": f"{OWNER}.insights_filter_values",
	f"{INSIGHTS_VIEW}.get_filter_range": f"{OWNER}.insights_filter_range",
	f"{INSIGHTS_VIEW}.get_card_values": f"{OWNER}.insights_card_values",
	f"{INSIGHTS_VIEW}.get_card_range": f"{OWNER}.insights_card_range",
	f"{INSIGHTS_AUTHORING}.get_chart_data": f"{OWNER}.insights_authoring_chart_data",
	f"{INSIGHTS_AUTHORING}.get_chart_count": f"{OWNER}.insights_authoring_chart_count",
	f"{INSIGHTS_AUTHORING}.get_drill_data": f"{OWNER}.insights_authoring_drill_data",
	f"{INSIGHTS_AUTHORING}.get_drill_rows_values": f"{OWNER}.insights_authoring_drill_rows_values",
	f"{INSIGHTS_AUTHORING}.get_drill_rows_range": f"{OWNER}.insights_authoring_drill_rows_range",
	# F-1 (PR #71 review B-1): "Update Tables" re-lists the site tables with bulk_insert; the wrapper purges after it.
	f"{INSIGHTS_DATA_SOURCES}.update_data_source_tables": f"{OWNER}.insights_update_data_source_tables",
}

# Upstream DocType -> controller class (hooks.py `override_doctype_class` lists exactly these).
DOCTYPE_CONTROLLERS = {
	"FCRM Settings": f"{OWNER}.GuardedFCRMSettings",
	"ERPNext CRM Settings": f"{OWNER}.GuardedERPNextCRMSettings",
}

# Controller methods guarded by the subclasses above, as `module.name` (boundary test: they are whitelisted here).
DOCTYPE_METHOD_GUARDS = frozenset(
	{
		f"{OWNER}.restore_defaults",
		f"{OWNER}.restore_demo_data",
		f"{OWNER}.reset_erpnext_form_script",
		f"{OWNER}.get_external_companies",
		f"{OWNER}.run_product_sync",
	}
)

# The User Invitation before_insert and validate guard (hooks.py `doc_events`); a hook, not a whitelisted method.
USER_INVITATION_GUARD = f"{OWNER}.guard_user_invitation"
