"""Non-destructive synthetic seed for the Demo Clinic MVP.

The committed, numbered files in ``ai_call_center/seed/`` are the ONLY seed source for records. Their records
are applied in filename order by :func:`seed`, which runs on ``after_install`` and
``after_migrate``. The one other input is the versioned AI price table (I4b): :func:`seed` ends by calling
``operating_metrics.seed_price_table``, which inserts the missing price versions of
``ai_call_center/price_table/`` (blank rates) and never replaces an owner's row. Seeding is insert-if-missing: a record whose doctype + name already exists is
never modified, deleted or recreated (so ``bench migrate`` cannot reset a seeded user's enabled
state, roles, password or API key); a missing record is inserted. Frappe's file importer is
deliberately NOT used because it deletes and re-inserts existing records. The Single
``Appointment Booking Settings`` always "exists", so it is populated only while it has no agents
configured and is never overwritten afterwards; site config ``ai_call_center_seed_booking_pool = 0``
stops even that refill (BOOK-03, B3: an operator who empties the pool on purpose keeps it empty). The protected Single ``AI Settings`` (seed-only:
no role may edit it) gets its seed values only while its ``business`` is empty, inside
``boundary.trusted_write()``. Its ``pepper_secret`` is handled independently of that marker: a pepper
already stored is always kept (a restored or partially initialised site keeps it even if ``business``
is empty), and a missing one is generated per site (never committed, never logged) inside the same
``trusted_write()`` - also on an otherwise configured site, where only the pepper is added and every
other (possibly staff-edited) setting is left unchanged.
Custom fields on upstream DocTypes (SEC-02c: ``Contact.contact_preference`` and
``Contact.ai_operation``) are created through Frappe's ``create_custom_fields(..., update=False)``,
which inserts a field only while no Custom Field with that DocType + fieldname exists; the Contact
``track_changes`` Property Setter is an ordinary insert-if-missing record.
There is deliberately no ``fixtures`` hook and no ``fixtures/`` directory, so ``bench
export-fixtures`` cannot capture or overwrite non-seed site data, and Frappe's automatic
``sync_fixtures`` does not import these files a second time.

The ``Demo Clinic Holidays`` Holiday List is not a static file: :func:`ensure_holiday_list`
keeps it covering ``[1 Jan of the current year, 31 Dec of the next year]`` (computed from the
site clock); on an existing list it only widens ``from_date`` / ``to_date`` in place. It runs before the files on install/migrate and daily from the scheduler, so
ERPNext's Appointment Booking Settings validation (``from_date <= today <= to_date``) never
expires on a running site.

:func:`reset_demo` is run only by hand (``bench --site <site> execute
ai_call_center.seeding.reset_demo``) and only on a site whose effective Frappe site configuration (site config merged with the
bench-wide common config) opts in (:func:`assert_demo_site`). It inserts or saves only
reset-managed seed-set documents: the doctype
+ name pairs in the seed files (including the Single ``Appointment Booking Settings`` and the
Contact ``Custom Field`` records, but skipping ``AI Settings`` and its ``pepper_secret``) and the
Holiday List (widened only, as above). It deletes no document (child-table rows of a restored seed
record are replaced) and does not itself write ``AI Action Log`` / ``AI Operation`` rows, touch
records created during a demo run, or touch ``AI Settings`` or its ``pepper_secret``. Saving a
changed seed record runs the normal framework hooks (``Version`` rows; Frappe's ``User`` ->
``Contact`` sync, which finds the Contact by e-mail and can save or create a non-seed ``Contact``;
ERPNext's ``Customer`` primary-contact sync, which sets ``is_primary_contact`` on whichever
``Contact`` a restored demo ``Customer`` names as primary, even a non-seed one) AND this app's own
document hooks: restoring an identifying field of a seeded ``Contact`` ends the *verification* of
caller sessions bound to that Contact (the session itself stays usable unverified) and appends one
``AI Action Log`` row per affected session, writing nothing if no such session exists
(``profile.py``); restoring a seeded ``User`` whose role set or ``user_type`` changes, or that goes
from enabled to disabled, or a seeded ``Role`` whose ``desk_access`` changes (for that role's
holders), schedules after commit the revocation of the affected users' sessions and API key/secret
and appends ``AI Action Log`` rows (``staff_sessions.py``) - so an API key (e.g. for a service user
such as ``ai-trusted-runtime@example.test`` or ``ai-receptionist@example.test``) must be reissued
only when it was revoked this way (e.g. its roles or ``user_type`` were restored); restoring other
fields (e.g. a name) revokes nothing and writes no audit row. ``reset_demo`` is not atomic (a
``Custom Field`` change commits earlier writes on MariaDB) and is safe to re-run; on failure in
the holiday-list step or while processing a record it prints a diagnostic line before re-raising,
whereas a failure at the final commit propagates without it (the diagnostic line is not covered by
a test). Role Profiles assigned to seeded users are not cleared; a record whose seed-declared
fields still differ after the save is listed under ``not_restored`` (with the text ``"role profile assigned"``
when the ``User`` still differs and has a Role Profile assigned (with the current seed this
happens when the profile's roles differ from the seed roles)); a
profile with the same role set leaves the user matching and unreported. A record listed under
``not_restored`` was still saved (its other seed fields were written, hooks ran, and its
``modified`` stamp and ``Version`` row change on each run). It is not a whitelisted method and no
hook calls it.
"""

from __future__ import annotations

import copy
import datetime
import json
import re
import secrets
from pathlib import Path

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import cint, cstr, flt, getdate

from ai_call_center import operating_metrics
from ai_call_center.booking_setup import seed_booking_pool_enabled
from ai_call_center.boundary import trusted_write

SEED_DIR = Path(__file__).resolve().parent / "seed"
SEED_FILE_RE = re.compile(r"\d{2}_[a-z0-9_]+\.json")
HOLIDAY_LIST = "Demo Clinic Holidays"
BOOKING_SETTINGS = "Appointment Booking Settings"
AI_SETTINGS = "AI Settings"
# Seeded Singles and the field whose value marks them as configured (then never overwritten).
SEEDED_SINGLES = {BOOKING_SETTINGS: "agent_list", AI_SETTINGS: "business"}
PEPPER_FIELD = "pepper_secret"
DEMO_MARKER_KEY = "ai_call_center_site_marker"
DEMO_MARKER_VALUE = "demo"
DEMO_RESET_SITES_KEY = "ai_call_center_reset_allowed_sites"
_NOT_FIELDS = ("doctype", "name", "docstatus")
# Seed fields that are install metadata, not demo state: the reset never compares them. Frappe creates
# every role named in a DocType's DocPerms (e.g. ``AI Operations Manager``) with ``is_custom=0`` while
# the DocTypes sync, before ``seed()`` runs, and ``seed()`` leaves an existing record untouched, so
# comparing ``is_custom`` would report such a role as restored on the first reset of a fresh site.
_INSTALL_METADATA = {"Role": ("is_custom",)}


def pepper_is_stored() -> bool:
	"""Whether ``AI Settings`` already has a pepper in Frappe's password store (checked independently
	of the ``business`` marker; the value itself is never read here)."""
	return bool(
		frappe.db.exists("__Auth", {"doctype": AI_SETTINGS, "name": AI_SETTINGS, "fieldname": PEPPER_FIELD})
	)


def generate_pepper() -> str:
	"""A new per-site pepper (64 lowercase hex characters). Called only inside ``trusted_write()``."""
	return secrets.token_hex(32)


def today() -> datetime.date:
	"""Site-local current date (patched in tests to control the clock)."""
	return getdate()


def holiday_window(on: datetime.date) -> tuple[datetime.date, datetime.date]:
	return datetime.date(on.year, 1, 1), datetime.date(on.year + 1, 12, 31)


def _as_date(value: object) -> datetime.date:
	return datetime.date.fromisoformat(str(value))


def ensure_holiday_list() -> None:
	"""Create or widen the Holiday List so it covers the policy window for today()."""
	start, end = holiday_window(today())
	if not frappe.db.exists("Holiday List", HOLIDAY_LIST):
		frappe.get_doc(
			{
				"doctype": "Holiday List",
				"holiday_list_name": HOLIDAY_LIST,
				"from_date": start,
				"to_date": end,
			}
		).insert(ignore_permissions=True)
		return

	holiday_list = frappe.get_doc("Holiday List", HOLIDAY_LIST)
	changed = False
	if _as_date(holiday_list.from_date) > start:
		holiday_list.from_date = start
		changed = True
	if _as_date(holiday_list.to_date) < end:
		holiday_list.to_date = end
		changed = True
	if changed:
		holiday_list.save(ignore_permissions=True)


def seed_files() -> list[Path]:
	files = sorted(SEED_DIR.iterdir())
	unexpected = [f.name for f in files if not SEED_FILE_RE.fullmatch(f.name)]
	if unexpected:
		frappe.throw(f"Unexpected (unnumbered) files in {SEED_DIR}: {', '.join(unexpected)}")
	return files


def seed_records() -> list[dict]:
	"""All committed seed records, in apply order."""
	return [record for path in seed_files() for record in json.loads(path.read_text(encoding="utf-8"))]


def _insert_if_missing(record: dict) -> None:
	doctype = record["doctype"]
	if doctype == "Custom Field":
		field = copy.deepcopy({k: v for k, v in record.items() if k not in ("doctype", "dt", "name")})
		create_custom_fields({record["dt"]: [field]}, update=False)  # never updates an existing field
		return
	if frappe.get_meta(doctype).issingle:
		if doctype == AI_SETTINGS:
			_seed_ai_settings(record)
			return
		settings = frappe.get_single(doctype)
		marker = SEEDED_SINGLES.get(doctype)
		if not marker or settings.get(marker):
			return  # already configured: never overwrite an operator's settings
		if doctype == BOOKING_SETTINGS and not seed_booking_pool_enabled():
			return  # B3: the operator opted out of refilling an emptied agent pool (site config)
		settings.update(copy.deepcopy({k: v for k, v in record.items() if k not in ("doctype", "name")}))
		settings.flags.ignore_links = True
		settings.save(ignore_permissions=True)
		return

	if frappe.db.exists(doctype, record["name"]):
		return  # existing record: left completely untouched

	# Deep copy: Frappe writes "doctype" (and more) into the child-row dicts it is handed, which
	# would otherwise mutate the seed record's own rows.
	doc = frappe.get_doc(copy.deepcopy({**record, "__islocal": 1}))
	doc.flags.ignore_links = True
	# in_import keeps the committed name (frappe.model.naming.set_new_name); emails stay muted.
	saved = frappe.flags.in_import, frappe.flags.mute_emails
	frappe.flags.in_import = frappe.flags.mute_emails = True
	try:
		doc.insert(ignore_permissions=True)
	finally:
		frappe.flags.in_import, frappe.flags.mute_emails = saved


def _seed_ai_settings(record: dict) -> None:
	"""Fill ``AI Settings`` while unconfigured and make sure a pepper is stored, inside ``trusted_write()``.

	The two decisions are independent: the seed values are applied only while ``business`` is empty
	(an operator's settings are never overwritten), and the pepper presence is checked on its own, so a
	configured site whose pepper is missing gets a new pepper and nothing else."""
	settings = frappe.get_single(AI_SETTINGS)
	configured = bool(settings.get(SEEDED_SINGLES[AI_SETTINGS]))
	stored = pepper_is_stored()
	if configured and stored:
		return  # fully configured: nothing to do
	with trusted_write():
		if not configured:
			settings.update(copy.deepcopy({k: v for k, v in record.items() if k not in ("doctype", "name")}))
		if stored:
			# Restored or partially initialised site: never replace (or clear) the stored pepper,
			# whatever `business` says. Frappe's dummy placeholder ("*" only) keeps __Auth untouched
			# (Document._save_passwords) and restores the masked field, which Frappe would otherwise
			# treat as empty and remove the stored pepper on a later save.
			settings.pepper_secret = "*" * 64
		else:
			settings.pepper_secret = generate_pepper()  # per site; stored encrypted in __Auth
		settings.flags.ignore_links = True
		settings.save(ignore_permissions=True)


def seed() -> None:
	"""after_install / after_migrate: Holiday List first, then numbered files in order."""
	ensure_holiday_list()
	for path in seed_files():
		for record in json.loads(path.read_text(encoding="utf-8")):
			_insert_if_missing(record)
		frappe.db.commit()
	# I4b: the versioned AI price table, insert-if-missing per (model, effective-from); an owner's rates are kept.
	operating_metrics.seed_price_table()
	frappe.db.commit()


# --- demo reset (E2E-38) ---------------------------------------------------------------------------


def _normalize(fieldtype: str | None, value: object) -> object:
	"""Compare seed JSON values with stored values independent of DB/driver representation."""
	if fieldtype in ("Int", "Check"):
		return cint(value)
	if fieldtype in ("Float", "Currency", "Percent"):
		return flt(value)
	if fieldtype == "Time" and value not in (None, ""):
		if isinstance(value, datetime.timedelta):
			seconds = int(value.total_seconds())
			return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
		if isinstance(value, datetime.time):
			return value.strftime("%H:%M:%S")
		return datetime.time.fromisoformat(str(value)).strftime("%H:%M:%S")
	return cstr(value)


def _view(doctype: str, values, record: dict) -> dict:
	"""The fields that seed ``record`` declares, read from ``values`` (a Document or a seed
	record) and normalized. For child tables only the keys used by the seed rows are compared,
	in row order."""
	meta = frappe.get_meta(doctype)
	view: dict = {}
	ignored = _NOT_FIELDS + _INSTALL_METADATA.get(doctype, ())
	for key, seed_value in record.items():
		if key in ignored:
			continue
		df = meta.get_field(key)
		value = values.get(key)
		if isinstance(seed_value, list):
			child_meta = frappe.get_meta(df.options)
			row_keys = sorted({k for row in seed_value for k in row})
			view[key] = [
				tuple(
					(k, _normalize(getattr(child_meta.get_field(k), "fieldtype", None), row.get(k)))
					for k in row_keys
				)
				for row in (value or [])
			]
		else:
			view[key] = _normalize(df.fieldtype if df else None, value)
	return view


def reset_records() -> list[dict]:
	"""Seed records managed by :func:`reset_demo` (skips ``AI Settings`` and its pepper)."""
	return [r for r in seed_records() if r["doctype"] != AI_SETTINGS]


def _record_name(record: dict) -> str:
	if record["doctype"] == "Custom Field" and "name" not in record:
		return f"{record['dt']}-{record['fieldname']}"
	return record["name"]


def _key(record: dict) -> str:
	return f"{record['doctype']}/{_record_name(record)}"


def _load(record: dict):
	doctype = record["doctype"]
	if frappe.get_meta(doctype).issingle:
		return frappe.get_doc(doctype, doctype)
	name = _record_name(record)
	if not frappe.db.exists(doctype, name):
		return None
	return frappe.get_doc(doctype, name)


def expected_state() -> dict[str, dict]:
	"""The seed-declared field values of every reset-managed seed record, keyed ``"<doctype>/<name>"``."""
	return {_key(r): _view(r["doctype"], r, r) for r in reset_records()}


def fixture_state() -> dict[str, dict | None]:
	"""The current values of the seed-declared fields of every reset-managed seed record (None if missing)."""
	state: dict[str, dict | None] = {}
	for record in reset_records():
		doc = _load(record)
		state[_key(record)] = None if doc is None else _view(record["doctype"], doc, record)
	return state


def assert_demo_site() -> None:
	"""Refuse (PermissionError) unless this site's config marks it as a demo site AND lists its own
	site name (docs/08: "assert site marker `demo` and allowlisted site name before cleanup")::

		"ai_call_center_site_marker": "demo",
		"ai_call_center_reset_allowed_sites": ["<this site's name>"]
	"""
	conf = frappe.local.conf
	site = frappe.local.site
	if conf.get(DEMO_MARKER_KEY) != DEMO_MARKER_VALUE:
		frappe.throw(
			f"Demo reset refused on site {site!r}: site config {DEMO_MARKER_KEY!r} "
			f"is not {DEMO_MARKER_VALUE!r}.",
			frappe.PermissionError,
		)
	allowed = conf.get(DEMO_RESET_SITES_KEY)
	if not isinstance(allowed, list) or site not in allowed:
		frappe.throw(
			f"Demo reset refused on site {site!r}: the site name is not listed in site config "
			f"{DEMO_RESET_SITES_KEY!r}.",
			frappe.PermissionError,
		)


def reset_demo() -> dict[str, list[str]]:
	"""Restore the seed set to its committed values on an opted-in demo site.

	``bench --site <site> execute ai_call_center.seeding.reset_demo``. Refuses first (see
	:func:`assert_demo_site`). Then, after :func:`ensure_holiday_list`, for each seed record in
	seed order: a missing record is inserted as :func:`seed` would insert it; an existing record
	whose seed-declared fields differ from the seed is updated to the seed values (child tables the
	seed declares are replaced by the seed rows), saved, and reloaded to verify it now matches the
	seed; a record that already matches is not saved. Fields the seed does not declare are not
	changed (Role Profiles assigned to seeded users are not cleared). A ``Role``'s ``is_custom`` is
	install metadata (Frappe auto-creates roles named in DocPerms with ``is_custom=0`` before
	:func:`seed` runs) and is not compared. No document is deleted.

	Saving a changed seed record runs the normal framework hooks (``Version`` rows; Frappe's
	``User`` -> ``Contact`` sync, which can save or create a Contact matched by e-mail, even
	outside the seed set; ERPNext's ``Customer`` primary-contact sync, which can set
	``is_primary_contact`` on whichever ``Contact`` a restored demo ``Customer`` names as primary,
	even a non-seed one) and this app's own document hooks: restoring an identifying field of a
	seeded ``Contact`` ends the verification of caller sessions bound to that Contact (the session
	itself stays usable unverified) and appends one ``AI Action Log`` row per affected session,
	writing nothing if no such session exists (``profile.py``); restoring a seeded ``User`` whose
	role set or ``user_type`` changes, or that goes from enabled to disabled, or a seeded ``Role``
	whose ``desk_access`` changes (for that role's holders), schedules after commit the revocation
	of the affected users' sessions and API key/secret and appends ``AI Action Log`` rows
	(``staff_sessions.py``) - so an API key (e.g. for a service user such as
	``ai-trusted-runtime@example.test`` or ``ai-receptionist@example.test``) must be reissued only
	when it was revoked this way (e.g. its roles or ``user_type`` were restored); restoring other
	fields (e.g. a name) revokes nothing and writes no audit row. ``reset_demo`` itself writes no
	``AI Action Log`` / ``AI Operation`` rows and does not touch ``AI Settings`` or its
	``pepper_secret``. It is not atomic (a ``Custom Field`` change commits earlier writes on
	MariaDB) and is safe to re-run; on failure in :func:`ensure_holiday_list` or while processing
	a record it prints a diagnostic line before re-raising, whereas a failure at the final commit
	propagates without it (the diagnostic line is not covered by a test).

	Returns ``{"inserted": [...], "restored": [...]}`` with ``"<doctype>/<name>"`` keys, plus
	``"not_restored"`` (omitted when empty) for records whose seed-declared fields still differ
	after the save (with the text ``"role profile assigned"``, i.e. ``"<key>: role profile assigned"``,
	when the ``User`` still differs and has a Role Profile assigned (with the current seed this
	happens when the profile's roles differ from the seed roles), or
	``"<key>: overridden on save"``); a profile with the same role set leaves the user matching
	and unreported. A record listed under ``not_restored`` was still saved (its other seed fields
	were written, hooks ran, and its ``modified`` stamp and ``Version`` row change on each run). A
	second run on an unchanged site with no ``not_restored`` records returns two empty lists.
	"""
	assert_demo_site()
	result: dict[str, list[str]] = {"inserted": [], "restored": []}
	current_record = f"Holiday List/{HOLIDAY_LIST}"
	saved = frappe.flags.mute_emails
	frappe.flags.mute_emails = True
	try:
		ensure_holiday_list()
		for record in reset_records():
			key = _key(record)
			current_record = key
			doc = _load(record)
			if doc is None:
				_insert_if_missing(record)
				result["inserted"].append(key)
				continue
			expected = _view(record["doctype"], record, record)
			if _view(record["doctype"], doc, record) == expected:
				continue
			# Deep copy: Document.update() passes the seed's child-row dicts to _init_child(), which
			# writes "doctype" into each of them. Handing over `record`'s own rows would add a "doctype"
			# key to them, so the view below (keyed by the seed rows' keys) would never equal `expected`
			# for any record that declares a child table (User, Contact, Appointment Booking Settings).
			doc.update(copy.deepcopy({k: v for k, v in record.items() if k not in _NOT_FIELDS}))
			doc.flags.ignore_links = True
			doc.save(ignore_permissions=True)
			reloaded = _load(record)
			if reloaded is not None and _view(record["doctype"], reloaded, record) == expected:
				result["restored"].append(key)
			else:
				has_role_profile = (
					record["doctype"] == "User"
					and reloaded is not None
					and bool(reloaded.get("role_profile_name") or reloaded.get("role_profiles"))
				)
				reason = "role profile assigned" if has_role_profile else "overridden on save"
				result.setdefault("not_restored", []).append(f"{key}: {reason}")
	except Exception:
		not_restored = f", not_restored={result['not_restored']}" if "not_restored" in result else ""
		print(
			f"reset_demo failed at {current_record} "
			f"(already inserted={result['inserted']}, restored={result['restored']}{not_restored}); "
			"earlier changes may already be committed - fix the cause and re-run reset_demo."
		)
		raise
	finally:
		frappe.flags.mute_emails = saved
	frappe.db.commit()
	return result
