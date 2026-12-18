"""Flow daemon cutover helpers (S1-14): rewrite the persisted callback of pre-cutover sessions, with backup and revert.

Why this module exists. Before the cutover the daemon ran locally and each session meta file stored the loopback
callback (``http://127.0.0.1:8000/api/method/frappe.flow.daemon.callback.callback``). After the cutover the daemon
runs in the ``flow-server`` service and its callback allowlist is one host, taken from ``flow_server_url``
(``backend:8000``). Upstream refuses a stored session whose callback is not on that allowlist, and no supported API
rewrites a stored callback. So the only way to keep those sessions resumable is to rewrite exactly one JSON key per
meta file, under upstream's own lock, with a backup taken first and a revert path.

Nothing upstream is patched. Every function here is reached only through
``bench --site <site> execute ai_call_center.flow_cutover.<fn> --kwargs '<python dict literal>'``. ``bench execute``
evaluates ``--kwargs`` as a Python expression, so pass ``True``/``False``/``None``, not JSON ``true``/``false``/``null``.
``bench execute`` prints the returned dict as one JSON line.

Every function returns a JSON-safe dict. Returned values never contain a callback token, a header value or any other
meta field: only sids, ``host[:port]`` strings, counts and paths relative to the site directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkstemp
from urllib.parse import urlsplit

import frappe
from frappe.flow.daemon import lifecycle
from frappe.flow.daemon.client import DaemonClient, DaemonDown, DaemonError
from frappe.utils.synchronization import filelock

from ai_call_center import flow_pilot, nod_mcp

# The exact upstream route the daemon calls back. Asserted against lifecycle.callback_url() before any change.
CALLBACK_PATH = "/api/method/frappe.flow.daemon.callback.callback"
DEFAULT_TARGET_BASE = "http://backend:8000"  # the documented flow_server_url (deploy/README.md section 14)
BACKUP_PREFIX = "flow-callback-migration-"
LOOPBACK = {"127.0.0.1", "localhost"}
LOCK_TIMEOUT_SECONDS = 30
LIST_LIMIT = 20
_META_SUFFIX = ".meta.json"
_SID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


# --- paths and small helpers ----------------------------------------------------------------------------------------


def _data_dir() -> Path:
	return Path(lifecycle.site_data_dir())


def _site_dir() -> Path:
	# <site>/private/flow -> <site>
	return _data_dir().parent.parent


def _sessions_dir() -> Path:
	return _data_dir() / "sessions"


def _backups_dir() -> Path:
	# <site>/private/backups
	return _data_dir().parent / "backups"


def _rel(path: Path) -> str:
	return path.relative_to(_site_dir()).as_posix()


def _host(url: object) -> str:
	return urlsplit(url).netloc if isinstance(url, str) else ""


def _sha(data: bytes) -> str:
	return hashlib.sha256(data).hexdigest()


def _old_urls() -> set[str]:
	webserver_port = int(frappe.get_common_site_config().get("webserver_port") or 8000)
	ports = {8000, webserver_port}
	return {f"http://{host}:{port}{CALLBACK_PATH}" for host in LOOPBACK for port in ports}


def _atomic_write(path: Path, data: bytes) -> None:
	"""Upstream's write pattern: mkstemp in the same directory, chmod 0600, fsync, then os.replace."""
	fd, tmp = mkstemp(prefix=f".{path.name}.", dir=path.parent)
	try:
		os.chmod(tmp, 0o600)
		with os.fdopen(fd, "wb") as f:
			f.write(data)
			f.flush()
			os.fsync(f.fileno())
		os.replace(tmp, path)
	finally:
		if os.path.exists(tmp):
			os.unlink(tmp)


def _read_or_none(path: Path) -> bytes | None:
	try:
		return path.read_bytes()
	except FileNotFoundError:
		return None


def _meta_files() -> list[tuple[Path, str]]:
	"""Session meta files, scanned like upstream ``_iter_session_paths``: dot-entries skipped, no symlinks followed."""
	root = _sessions_dir()
	if not root.is_dir():
		return []
	found: list[tuple[Path, str]] = []
	with os.scandir(root) as top:
		projects = sorted(top, key=lambda entry: entry.name)
	for project in projects:
		if project.name.startswith(".") or not project.is_dir(follow_symlinks=False):
			continue
		with os.scandir(project.path) as children:
			for child in sorted(children, key=lambda entry: entry.name):
				if not (child.is_file(follow_symlinks=False) and child.name.endswith(_META_SUFFIX)):
					continue
				sid = child.name[: -len(_META_SUFFIX)]
				if _SID_RE.match(sid):
					found.append((Path(child.path), sid))
	return found


def _upstream_path_ok(url: str) -> bool:
	return urlsplit(url).path == CALLBACK_PATH


# --- migration -------------------------------------------------------------------------------------------------------


def _classify(path: Path, sid: str, target: str, old: set[str]) -> dict:
	"""One scanned file. ``raw`` and ``data`` are internal and never returned."""
	item: dict = {"path": path, "sid": sid, "kind": "unreadable", "raw": None, "data": None}
	try:
		raw = path.read_bytes()
		data = json.loads(raw)
	except (OSError, ValueError):
		return item
	if not isinstance(data, dict):
		return item
	item.update(raw=raw, data=data)
	url = data.get("callback_url")
	if url is None or url == "":
		item["kind"] = "no_callback"
	elif not isinstance(url, str):
		item["kind"] = "unreadable"
	elif url in old:
		item.update(kind="to_rewrite", old_host=_host(url))
	elif url == target:
		item["kind"] = "current"
	else:
		item.update(kind="other_host", host=_host(url))
	return item


def _report(items: list[dict], target: str) -> dict:
	"""The public, JSON-safe view of the scan."""
	to_rewrite, current, other, no_callback, unreadable = [], [], [], [], []
	for item in items:
		kind = item["kind"]
		if kind == "to_rewrite":
			to_rewrite.append(
				{
					"sid": item["sid"],
					"rel": _rel(item["path"]),
					"old_host": item["old_host"],
					"new_host": _host(target),
				}
			)
		elif kind == "current":
			current.append(item["sid"])
		elif kind == "other_host":
			other.append({"sid": item["sid"], "host": item["host"]})
		elif kind == "no_callback":
			no_callback.append(item["sid"])
		else:
			unreadable.append(_rel(item["path"]))
	return {
		"target_host": _host(target),
		"to_rewrite": to_rewrite,
		"current": current,
		"other_host": other,
		"no_callback": no_callback,
		"unreadable": unreadable,
	}


def _write_manifest(backup: Path, manifest: dict) -> Path:
	path = backup / "manifest.json"
	_atomic_write(path, json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"))
	return path


def _apply(items: list[dict], target: str, report: dict) -> dict:
	stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
	backups = _backups_dir()
	backup = backups / f"{BACKUP_PREFIX}{stamp}"
	plan = [item for item in items if item["kind"] == "to_rewrite"]
	created = datetime.now(UTC).isoformat(timespec="seconds")
	manifest = {
		"site": getattr(frappe.local, "site", "") or "",
		"created": created,
		"target_host": _host(target),
		"entries": [],
	}
	try:
		backups.mkdir(parents=True, exist_ok=True)
		backup.mkdir(mode=0o700)
		for item in plan:
			dest_dir = backup / "sessions" / item["path"].parent.name
			dest_dir.mkdir(parents=True, exist_ok=True)
			_atomic_write(dest_dir / item["path"].name, item["raw"])
			entry = {
				"rel": _rel(item["path"]),
				"old_host": item["old_host"],
				"new_host": _host(target),
				"sha256_before": _sha(item["raw"]),
				"sha256_after": None,
			}
			manifest["entries"].append(entry)
			item["entry"] = entry
		_write_manifest(backup, manifest)
	except OSError as exc:
		# Nothing in the session directory has been replaced yet.
		return {"status": "failed", "reason": type(exc).__name__, "backup": _rel(backup)}

	replaced = False
	done: list[dict] = []
	for item in plan:
		data = dict(item["data"])
		data["callback_url"] = target
		text = json.dumps(data)  # upstream's format: json.dump with default separators
		new_bytes = text.encode("utf-8")
		try:
			_atomic_write(item["path"], new_bytes)
		except OSError as exc:
			if not replaced:
				return {"status": "failed", "reason": type(exc).__name__, "backup": _rel(backup)}
			_write_manifest(backup, {**manifest, "entries": done})
			return {
				"status": "partial",
				"reason": type(exc).__name__,
				"rewritten": len(done),
				"sids": [Path(entry["rel"]).name[: -len(_META_SUFFIX)] for entry in done],
				"manifest": _rel(backup / "manifest.json"),
			}
		replaced = True
		item["entry"]["sha256_after"] = _sha(new_bytes)
		done.append(item["entry"])

	try:
		manifest_path = _write_manifest(backup, manifest)
	except OSError as exc:
		# Every file is rewritten and backed up, but the final manifest is not. The earlier manifest (sha256_after unset) still names the backups.
		return {
			"status": "partial",
			"reason": type(exc).__name__,
			"rewritten": len(done),
			"sids": [Path(entry["rel"]).name[: -len(_META_SUFFIX)] for entry in done],
			"manifest": _rel(backup / "manifest.json"),
		}
	return {
		"status": "applied",
		"counts": {
			"rewritten": len(done),
			"current": len(report["current"]),
			"other_host": len(report["other_host"]),
			"no_callback": len(report["no_callback"]),
			"unreadable": len(report["unreadable"]),
		},
		"sids": [item["sid"] for item in plan],
		"backup": _rel(backup),
		"manifest": _rel(manifest_path),
	}


def _inventory(base: str) -> dict:
	"""Read-only scan against ``base`` (``http://host:port``): which metas would be rewritten, which already point there.

	It takes no lock, checks neither the daemon nor the configured URL, and writes nothing. The pre-cutover dry run and
	the already-cut-over check need it while the daemon answers and before ``flow_server_url`` is set.
	"""
	target = f"{base.rstrip('/')}{CALLBACK_PATH}"
	if not _upstream_path_ok(target) or not urlsplit(target).hostname:
		return {"status": "refused", "reason": "bad_target"}
	old = _old_urls()
	items = [_classify(path, sid, target, old) for path, sid in _meta_files()]
	return {"status": "dry_run", **_report(items, target)}


def migrate(apply: bool = False, target_url: str | None = None) -> dict:
	"""Rewrite the callback of pre-cutover session metas to ``lifecycle.callback_url()``.

	``apply=False`` is the inventory (``_inventory``): it lists the metas to rewrite and the ones already current, for
	``target_url`` (default ``http://backend:8000``), and refuses nothing, because it writes nothing.
	``apply=True`` takes a byte-for-byte backup and a manifest first, then rewrites only exact loopback callbacks. It
	refuses a loopback ``flow_server_url`` and a running daemon. Running it again returns ``nothing_to_do``.
	"""
	if not apply:
		return _inventory(target_url or DEFAULT_TARGET_BASE)
	target = lifecycle.callback_url()
	if not _upstream_path_ok(target):
		return {"status": "upstream_changed"}
	if urlsplit(target).hostname in LOOPBACK:
		return {"status": "not_configured"}
	old = _old_urls()
	try:
		lock = filelock(lifecycle.LOCK, is_global=True, timeout=LOCK_TIMEOUT_SECONDS)
		lock.__enter__()
	except Exception as exc:
		return {"status": "lock_unavailable", "reason": type(exc).__name__}
	try:
		# The daemon caches sessions and would overwrite an edit on its next save_meta.
		if lifecycle.healthy():
			return {"status": "refused", "reason": "daemon_running"}
		items = [_classify(path, sid, target, old) for path, sid in _meta_files()]
		report = _report(items, target)
		if not report["to_rewrite"]:
			return {"status": "nothing_to_do", **report}
		return {**_apply(items, target, report), "target_host": report["target_host"]}
	finally:
		lock.__exit__(None, None, None)


# --- revert ----------------------------------------------------------------------------------------------------------


def _manifest_path_ok(path: Path) -> bool:
	backups = _backups_dir().resolve()
	return (
		path.name == "manifest.json"
		and path.parent.parent == backups
		and path.parent.name.startswith(BACKUP_PREFIX)
	)


def revert(manifest: str, apply: bool = False) -> dict:
	"""Restore the original bytes of the files listed in one migration manifest.

	A file whose bytes are the migrated ones is restored from its backup. A file already at its original bytes is
	``already_reverted``. Any other content (edited after the migration) is ``changed_since`` and is not touched.
	The default is a dry run.
	"""
	try:
		mpath = Path(manifest).resolve()
	except (OSError, RuntimeError, ValueError):
		return {"status": "refused", "reason": "bad_manifest_path"}
	if not _manifest_path_ok(mpath):
		return {"status": "refused", "reason": "outside_migration_backups"}
	backup = mpath.parent
	site_dir = _site_dir().resolve()
	sessions = _sessions_dir().resolve()
	try:
		lock = filelock(lifecycle.LOCK, is_global=True, timeout=LOCK_TIMEOUT_SECONDS)
		lock.__enter__()
	except Exception as exc:
		return {"status": "lock_unavailable", "reason": type(exc).__name__}
	try:
		if lifecycle.healthy():
			return {"status": "refused", "reason": "daemon_running"}
		try:
			doc = json.loads(mpath.read_bytes())
		except (OSError, ValueError):
			return {"status": "refused", "reason": "unreadable_manifest"}
		entries = doc.get("entries") if isinstance(doc, dict) else None
		if not isinstance(entries, list):
			return {"status": "refused", "reason": "unreadable_manifest"}

		plan: list[tuple[Path, bytes | None]] = []
		results: list[dict] = []
		for entry in entries:
			rel = entry.get("rel") if isinstance(entry, dict) else None
			if not isinstance(rel, str):
				results.append({"rel": None, "result": "refused"})
				continue
			path = (site_dir / rel).resolve()
			if not path.is_relative_to(sessions):
				results.append({"rel": rel, "result": "refused"})
				continue
			current = _read_or_none(path)
			current_sha = _sha(current) if current is not None else None
			if current_sha is not None and current_sha == entry.get("sha256_after"):
				original = _read_or_none(backup / "sessions" / path.parent.name / path.name)
				if original is None or _sha(original) != entry.get("sha256_before"):
					results.append({"rel": rel, "result": "backup_mismatch"})
					continue
				plan.append((path, original))
				results.append({"rel": rel, "result": "restored" if apply else "restore"})
			elif current_sha == entry.get("sha256_before"):
				results.append({"rel": rel, "result": "already_reverted"})
			else:
				results.append({"rel": rel, "result": "changed_since"})

		if not apply:
			return {"status": "dry_run", "entries": results}
		for path, original in plan:
			_atomic_write(path, original)
		return {"status": "reverted", "entries": results}
	finally:
		lock.__exit__(None, None, None)


# --- drain and verification ------------------------------------------------------------------------------------------


def activity() -> dict:
	"""Flow Run counts, daemon state and the pilot switch, for the cutover drain."""
	paused_rows = frappe.get_all("Flow Run", filters={"status": "Paused"}, pluck="name", limit=LIST_LIMIT)
	running_rows = frappe.get_all("Flow Run", filters={"status": "Running"}, pluck="name", limit=LIST_LIMIT)
	return {
		"running": frappe.db.count("Flow Run", {"status": "Running"}),
		"paused": frappe.db.count("Flow Run", {"status": "Paused"}),
		"daemon": "answering" if lifecycle.healthy() else "down",
		"pilot": nod_mcp.flag_enabled(flow_pilot.ENABLED_KEY),  # the strict parser: "0", "false", 0 and False are off
		"paused_runs": list(paused_rows),
		"running_runs": list(running_rows),  # names only, at most LIST_LIMIT; the drain prints them on a timeout
	}


def _load(client: DaemonClient, sid: str) -> tuple[str, str | None]:
	try:
		info = client.get_session(sid)
	except DaemonDown:
		return "down", None
	except DaemonError as exc:
		return ("missing" if exc.status == 404 else f"refused:{exc.status}"), None
	config = info.get("config") if isinstance(info, dict) else None
	host = _host(config.get("callback_url")) if isinstance(config, dict) else ""
	return "loaded", host or None


def _sync(sid: str) -> str:
	try:
		frappe.get_doc("Flow Session", sid).sync()
	except Exception as exc:
		return f"sync_error:{type(exc).__name__}"
	return "synced"


def verify_sessions(sids: list[str]) -> dict:
	"""Load each session through upstream's fence and run its native sync. No model call, so no spend.

	Returns ``{"status": "checked", "sessions": {sid: {"load", "callback_host", "sync"}}}``.
	"""
	try:
		client = DaemonClient.for_site()
	except DaemonError as exc:
		return {
			"status": "daemon_unavailable",
			"reason": type(exc).__name__,
			"sessions": {str(sid): {"load": "not_checked"} for sid in sids},
		}
	out: dict[str, dict] = {}
	with client:
		for sid in sids:
			if not (isinstance(sid, str) and _SID_RE.match(sid)):
				out[str(sid)] = {"load": "invalid_sid", "callback_host": None, "sync": "not_run"}
				continue
			load, host = _load(client, sid)
			out[sid] = {"load": load, "callback_host": host, "sync": _sync(sid)}
	return {"status": "checked", "sessions": out}
