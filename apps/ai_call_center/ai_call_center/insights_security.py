"""The five Insights security settings of deploy/README.md section 5.1, checked on every migrate.

Council D3 (COUNCIL-STRATEGY-RECONCILED.md): the settings are enforced by tests or an ``after_migrate``
assertion. ``assert_compliant`` is that assertion. When Insights is installed and its stored content
breaks a setting, the migrate fails, so a non-compliant site cannot be left running quietly.

One breach is remediated before it is judged: an ``Insights Table v3`` row for ``tabAI Action Log`` that is not
stored. Insights lists every site table on install and on every ``Insights Data Source v3`` save, so on a site
where this app is already installed (the Hub) the row appears by itself, and a hook that only threw would make the
migrate after ``install-app insights`` fail and roll ``allow_download`` back to 1 (final OMEN rehearsal F-1,
2026-12-11). ``assert_compliant`` therefore (1) writes ``allow_download`` = 0 and COMMITS it, (2) deletes those
rows and commits, (3) re-reads the site and throws on whatever is still non-compliant, a stored copy of the log
and any query, chart or dashboard that names it included. ``purge_action_log_tables`` (an ``Insights Data Source
v3`` ``on_update`` doc event) deletes the same rows the moment Insights re-lists the tables, and
``refuse_action_log_table`` (an ``Insights Table v3`` ``validate`` doc event) refuses a document INSERT of such a
row. Insights' own ``update_table_list`` writes with ``frappe.db.bulk_insert``, which fires no document event, so
``upstream_guard.insights_update_data_source_tables`` wraps Insights' "Update Tables" call
(``insights.api.data_sources.update_data_source_tables``, the only entry point that reaches ``update_table_list``
outside a data-source save) and runs ``purge_action_log_tables`` right after the native, in the same request. The
refusal covers a NEW row only. Insights' own import ends with a save of the existing row that sets ``stored = 1``
(``WarehouseTableImporter.update_insights_table``); refusing that save would leave a Data Store copy of the log
whose row never says ``stored``, so no check would see it (PR #71 review B-1). ``violations`` also treats any
``Insights Table Import Log`` entry for AI Action Log, of any status, as a breach of settings 1 and 2: a copy is
caught whatever left it behind.

The rules are a pure function of a snapshot (``violations``), so they are unit-tested without a site.
``read_snapshot`` is the only Frappe-bound part. Frappe is imported lazily so this module loads
without a bench.

Insights 3.51.2 copies a table into the Data Store in one job only (``DATA_STORE_IMPORT_JOB``). Five entry points
queue it: ``insights.api.data_store.import_table``, ``Insights Table v3.import_to_warehouse``, ``Insights Query
v3.refresh_stored_tables``, the scheduled ``insights.api.data_store.sync_tables``, and a query run with
``use_live_connection`` = 0 (``WarehouseTable.get_ibis_table``; the DocType default is 0). Frappe runs ``before_job``
hooks before the job method and a raise ends the job (``frappe/utils/background_jobs.py`` ``_execute_job``), so one
hook covers all five. ``enable_data_store`` is read only by the Insights UI; it is written to 0 on each migrate as a
second layer, not as the control.

Settings (section 5.1):
1. No stored (Data Store) copy of a protected table. The import job for one is refused at run time
   (``refuse_protected_import_job``); a copy that exists anyway fails the migrate.
2. AI Action Log is excluded from every Insights table, query, chart and dashboard. A listed (not stored) table
   row is deleted by the remediation above; a stored copy, an ``Insights Table Import Log`` entry for the log, or
   a query, chart or dashboard that names the log, fails the migrate.
3. No public dashboards or charts (visibility is Private or Roles only).
4. ``run_as_owner`` is off on every chart.
5. Native SQL, scripts and stored-procedure data sources are admin-only: a native or script query
   has an Insights Admin owner, and at most two named Insights Admins exist (Administrator aside).
6. Data download is off (owner decision 3, 2026-12-10): ``Insights Settings.allow_download`` is 0.
   Insights 3.51.2 reads it in ``permissions.can_download`` for every user. ``assert_compliant`` sets it to 0
   on each migrate, so only users that Insights treats as admins (``is_admin``) can download.
7. No AI-assistant or Flow access through Insights (owner decision 4, 2026-12-10): no Insights role is an
   AI or Flow access role, and no Insights role holds any permission on an AI, protected or native protected
   DocType. AI access comes only from the separately authorized Flow role (ACC Flow Pilot, PR #48 and #52).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

INSIGHTS_TABLE_DOCTYPE = "Insights Table v3"
ROLE_ADMIN = "Insights Admin"
ADMIN_OWNER = "Administrator"
MAX_NAMED_ADMINS = 2
AI_ACTION_LOG = "AI Action Log"
DATA_STORE_IMPORT_JOB = (
	"insights.insights.doctype.insights_data_source_v3.data_warehouse.execute_warehouse_table_import"
)
PUBLIC_VISIBILITY = frozenset({"Public", "Everyone"})
INSIGHTS_ROLES = ("Insights User", "Insights Admin")

# Protected tables: the ACC protected and audited DocTypes (boundary.AUDITED_DOCTYPES), plus the
# native tables that hold call, appointment, ticket and contact data. Any "AI " table is protected too.
NATIVE_PROTECTED_TABLES = frozenset({"TP Call Log", "HD Ticket", "Appointment", "Contact"})

# Roles that open AI-assistant or Flow access. Owner decision 4 (2026-12-10): an Insights role never
# grants them. AI access comes only from the separately authorized Flow role.
AI_ACCESS_ROLES = frozenset({"ACC Flow Pilot", "Flow User"})
AI_ROLE_PREFIXES = ("AI ", "Flow ")


@dataclass(frozen=True)
class TableRow:
	name: str
	table: str
	stored: bool


@dataclass(frozen=True)
class ImportLogRow:
	"""One ``Insights Table Import Log`` entry: Insights' record of a Data Store import of ``table`` (any status)."""

	name: str
	table: str
	status: str = ""


@dataclass(frozen=True)
class ChartRow:
	name: str
	visibility: str
	run_as_owner: bool
	text: str = ""


@dataclass(frozen=True)
class DashboardRow:
	name: str
	visibility: str
	text: str = ""


@dataclass(frozen=True)
class QueryRow:
	name: str
	owner: str
	is_native_query: bool
	is_script_query: bool
	text: str = ""


@dataclass(frozen=True)
class Snapshot:
	tables: tuple[TableRow, ...] = ()
	charts: tuple[ChartRow, ...] = ()
	dashboards: tuple[DashboardRow, ...] = ()
	queries: tuple[QueryRow, ...] = ()
	admins: tuple[str, ...] = ()
	stored_procedure_sources: tuple[str, ...] = ()
	protected_tables: frozenset[str] = field(default_factory=frozenset)
	# Setting 6: the site's ``Insights Settings.allow_download``. False is the compliant value.
	allow_download: bool = False
	# Setting 7: DocTypes on which an Insights role holds any permission (DocPerm or Custom DocPerm).
	insights_grants: tuple[str, ...] = ()
	# Settings 1 and 2: Data Store import logs. A log for AI Action Log means a copy was imported (PR #71 review B-1).
	import_logs: tuple[ImportLogRow, ...] = ()


def is_ai_access_role(role: str) -> bool:
	"""Whether ``role`` opens AI-assistant or Flow access. An Insights role must never be one."""
	return role in AI_ACCESS_ROLES or role.startswith(AI_ROLE_PREFIXES) or "MCP" in role.upper()


def _table_name(table: str) -> str:
	"""``tabAI Session`` and ``AI Session`` name the same DocType."""
	if table.startswith("tab") and len(table) > 3 and table[3].isupper():
		return table[3:]
	return table


def _is_protected(table: str, protected: frozenset[str]) -> bool:
	name = _table_name(table)
	return name in protected or name in NATIVE_PROTECTED_TABLES or name.startswith("AI ") or not name


def _mentions_action_log(text: str) -> bool:
	lowered = text.lower()
	return AI_ACTION_LOG.lower() in lowered or "ai_action_log" in lowered


def violations(snapshot: Snapshot) -> list[str]:
	"""Every breach of the five settings in ``snapshot``. Empty means compliant."""
	problems: list[str] = []
	protected = snapshot.protected_tables

	for row in snapshot.tables:
		if row.stored and _is_protected(row.table, protected):
			problems.append(
				f"Setting 1: Insights table {row.name} stores {row.table} (stored = 1); Data Store copies ignore Desk permissions"
			)
		if _table_name(row.table) == AI_ACTION_LOG:
			problems.append(f"Setting 2: Insights table {row.name} reads {AI_ACTION_LOG}")

	for log in snapshot.import_logs:
		if _table_name(log.table) == AI_ACTION_LOG:
			problems.append(
				f"Setting 1 and 2: Insights Table Import Log {log.name} ({log.status or 'no status'}) records a "
				f"Data Store import of {AI_ACTION_LOG}; a copy may exist in the Data Store. Remove the copy and the log"
			)

	for query in snapshot.queries:
		if _mentions_action_log(query.text):
			problems.append(f"Setting 2: Insights query {query.name} refers to {AI_ACTION_LOG}")

	for chart in snapshot.charts:
		if _mentions_action_log(chart.text):
			problems.append(f"Setting 2: Insights chart {chart.name} refers to {AI_ACTION_LOG}")
		if chart.visibility in PUBLIC_VISIBILITY:
			problems.append(f"Setting 3: Insights chart {chart.name} is {chart.visibility}")
		if chart.run_as_owner:
			problems.append(f"Setting 4: Insights chart {chart.name} has Run as owner on")

	for dashboard in snapshot.dashboards:
		if _mentions_action_log(dashboard.text):
			problems.append(f"Setting 2: Insights dashboard {dashboard.name} refers to {AI_ACTION_LOG}")
		if dashboard.visibility in PUBLIC_VISIBILITY:
			problems.append(f"Setting 3: Insights dashboard {dashboard.name} is {dashboard.visibility}")

	allowed_owners = set(snapshot.admins) | {ADMIN_OWNER}
	for query in snapshot.queries:
		if (query.is_native_query or query.is_script_query) and query.owner not in allowed_owners:
			problems.append(
				f"Setting 5: {'native SQL' if query.is_native_query else 'script'} query {query.name} "
				f"is owned by {query.owner}, who is not an Insights Admin"
			)

	for source in snapshot.stored_procedure_sources:
		problems.append(f"Setting 5: data source {source} allows stored-procedure execution")

	named = [admin for admin in snapshot.admins if admin not in (ADMIN_OWNER, "Guest")]
	if len(named) > MAX_NAMED_ADMINS:
		problems.append(
			f"Setting 5: {len(named)} named Insights Admins; at most {MAX_NAMED_ADMINS} are allowed"
		)

	if snapshot.allow_download:
		problems.append(
			"Setting 6: Insights Settings.allow_download is on; ordinary Insights users can download rows "
			"(Insights 3.51.2 permissions.can_download). Turn it off"
		)

	for role in INSIGHTS_ROLES:
		if is_ai_access_role(role):
			problems.append(
				f"Setting 7: {role} is an AI or Flow access role; an Insights role must not grant AI access"
			)
	for doctype in sorted(set(snapshot.insights_grants)):
		if _is_protected(doctype, protected):
			problems.append(
				f"Setting 7: an Insights role holds a permission on {doctype}; Insights roles reach no AI or protected DocType"
			)

	return problems


def read_snapshot() -> Snapshot:
	"""The live Insights content of this site. Frappe permissions are not applied (``get_all``)."""
	import frappe
	from frappe.utils import cstr

	from ai_call_center.boundary import AUDITED_DOCTYPES

	def rows(doctype: str, fields: list[str]) -> list[dict[str, Any]]:
		return frappe.get_all(doctype, fields=fields)

	tables = tuple(
		TableRow(cstr(r.name), cstr(r.table), bool(r.stored))
		for r in rows("Insights Table v3", ["name", "table", "stored"])
	)
	import_logs = tuple(
		ImportLogRow(cstr(r.name), cstr(r.table_name), cstr(r.status))
		for r in frappe.get_all(
			"Insights Table Import Log",
			filters={"table_name": ["in", [AI_ACTION_LOG, f"tab{AI_ACTION_LOG}"]]},
			fields=["name", "table_name", "status"],
		)
	)
	charts = tuple(
		ChartRow(cstr(r.name), cstr(r.visibility), bool(r.run_as_owner), cstr(r.config))
		for r in rows("Insights Chart v3", ["name", "visibility", "run_as_owner", "config"])
	)
	dashboards = tuple(
		DashboardRow(cstr(r.name), cstr(r.visibility), cstr(r.items))
		for r in rows("Insights Dashboard v3", ["name", "visibility", "items"])
	)
	queries = tuple(
		QueryRow(
			cstr(r.name),
			cstr(r.owner),
			bool(r.is_native_query),
			bool(r.is_script_query),
			cstr(r.operations),
		)
		for r in rows(
			"Insights Query v3", ["name", "owner", "is_native_query", "is_script_query", "operations"]
		)
	)
	admins = tuple(
		sorted(
			set(
				frappe.get_all("Has Role", filters={"role": ROLE_ADMIN, "parenttype": "User"}, pluck="parent")
			)
		)
	)
	sources = tuple(
		cstr(r.name)
		for r in rows("Insights Data Source v3", ["name", "enable_stored_procedure_execution"])
		if r.enable_stored_procedure_execution
	)
	allow_download = bool(frappe.db.get_single_value("Insights Settings", "allow_download"))
	grant_params = (tuple(INSIGHTS_ROLES),)
	grants = tuple(
		sorted(
			set(frappe.db.sql_list("select distinct parent from `tabDocPerm` where role in %s", grant_params))
			| set(
				frappe.db.sql_list(
					"select distinct parent from `tabCustom DocPerm` where role in %s", grant_params
				)
			)
		)
	)
	return Snapshot(
		tables=tables,
		charts=charts,
		dashboards=dashboards,
		queries=queries,
		admins=admins,
		stored_procedure_sources=sources,
		protected_tables=frozenset(AUDITED_DOCTYPES),
		allow_download=allow_download,
		insights_grants=grants,
		import_logs=import_logs,
	)


def insights_installed() -> bool:
	import frappe

	return bool(frappe.db.exists("DocType", INSIGHTS_TABLE_DOCTYPE))


def enforce_download_off() -> None:
	"""Setting 6: write ``allow_download`` = 0 (owner decision 3). Insights Admin does not bypass it; is_admin users do."""
	import frappe

	frappe.db.set_single_value("Insights Settings", "allow_download", 0)


def enforce_data_store_off() -> None:
	"""Write ``Insights Settings.enable_data_store`` = 0. Insights ships 1. The field is read only in the Insights UI
	(the Data Store page and the per-query switch), so this is a second layer, not the control."""
	import frappe

	frappe.db.set_single_value("Insights Settings", "enable_data_store", 0)


def _import_table(table: Any) -> str:
	"""Mirrors Insights' ``insights_table_v3.strip_schema_prefix``: ``public.tabHD Ticket`` -> ``tabHD Ticket``."""
	name = str(table or "")
	_schema, separator, rest = name.partition(".")
	return rest if separator and rest.startswith("tab") else name


def is_protected_import_job(method: Any, kwargs: Any, protected: frozenset[str]) -> bool:
	"""Pure. Whether the background job ``method(**kwargs)`` is Insights' Data Store import of a protected table, by
	the same rule as setting 1 in ``violations``. A job without a usable ``table_name`` counts as protected (fails
	closed). Keyed on the table name only, like setting 1, whatever the data source."""
	if method != DATA_STORE_IMPORT_JOB:
		return False
	table = kwargs.get("table_name") if isinstance(kwargs, dict) else None
	return _is_protected(_import_table(table), protected)


def acc_protected_tables() -> frozenset[str]:
	"""The set ``read_snapshot`` gives ``violations``: the ACC protected and audited DocTypes."""
	from ai_call_center.boundary import AUDITED_DOCTYPES

	return frozenset(AUDITED_DOCTYPES)


def refuse_protected_import_job(
	method: str | None = None, kwargs: dict[str, Any] | None = None, **_ignored: Any
) -> None:
	"""``before_job`` hook (setting 1 at run time). Frappe calls it as ``frappe.call(hook, method=<job method name>,
	kwargs=<job kwargs>, transaction_type="job")``; the import job's kwargs are ``data_source`` and ``table_name``.
	Raises before Insights reads a row, so a refused job writes no copy and no import log. Returns at once for any
	other job, without loading the protected set."""
	if method != DATA_STORE_IMPORT_JOB:
		return
	if not is_protected_import_job(method, kwargs, acc_protected_tables()):
		return
	import frappe

	table = str(kwargs.get("table_name") or "") if isinstance(kwargs, dict) else ""
	label = table or "a table with no name"
	frappe.logger("ai_call_center").warning("insights_security: refused the Data Store import of %s", label)
	frappe.throw(
		f"Insights may not copy {label} into its Data Store: it is a protected table "
		"(deploy/README.md section 5.1, setting 1). Run the query on the live connection instead.",
		frappe.PermissionError,
	)


def removable_action_log_tables(snapshot: Snapshot) -> tuple[str, ...]:
	"""Names of the ``Insights Table v3`` rows that name AI Action Log and may simply be deleted: a listing only. A
	stored row (a Data Store copy of the log) is never deleted here; it fails the migrate instead."""
	return tuple(
		row.name for row in snapshot.tables if _table_name(row.table) == AI_ACTION_LOG and not row.stored
	)


def delete_table_rows(names: list[str] | tuple[str, ...]) -> None:
	"""Delete the given ``Insights Table v3`` rows (the listing only; the table itself is not touched)."""
	import frappe

	if not names:
		return
	frappe.db.delete(INSIGHTS_TABLE_DOCTYPE, {"name": ["in", list(names)]})
	frappe.logger("ai_call_center").info(
		"insights_security: removed %d %s row(s) that list %s",
		len(names),
		INSIGHTS_TABLE_DOCTYPE,
		AI_ACTION_LOG,
	)


def purge_action_log_tables(doc: Any = None, method: str | None = None) -> None:
	"""``Insights Data Source v3`` ``on_update`` doc event. Insights lists every table of the site database in its own
	``on_update`` (``update_table_list``), including ``tabAI Action Log``; Frappe runs the doc events after the
	controller method, in the same transaction, so the row is gone before ``sync_fixtures`` returns and before any
	``after_migrate`` hook. Also called by ``upstream_guard.insights_update_data_source_tables`` right after Insights'
	"Update Tables" call. It deletes an unstored AI Action Log listing from any data source (an external source never
	lists a site table, so nothing else is lost). Deletes only unstored listing rows; never raises on an empty result."""
	import frappe

	names = frappe.get_all(
		INSIGHTS_TABLE_DOCTYPE,
		filters={"table": ["in", [AI_ACTION_LOG, f"tab{AI_ACTION_LOG}"]], "stored": 0},
		pluck="name",
	)
	delete_table_rows(tuple(names))


def refuse_action_log_table(doc: Any, method: str | None = None) -> None:
	"""``Insights Table v3`` ``validate`` doc event: a NEW row for AI Action Log is refused. Setting 2: the log is
	excluded from every Insights table. An existing row is never refused: Insights' own import saves it with
	``stored = 1`` when a copy lands, and refusing that save would hide the copy from every check (PR #71 review B-1)."""
	import frappe

	if doc.is_new() and _table_name(str(getattr(doc, "table", "") or "")) == AI_ACTION_LOG:
		frappe.throw(
			f"{AI_ACTION_LOG} is excluded from every Insights table (deploy/README.md section 5.1, setting 2).",
			frappe.PermissionError,
		)


def assert_compliant() -> None:
	"""``after_migrate`` entry point. Does nothing when Insights is not installed.

	Order matters. ``allow_download`` and ``enable_data_store`` are written and committed FIRST, so the throw below
	can never roll ``allow_download`` back to Insights' shipped 1, or ``enable_data_store`` back to 1. The unstored AI Action Log table rows are then
	deleted and committed, the site is read again, and the migrate fails on whatever is still non-compliant, so a remediation that did nothing fails closed."""
	import frappe

	if not insights_installed():
		return

	enforce_download_off()
	enforce_data_store_off()
	frappe.db.commit()  # durable before any later setting can fail the migrate
	snapshot = read_snapshot()
	removable = removable_action_log_tables(snapshot)
	if removable:
		delete_table_rows(removable)
		frappe.db.commit()
		snapshot = read_snapshot()
	problems = violations(snapshot)
	if problems:
		frappe.throw(
			"Insights breaks the required security settings (deploy/README.md section 5.1). Fix these before migrating:\n"
			+ "\n".join(problems),
			frappe.ValidationError,
		)
