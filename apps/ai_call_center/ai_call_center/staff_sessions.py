"""Staff session revocation on authorization change (SEC-02d, OC-11, OC-15; docs/12 §1.7).

When a user's authorization changes, every active Frappe session of that user is cleared with the
native ``frappe.sessions.clear_sessions(user, force=True)`` and the user's API key/secret is cleared
(an administrator reissues it). One ``AI Action Log`` row records each revocation.

Triggers (``doc_events`` in hooks.py, plus two wrapped bulk methods):

* ``User`` on_update (role set changed, user disabled, ``user_type`` changed) and on_trash.
* ``Has Role`` after_insert / on_update / on_trash of a ``User`` row (direct child writes, e.g. v1
  ``DELETE /api/resource/Has Role/<name>``, that never run a ``User`` save).
* ``User Permission`` after_insert / on_update / on_trash.
* ``Role``: holders captured in ``before_validate`` (``Role.validate`` raw-deletes the ``Has Role``
  rows of a disabled role BEFORE any ``validate`` doc-event hook runs) and revoked in on_update;
  ``desk_access`` changed -> holders revoked in on_update.
* ``User Type`` on_update with a changed definition -> users of that type.
* ``clear_user_permissions`` / ``add_user_permissions`` (``override_whitelisted_methods``): they
  write with raw ``frappe.db.delete`` (no document events); the wrappers delegate unchanged and
  then revoke the affected user if that user's permission rows changed.

Hooks only *schedule* the revocation with ``frappe.db.after_commit``: ``delete_session`` commits on
every call, so running it inside the triggering save would commit that transaction early. A
rolled-back save therefore revokes nothing. Nothing here ever raises into the triggering operation;
a failure is logged with exception type and stack frames only.

Fail closed (PR #49 review): the revocation is recorded durably, IN the triggering transaction (a ``DefaultValue``
row of the user, :data:`PENDING_KEY`), and removed only in the commit that also writes the success audit row. If the
after-commit callback fails (an exception, a clear that made no progress, an audit insert failure, a crash after the
COMMIT), the row stays. While it exists the user has no usable credential: :func:`enforce_pending` (first
``auth_hooks`` entry) turns every authenticated request of that user into a Guest request, and an approval bound to the
user's session is not alive (``management.approver_session_alive``). The every-minute :func:`retry_pending` sweep
repeats the revocation until it completes.

Re-cache race: an in-flight request of a revoked user can write its session back into the Redis
session cache (``Session.update`` after the response), and Frappe resumes a session from Redis
before the database. :func:`before_request` therefore drops a cookie session whose ``sid`` no
longer exists in ``tabSessions`` and resumes the request natively as an expired session (Guest).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import frappe
from frappe.cache_manager import clear_user_cache
from frappe.core.doctype.user_permission import user_permission as native_user_permission
from frappe.model import no_value_fields, table_fields
from frappe.sessions import clear_sessions
from frappe.utils import add_to_date, now_datetime

from ai_call_center import boundary
from ai_call_center.ai_principal_guard import is_user_role_row
from ai_call_center.session_ids import stored_sid

ACTION = "staff_session_revocation"
RESULT_CODE = "credentials_revoked"
# Reason codes recorded on the AI Action Log row (docs/12 §1.7).
ROLE_CHANGED = "role_changed"
USER_DISABLED = "user_disabled"
USER_TYPE_CHANGED = "user_type_changed"
USER_DELETED = "user_deleted"
USER_PERMISSION_CHANGED = "user_permission_changed"
ROLE_DISABLED = "role_disabled"
ROLE_DESK_ACCESS_CHANGED = "role_desk_access_changed"
BULK_USER_PERMISSION_CHANGE = "bulk_user_permission_change"

# frappe.sessions.get_sessions_to_clear returns at most 100 sids per call (v16.56.0 sessions.py:76).
MAX_CLEAR_ROUNDS = 100
_PENDING = "ai_staff_session_revocations"
# Durable marker of an incomplete revocation: tabDefaultValue (parent = user, defkey = this key, defvalue = JSON of the
# reasons, actor and correlation ID). Written in the triggering transaction, removed in the revocation's own commit.
PENDING_KEY = "ai_staff_session_revocation_pending"
# The sweep leaves a marker alone this long, so it never races the after-commit callback of the same change.
RETRY_AFTER_SECONDS = 60


def _logger() -> Any:
	return frappe.logger("ai_call_center.staff_sessions", allow_site=True)


def _log_failure(context: str, exc: BaseException) -> None:
	"""Exception type and stack frames only: no message (it may quote values), no sid, key or secret."""
	try:
		_logger().error(f"{context} failed\n{boundary.sanitized_traceback(exc)}")
	except Exception:
		pass


# --- revocation -----------------------------------------------------------------------------------


def _clear_all_sessions(user: str) -> int:
	"""Native ``clear_sessions(user, force=True)`` until no session is left (100 per call)."""
	revoked = 0
	for _ in range(MAX_CLEAR_ROUNDS):
		remaining = frappe.db.count("Sessions", {"user": user})
		if not remaining:
			break
		clear_sessions(user=user, force=True)  # deletes + commits each sid, drops it from Redis
		left = frappe.db.count("Sessions", {"user": user})
		revoked += max(remaining - left, 0)
		if left >= remaining:
			break  # no progress (e.g. read-only mode): never loop
	return revoked


def _revoke_oauth_tokens(user: str) -> int:
	"""Revoke the user's OAuth grants (council 2026-12-07, O-L4): active bearer tokens are set ``Revoked`` (the rows are
	kept, so the revocation is auditable; they authenticate the Nod MCP path, which ``clear_sessions`` does not reach),
	and the user's valid authorization codes are set ``Invalid`` so they cannot be exchanged. Returns the number of
	bearer tokens revoked (counted with the sessions as ``sessions_revoked``)."""
	bearer_tokens = frappe.get_all(
		"OAuth Bearer Token", filters={"user": user, "status": "Active"}, pluck="name"
	)
	for name in bearer_tokens:
		frappe.db.set_value("OAuth Bearer Token", name, "status", "Revoked")
	codes = frappe.get_all(
		"OAuth Authorization Code", filters={"user": user, "validity": "Valid"}, pluck="name"
	)
	for name in codes:
		frappe.db.set_value("OAuth Authorization Code", name, "validity", "Invalid")
	return len(bearer_tokens)


def _revoke_api_key(user: str) -> bool:
	"""Clear the user's API key and delete the encrypted API secret; an administrator reissues them."""
	has_key = bool(frappe.db.get_value("User", user, "api_key"))
	auth = {"doctype": "User", "name": user, "fieldname": "api_secret"}
	has_secret = bool(frappe.db.exists("__Auth", auth))
	if has_key:
		frappe.db.set_value("User", user, "api_key", None, update_modified=False)
	if has_secret:
		frappe.db.delete("__Auth", auth)
	if has_key or has_secret:
		frappe.clear_document_cache("User", user)
	return has_key or has_secret


def revoke_user_sessions(
	user: str,
	*,
	reason: str,
	actor: str | None = None,
	correlation_id: str | None = None,
	recovered: bool = False,
) -> None:
	"""Clear the user's sessions and API key now, audit it, and COMMIT (OC-11).

	Commits: native ``delete_session`` commits per session. Never call this inside a document hook
	or any other transaction that must stay open; use :func:`schedule_revocation`.

	Fails closed: every step is attempted, and the pending marker (:data:`PENDING_KEY`) is removed, in the commit that
	writes the success row, only when no step failed and no session of the user is left. Otherwise this raises and the
	marker stays. ``recovered`` marks a retry by :func:`retry_pending` (the first attempt's counts are not known then).
	"""
	if not user or user == "Guest":
		return
	if frappe.flags.read_only:  # delete_session is a no-op in read-only mode (sessions.py:85)
		_logger().warning({"event": "staff_session_revocation_skipped", "reason": "read_only"})
		return
	marker = _read_marker(user)
	errors: list[BaseException] = []

	def attempt(step: Callable[[], Any], default: Any) -> Any:
		try:
			return step()
		except Exception as exc:
			errors.append(exc)
			return default

	sessions = attempt(lambda: _clear_all_sessions(user), 0) + attempt(lambda: _revoke_oauth_tokens(user), 0)
	api_key = attempt(lambda: _revoke_api_key(user), False)
	# Effective roles / permissions are cached per user in Redis and a native ``Has Role`` child write
	# never clears them: evict them whatever happened to the sessions or the key.
	attempt(lambda: clear_user_cache(user), None)
	if errors:
		try:
			frappe.db.commit()  # keep the steps that did complete
		except Exception:
			pass
		raise errors[0]
	if frappe.db.count("Sessions", {"user": user}):
		raise RuntimeError("sessions_remain")  # a clear that made no progress is not a revocation
	if sessions or api_key or frappe.db.exists("User", user):  # else a deleted user holding no credential
		details: dict[str, Any] = {
			"sessions_revoked": sessions,
			"api_key_revoked": api_key,
			"reasons": reason.split(","),
		}
		if recovered:
			details["recovered"] = True
		boundary.log_action(
			action=ACTION,
			actor=actor or getattr(frappe.session, "user", None) or "Guest",
			result_code=RESULT_CODE,
			outcome="success",
			reason=reason,
			target_doctype="User",
			target_name=user[:140],
			correlation_id=correlation_id,
			details=details,
		)
	_clear_marker(user, marker)
	frappe.db.commit()


# --- durable pending marker (fail closed) -----------------------------------------------------------


def _read_marker(user: str) -> str | None:
	rows = frappe.db.sql(
		"SELECT `defvalue` FROM `tabDefaultValue` WHERE `parent` = %s AND `defkey` = %s LIMIT 1",
		(user, PENDING_KEY),
	)
	return (rows[0][0] or "{}") if rows else None


def _write_marker(user: str, entry: dict[str, Any]) -> None:
	"""In the CURRENT (triggering) transaction: it commits with the authorization change and rolls back with it."""
	frappe.defaults.set_default(PENDING_KEY, json.dumps(entry, sort_keys=True), user, "User")


def _clear_marker(user: str, marker: str | None) -> None:
	"""Remove the marker this revocation started from (a marker re-written meanwhile by a newer change stays)."""
	if marker is not None:
		frappe.defaults.clear_default(key=PENDING_KEY, value=marker, parent=user)


def has_pending_revocation(user: str | None) -> bool:
	"""Whether ``user`` has an authorization change whose credential revocation has not completed."""
	if not user or user == "Guest":
		return False
	return _read_marker(user) is not None


def enforce_pending() -> None:
	"""First ``auth_hooks`` entry (after Frappe authenticated the request by cookie, API key or OAuth token): a user with
	an incomplete revocation has no usable credential, so the request continues as Guest (an expired session for a
	cookie). A failed lookup raises, so the request is refused rather than passed."""
	if not has_pending_revocation(frappe.session.user):
		return
	# A cookie session is resumed with its real session ID; API-key and OAuth authentication call
	# ``frappe.set_user``, which sets ``frappe.session.sid`` to the user name (``frappe/__init__.py:381-391``,
	# ``frappe/auth.py:694, 748-749``). Read it before the user is replaced. ``login_manager.resume`` is true
	# for every non-login request, so it cannot tell the two apart (an API-key caller must stay
	# ``unauthenticated``, docs/12 §1.2 step 3; only a presented login session is ``session_expired``).
	user = frappe.session.user
	sid = str(frappe.session.get("sid") or "")
	cookie_session = bool(sid) and sid not in ("Guest", user)
	form_dict = frappe.local.form_dict
	frappe.set_user("Guest")  # resets the form dict, so restore the request's own parameters
	frappe.local.form_dict = form_dict
	login_manager = getattr(frappe.local, "login_manager", None)
	if cookie_session and login_manager is not None and getattr(login_manager, "resume", False):
		frappe.local.response["session_expired"] = 1


def retry_pending() -> int:
	"""``scheduler_events`` cron ``* * * * *``: repeat every revocation whose marker is older than
	:data:`RETRY_AFTER_SECONDS`. Returns the number completed. Never raises."""
	done = 0
	try:
		threshold = add_to_date(now_datetime(), seconds=-RETRY_AFTER_SECONDS)
		rows = frappe.db.sql(
			"SELECT `parent`, `defvalue` FROM `tabDefaultValue` WHERE `defkey` = %s AND `creation` < %s",
			(PENDING_KEY, threshold),
		)
	except Exception as exc:
		_log_failure("staff session revocation sweep", exc)
		return 0
	for user, value in rows:
		try:
			entry = json.loads(value or "{}")
			revoke_user_sessions(
				user,
				reason=",".join(entry.get("reasons") or ["unknown"]),
				actor=entry.get("actor"),
				correlation_id=entry.get("correlation_id"),
				recovered=True,
			)
			done += 1
		except Exception as exc:
			_log_failure("staff session revocation retry", exc)
			try:
				frappe.db.rollback()
			except Exception:
				pass
	return done


# --- after-commit scheduling ------------------------------------------------------------------------


def schedule_revocation(user: str | None, reason: str) -> None:
	"""Revoke ``user`` after the current transaction commits (nothing if it rolls back).

	One revocation per user per transaction; its reasons are merged. Never raises.
	"""
	try:
		if not user or not isinstance(user, str) or user == "Guest":
			return
		db = frappe.db
		state = getattr(frappe.local, _PENDING, None)
		if state is None or state[0] is not db:
			state = (db, {})
			setattr(frappe.local, _PENDING, state)
			db.after_commit.add(_run_pending)
			db.after_rollback.add(_drop_pending)
		entry = state[1].get(user)
		if entry is None:
			entry = state[1][user] = {
				"reasons": [],
				"actor": getattr(frappe.session, "user", None) or "Guest",
				"correlation_id": boundary._correlation_id(),
			}
		if reason not in entry["reasons"]:
			entry["reasons"].append(reason)
		# Durable, in this transaction: it survives a failed or lost after-commit callback.
		_write_marker(user, entry)
	except Exception as exc:
		_log_failure("staff session revocation scheduling", exc)


def _drop_pending() -> None:
	setattr(frappe.local, _PENDING, None)


def _run_pending() -> None:
	"""after_commit callback: the triggering change is committed. Never raises out of commit()."""
	state = getattr(frappe.local, _PENDING, None)
	setattr(frappe.local, _PENDING, None)
	if not state:
		return
	for user, entry in state[1].items():
		try:
			revoke_user_sessions(
				user,
				reason=",".join(entry["reasons"]),
				actor=entry["actor"],
				correlation_id=entry["correlation_id"],
			)
		except Exception as exc:
			# No rollback here: it would also drop other after-commit callbacks (e.g. native
			# enqueue_after_commit jobs) still queued behind this one.
			_log_failure("staff session revocation", exc)


# --- doc_events -------------------------------------------------------------------------------------


def _before(doc: Any) -> Any:
	getter = getattr(doc, "get_doc_before_save", None)
	return getter() if callable(getter) else None


def _fingerprint(doc: Any) -> dict[str, Any]:
	"""Field values (child tables included) without names/timestamps: did the definition change?"""
	values: dict[str, Any] = {}
	for df in frappe.get_meta(doc.doctype).fields:
		if df.fieldtype in table_fields:
			values[df.fieldname] = [_fingerprint(row) for row in doc.get(df.fieldname) or []]
		elif df.fieldtype not in no_value_fields:
			value = doc.get(df.fieldname)
			values[df.fieldname] = "" if value is None else str(value)
	return values


def _guarded(handler: Callable[[Any, str | None], None]) -> Callable[..., None]:
	def run(doc: Any, method: str | None = None, *args: Any, **kwargs: Any) -> None:
		try:
			handler(doc, method)
		except Exception as exc:
			_log_failure(f"staff session hook {handler.__name__}", exc)

	run.__name__ = handler.__name__
	run.__doc__ = handler.__doc__
	return run


def _user_change(doc: Any, method: str | None) -> None:
	"""``User`` on_update / on_trash."""
	if method == "on_trash":
		schedule_revocation(doc.get("name"), USER_DELETED)
		return
	before = _before(doc)
	if before is None:
		return  # a new user has no session to revoke
	reasons = []
	if {r.role for r in before.get("roles") or []} != {r.role for r in doc.get("roles") or []}:
		reasons.append(ROLE_CHANGED)
	if before.get("enabled") and not doc.get("enabled"):
		reasons.append(USER_DISABLED)
	if (before.get("user_type") or "") != (doc.get("user_type") or ""):
		reasons.append(USER_TYPE_CHANGED)
	for reason in reasons:
		schedule_revocation(doc.name, reason)


def _has_role_change(doc: Any, method: str | None) -> None:
	"""``Has Role`` after_insert / on_update / on_trash of a ``User`` row (direct child writes). The
	BEFORE image is inspected first: a row moved out of ``User`` or to another parent revokes the user
	it left as well as the one it joined."""
	before = _before(doc) if method == "on_update" else None
	if before is not None and all(before.get(f) == doc.get(f) for f in ("parenttype", "parent", "role")):
		return
	users = []
	for source in (before, doc):
		if source is not None and is_user_role_row(source) and source.get("parent"):
			if source.get("parent") not in users:
				users.append(source.get("parent"))
	for user in users:
		schedule_revocation(user, ROLE_CHANGED)


def _user_permission_change(doc: Any, method: str | None) -> None:
	"""``User Permission`` after_insert / on_update / on_trash."""
	if method == "on_update":
		before = _before(doc)
		if before is not None:
			if _fingerprint(before) == _fingerprint(doc):
				return
			schedule_revocation(before.get("user"), USER_PERMISSION_CHANGED)
	schedule_revocation(doc.get("user"), USER_PERMISSION_CHANGED)


def _holders(role: str) -> list[str]:
	return frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent")


def _role_change(doc: Any, method: str | None) -> None:
	"""``Role`` before_validate (capture holders of a role being disabled) / on_update (revoke)."""
	if method == "before_validate":
		if doc.get("disabled") and not doc.is_new():
			doc.flags.ai_disabled_role_holders = _holders(doc.name)
		return
	if method != "on_update":
		return
	flags = getattr(doc, "flags", None)
	if flags:
		for user in flags.pop("ai_disabled_role_holders", None) or []:
			schedule_revocation(user, ROLE_DISABLED)
	before = _before(doc)
	if before is not None and bool(before.get("desk_access")) != bool(doc.get("desk_access")):
		for user in _holders(doc.name):
			schedule_revocation(user, ROLE_DESK_ACCESS_CHANGED)


def _user_type_change(doc: Any, method: str | None) -> None:
	"""``User Type`` on_update: a changed definition revokes every user of that type."""
	before = _before(doc)
	if before is None or _fingerprint(before) == _fingerprint(doc):
		return
	for user in frappe.get_all("User", filters={"user_type": doc.name}, pluck="name"):
		schedule_revocation(user, USER_TYPE_CHANGED)


on_user_change = _guarded(_user_change)
on_has_role_change = _guarded(_has_role_change)
on_user_permission_change = _guarded(_user_permission_change)
on_role_change = _guarded(_role_change)
on_user_type_change = _guarded(_user_type_change)


# --- bulk User Permission methods (override_whitelisted_methods) -------------------------------------


def _permission_rows(user: str) -> list[tuple[Any, ...]]:
	fields = ["name", "allow", "for_value", "applicable_for", "apply_to_all_doctypes", "is_default"]
	rows = frappe.get_all("User Permission", filters={"user": user}, fields=fields, order_by="name asc")
	return [tuple(row.values()) for row in rows]


def _wrap(name: str, original: Callable[..., Any], target_user: Callable[[dict[str, Any]], Any]):
	"""Whitelist ``name``: delegate unchanged to ``original`` (same arguments, HTTP verbs, result,
	errors), then revoke the affected user if that user's ``User Permission`` rows changed."""

	def wrapper(**kwargs: Any) -> Any:
		user, before = None, None
		try:
			user = target_user(kwargs)
			if isinstance(user, str) and user:
				before = _permission_rows(user)
		except Exception as exc:
			_log_failure(f"{name} snapshot", exc)
		result = frappe.call(original, **kwargs)
		try:
			if isinstance(user, str) and user and (before is None or _permission_rows(user) != before):
				schedule_revocation(user, BULK_USER_PERMISSION_CHANGE)
		except Exception as exc:
			_log_failure(f"{name} revocation", exc)
		return result

	wrapper.__name__ = wrapper.__qualname__ = name
	wrapper.__doc__ = original.__doc__
	methods = frappe.allowed_http_methods_for_whitelisted_func.get(original)
	return frappe.whitelist(methods=list(methods) if methods else None)(wrapper)


def _add_target(kwargs: dict[str, Any]) -> Any:
	data = kwargs.get("data")
	if isinstance(data, str):
		data = json.loads(data)
	return data.get("user") if isinstance(data, dict) else None


clear_user_permissions = _wrap(
	"clear_user_permissions", native_user_permission.clear_user_permissions, lambda kw: kw.get("user")
)
add_user_permissions = _wrap("add_user_permissions", native_user_permission.add_user_permissions, _add_target)

# Native dotted path -> wrapper (hooks.py `override_whitelisted_methods` lists exactly these).
WRAPPED = {
	"frappe.core.doctype.user_permission.user_permission.clear_user_permissions": (
		"ai_call_center.staff_sessions.clear_user_permissions"
	),
	"frappe.core.doctype.user_permission.user_permission.add_user_permissions": (
		"ai_call_center.staff_sessions.add_user_permissions"
	),
}


# --- per-request check (before_request) ------------------------------------------------------------


def before_request() -> None:
	"""Reject a cookie session whose ``sid`` was revoked but re-cached in Redis. Never raises."""
	try:
		_drop_revoked_session()
	except Exception as exc:
		_log_failure("revoked session check", exc)


def _drop_revoked_session() -> None:
	if getattr(frappe.local, "request", None) is None:
		return
	# Not skipped for a request carrying an ``Authorization`` header: Frappe keeps the cookie user when
	# that header does not authenticate (``auth.py`` validate_auth), so a bogus header must not let a
	# revoked, re-cached ``sid`` through; a VALID key / OAuth header still authenticates after the drop.
	login_manager = getattr(frappe.local, "login_manager", None)
	if login_manager is None or not getattr(login_manager, "resume", False):
		return  # no HTTPRequest (OPTIONS) or a login request (a new session)
	session = getattr(frappe.local, "session", None) or {}
	sid, user = session.get("sid"), session.get("user")
	if not sid or sid == "Guest" or not user or user == "Guest":
		return
	stored = stored_sid(sid)  # the form Frappe stores: raw (v16.56.0) or sha256 (v16.65.0, I6)
	if frappe.db.sql("SELECT 1 FROM `tabSessions` WHERE `sid` = %s LIMIT 1", (stored,)):
		return  # the common case: one indexed lookup (KEY `sid`)
	# Revoked: drop the cached copy and resume natively, i.e. cache miss -> database miss ->
	# `session_expired` -> Guest (frappe.sessions.Session.get_session_record), cookies cleared.
	frappe.cache.hdel("session", stored)
	frappe.local.form_dict["sid"] = sid  # Session() reads (and pops) it before the cookie
	from frappe.auth import LoginManager

	frappe.local.login_manager = LoginManager()
	frappe.local.response["session_expired"] = 1
