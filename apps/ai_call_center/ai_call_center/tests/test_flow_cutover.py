"""Callback migration for pre-cutover Flow sessions (S1-14, flow_cutover.py).

Every test works in a temporary site directory. ``lifecycle.site_data_dir``, ``lifecycle.callback_url``,
``lifecycle.healthy``, the lock and the site config are patched, so no daemon runs, no socket is opened and no
model is called. The one test that loads a session goes through upstream's own ``SessionStore`` validator from
``flow_harness`` (installed on the CI bench through the hash-locked frappe-flow install, see tests/test_flow_install.py).
Tokens in these tests are placeholders that do not look like keys.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import frappe
from frappe.flow.daemon import lifecycle
from frappe.tests.utils import FrappeTestCase

from ai_call_center import flow_cutover, flow_pilot

TOKEN = "tok-placeholder"
PORT_8080_URL = f"http://localhost:8080{flow_cutover.CALLBACK_PATH}"
LOOPBACK_URL = f"http://127.0.0.1:8000{flow_cutover.CALLBACK_PATH}"
TARGET_URL = f"http://backend:8000{flow_cutover.CALLBACK_PATH}"
PROJECT = "p--x"


class _SiteCase(FrappeTestCase):
	"""A fake site: <tmp>/private/flow/sessions/p--x/<sid>.meta.json, with the daemon reported down."""

	def setUp(self) -> None:
		super().setUp()
		tmp = Path(tempfile.mkdtemp(prefix="flow-cutover-test-"))
		self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
		self.site = tmp
		self.data = tmp / "private" / "flow"
		self.sessions = self.data / "sessions" / PROJECT
		self.sessions.mkdir(parents=True)
		self.backups = tmp / "private" / "backups"
		self.healthy = MagicMock(name="healthy", return_value=False)
		self.lock = MagicMock(name="filelock")
		self.target = TARGET_URL
		self._patches = [
			patch.object(lifecycle, "site_data_dir", return_value=self.data),
			patch.object(lifecycle, "healthy", self.healthy),
			patch.object(lifecycle, "callback_url", side_effect=lambda: self.target),
			patch.object(flow_cutover, "filelock", self.lock),
			patch.object(frappe, "get_common_site_config", return_value={"webserver_port": 8080}),
		]
		for item in self._patches:
			item.start()
			self.addCleanup(item.stop)

	def write_meta(self, sid: str, body: dict | None = None, raw: bytes | None = None) -> Path:
		path = self.sessions / f"{sid}.meta.json"
		if raw is not None:
			path.write_bytes(raw)
		else:
			data = {"cwd": "/files", "approval_mode": "auto", "callback_token": TOKEN}
			if body is not None:
				data.update(body)
			path.write_text(json.dumps(data), encoding="utf-8")
		return path

	def backup_dirs(self) -> list[Path]:
		if not self.backups.is_dir():
			return []
		return sorted(p for p in self.backups.iterdir() if p.name.startswith(flow_cutover.BACKUP_PREFIX))


class TestMigrateSafety(_SiteCase):
	def test_no_arguments_writes_nothing(self) -> None:
		self.write_meta("S-old", {"callback_url": LOOPBACK_URL})
		before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.sessions.glob("*.json")}

		result = flow_cutover.migrate()

		self.assertEqual(result["status"], "dry_run")
		self.assertEqual([row["sid"] for row in result["to_rewrite"]], ["S-old"])
		after = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.sessions.glob("*.json")}
		self.assertEqual(before, after)
		self.assertEqual(self.backup_dirs(), [])

	def test_a_loopback_target_is_not_configured(self) -> None:
		self.target = LOOPBACK_URL
		self.write_meta("S-old", {"callback_url": LOOPBACK_URL})

		result = flow_cutover.migrate(apply=True)

		self.assertEqual(result, {"status": "not_configured"})
		self.assertEqual(self.backup_dirs(), [])

	def test_a_running_daemon_refuses_and_nothing_is_written(self) -> None:
		self.healthy.return_value = True
		path = self.write_meta("S-old", {"callback_url": LOOPBACK_URL})
		raw = path.read_bytes()

		result = flow_cutover.migrate(apply=True)

		self.assertEqual(result, {"status": "refused", "reason": "daemon_running"})
		self.assertEqual(path.read_bytes(), raw)
		self.assertEqual(self.backup_dirs(), [])

	def test_scan_and_write_run_under_the_daemon_lock(self) -> None:
		self.write_meta("S-old", {"callback_url": LOOPBACK_URL})

		flow_cutover.migrate(apply=True)

		self.lock.assert_called_once_with(lifecycle.LOCK, is_global=True, timeout=30)
		self.lock.return_value.__enter__.assert_called_once()
		self.lock.return_value.__exit__.assert_called_once()


class TestMigrateApply(_SiteCase):
	def test_only_exact_old_urls_are_rewritten_and_the_rest_stay_byte_identical(self) -> None:
		rewrite_loopback = self.write_meta("S-loop", {"callback_url": LOOPBACK_URL, "cwd": "/a"})
		rewrite_port = self.write_meta("S-port", {"callback_url": PORT_8080_URL, "cwd": "/b"})
		other = self.write_meta("S-other", {"callback_url": f"http://other-host:9000{flow_cutover.CALLBACK_PATH}"})
		unreadable = self.write_meta("S-bad", raw=b"{not json")
		no_callback = self.write_meta("S-none", {"callback_url": None})
		frozen = {p: p.read_bytes() for p in (other, unreadable, no_callback)}
		original_loop = json.loads(rewrite_loopback.read_bytes())

		result = flow_cutover.migrate(apply=True)

		self.assertEqual(result["status"], "applied")
		self.assertEqual(sorted(result["sids"]), ["S-loop", "S-port"])
		for path, raw in frozen.items():
			self.assertEqual(path.read_bytes(), raw)
		migrated = json.loads(rewrite_loopback.read_bytes())
		self.assertEqual(migrated["callback_url"], TARGET_URL)
		self.assertEqual({k: v for k, v in migrated.items() if k != "callback_url"}, {
			k: v for k, v in original_loop.items() if k != "callback_url"
		})
		self.assertEqual(json.loads(rewrite_port.read_bytes())["callback_url"], TARGET_URL)
		if os.name != "nt":
			self.assertEqual(rewrite_loopback.stat().st_mode & 0o777, 0o600)

	def test_backup_and_manifest_exist_and_their_hashes_match(self) -> None:
		import hashlib

		path = self.write_meta("S-old", {"callback_url": LOOPBACK_URL})
		original = path.read_bytes()

		result = flow_cutover.migrate(apply=True)

		backup_dirs = self.backup_dirs()
		self.assertEqual(len(backup_dirs), 1)
		backup = backup_dirs[0]
		if os.name != "nt":
			self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
		copied = backup / "sessions" / PROJECT / "S-old.meta.json"
		self.assertEqual(copied.read_bytes(), original)
		manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
		self.assertEqual(len(manifest["entries"]), 1)
		entry = manifest["entries"][0]
		self.assertEqual(entry["sha256_before"], hashlib.sha256(original).hexdigest())
		self.assertEqual(entry["sha256_after"], hashlib.sha256(path.read_bytes()).hexdigest())
		self.assertEqual(entry["old_host"], "127.0.0.1:8000")
		self.assertEqual(entry["new_host"], "backend:8000")
		self.assertEqual(result["backup"], backup.relative_to(self.site).as_posix())

	def test_a_second_apply_is_nothing_to_do_and_creates_no_backup(self) -> None:
		self.write_meta("S-old", {"callback_url": LOOPBACK_URL})
		first = flow_cutover.migrate(apply=True)
		self.assertEqual(first["status"], "applied")

		second = flow_cutover.migrate(apply=True)

		self.assertEqual(second["status"], "nothing_to_do")
		self.assertEqual(len(self.backup_dirs()), 1)


class TestRevert(_SiteCase):
	def test_revert_restores_byte_identical_originals_and_a_second_revert_is_a_no_op(self) -> None:
		path = self.write_meta("S-old", {"callback_url": LOOPBACK_URL})
		original = path.read_bytes()
		applied = flow_cutover.migrate(apply=True)
		manifest = str(self.site / applied["manifest"])

		restored = flow_cutover.revert(manifest, apply=True)
		again = flow_cutover.revert(manifest, apply=True)

		self.assertEqual(restored["status"], "reverted")
		self.assertEqual(path.read_bytes(), original)
		self.assertEqual([row["result"] for row in again["entries"]], ["already_reverted"])

	def test_a_file_edited_after_the_migration_is_reported_and_not_touched(self) -> None:
		path = self.write_meta("S-old", {"callback_url": LOOPBACK_URL})
		applied = flow_cutover.migrate(apply=True)
		edited = json.dumps({"callback_url": TARGET_URL, "cwd": "/edited"}).encode("utf-8")
		path.write_bytes(edited)

		result = flow_cutover.revert(str(self.site / applied["manifest"]), apply=True)

		self.assertEqual([row["result"] for row in result["entries"]], ["changed_since"])
		self.assertEqual(path.read_bytes(), edited)

	def test_a_manifest_outside_the_migration_backups_is_refused(self) -> None:
		outside = self.data / "manifest.json"
		outside.write_text(json.dumps({"entries": []}), encoding="utf-8")

		result = flow_cutover.revert(str(outside), apply=True)

		self.assertEqual(result["status"], "refused")


class TestActivityAndVerify(_SiteCase):
	def test_verify_reports_a_missing_daemon_without_raising(self) -> None:
		with patch.object(flow_cutover.DaemonClient, "for_site", side_effect=flow_cutover.DaemonError(None, "down")):
			result = flow_cutover.verify_sessions(["S-old"])

		self.assertEqual(result["status"], "daemon_unavailable")
		self.assertNotIn(TOKEN, json.dumps(result))

	def test_result_values_never_contain_the_callback_token(self) -> None:
		self.write_meta("S-old", {"callback_url": LOOPBACK_URL})
		applied = flow_cutover.migrate(apply=True)
		dry = flow_cutover.migrate(apply=False)
		reverted = flow_cutover.revert(str(self.site / applied["manifest"]), apply=True)

		for result in (applied, dry, reverted):
			self.assertNotIn(TOKEN, json.dumps(result))


class TestUpstreamFence(_SiteCase):
	"""Pre-rollout session resumes under upstream's own validator, with no daemon running."""

	def test_a_pre_rollout_session_is_refused_before_and_loads_after_the_migration(self) -> None:
		from flow_harness.session.config import SessionConfig
		from flow_harness.session.store import PolicyError, SessionStore

		files = self.data / "files"
		files.mkdir(parents=True)
		sid = "S-fence1"
		config = SessionConfig(cwd=str(files), callback_url=LOOPBACK_URL, callback_token=TOKEN)
		(self.sessions / f"{sid}.meta.json").write_text(json.dumps(config.model_dump()), encoding="utf-8")
		(self.sessions / f"{sid}.jsonl").write_text("", encoding="utf-8")
		hosts = {"backend:8000"}

		before = SessionStore(str(self.data), allowed_roots=[str(files)], callback_hosts=hosts)
		with self.assertRaises(PolicyError):
			before.get(sid)

		applied = flow_cutover.migrate(apply=True)
		self.assertEqual(applied["status"], "applied")
		after = SessionStore(str(self.data), allowed_roots=[str(files)], callback_hosts=hosts)
		session = after.get(sid)

		self.assertEqual(session.config.callback_url, TARGET_URL)


class TestActivity(_SiteCase):
	def test_activity_names_the_running_and_paused_runs_and_returns_no_content(self) -> None:
		real_get_all = frappe.get_all

		def fake_get_all(doctype, *args, **kwargs):
			# Frappe itself calls get_all while loading meta (Custom DocPerm), so only Flow Run is faked.
			if doctype != "Flow Run":
				return real_get_all(doctype, *args, **kwargs)
			self.assertEqual(kwargs.get("pluck"), "name")
			return {"Running": ["RUN-1", "RUN-2"], "Paused": ["RUN-3"]}[kwargs["filters"]["status"]]

		with patch.object(frappe, "get_all", side_effect=fake_get_all):
			result = flow_cutover.activity()
		self.assertEqual(result["running_runs"], ["RUN-1", "RUN-2"])
		self.assertEqual(result["paused_runs"], ["RUN-3"])
		self.assertEqual(result["daemon"], "down")
		self.assertIsInstance(result["running"], int)
		self.assertNotIn(TOKEN, json.dumps(result))


class TestPilotSwitchAndInventory(_SiteCase):
	def test_the_pilot_switch_is_read_with_the_strict_parser(self) -> None:
		# "0" is what `bench set-config ... 0` writes; bool("0") is True, so the old read switched a disabled pilot on.
		cases = [("0", False), ("false", False), (0, False), (False, False), ("1", True), ("true", True), (1, True), (True, True)]
		for value, expected in cases:
			with self.subTest(value=value), patch.dict(frappe.conf, {flow_pilot.ENABLED_KEY: value}), patch.object(
				frappe, "get_all", return_value=[]
			):
				self.assertIs(flow_cutover.activity()["pilot"], expected)

	def test_the_inventory_lists_the_metas_to_rewrite_while_the_daemon_runs_and_the_url_is_loopback(self) -> None:
		self.healthy.return_value = True
		self.target = LOOPBACK_URL
		path = self.write_meta("S-old", {"callback_url": LOOPBACK_URL})
		raw = path.read_bytes()

		result = flow_cutover.migrate()  # inventory: default target http://backend:8000

		self.assertEqual(result["status"], "dry_run")
		self.assertEqual([row["sid"] for row in result["to_rewrite"]], ["S-old"])
		self.assertEqual(result["target_host"], "backend:8000")
		self.assertEqual(path.read_bytes(), raw)
		self.assertEqual(self.backup_dirs(), [])

	def test_the_inventory_lists_metas_already_on_the_target_for_the_cut_over_check(self) -> None:
		self.healthy.return_value = True
		self.write_meta("S-cur", {"callback_url": TARGET_URL})

		result = flow_cutover.migrate(target_url="http://backend:8000")

		self.assertEqual(result["status"], "dry_run")
		self.assertEqual(result["current"], ["S-cur"])
		self.assertEqual(result["to_rewrite"], [])
