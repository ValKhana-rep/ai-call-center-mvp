"""Root-suite checks of owner decisions 3 and 4 (2026-12-10) for Insights; no bench needed.

* Decision 3: ordinary Insights users get no data download. Setting 6 of ``insights_security``
  (``Insights Settings.allow_download`` must be off; ``assert_compliant`` writes 0 on each migrate).
* Decision 4: an Insights role gives no AI-assistant or Flow access. Setting 7 of
  ``insights_security`` (no AI access role on an Insights role, no Insights grant on an AI or
  protected DocType).
* Setting 1 at run time: the ``before_job`` hook refuses Insights' Data Store import job for a
  protected table, and ``assert_compliant`` writes ``enable_data_store`` = 0 as a second layer.

Dashboards are deferred until the owner approves the MIS/DSS requirements, so nothing here depends
on a dashboard definition. ``insights_security`` is loaded by path, so the app package (which needs
Frappe) is not imported.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

REPO = Path(__file__).resolve().parents[1]
APP = REPO / "apps" / "ai_call_center" / "ai_call_center"


def _load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, APP / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sec = _load("insights_security", "insights_security.py")

PROTECTED = frozenset({"AI Session", "AI Operation", "HD Ticket", "Appointment"})


def _snap(**kwargs: Any) -> Any:
    return sec.Snapshot(protected_tables=PROTECTED, **kwargs)


# Decision 3: setting 6 (download)


def test_compliant_snapshot_has_no_download_or_ai_violation() -> None:
    assert sec.violations(_snap()) == []


def test_setting_6_refuses_download_left_on() -> None:
    found = sec.violations(_snap(allow_download=True))
    assert len(found) == 1
    assert found[0].startswith("Setting 6")


def test_download_off_is_the_compliant_default() -> None:
    assert _snap().allow_download is False


# Decision 4: setting 7 (AI and Flow)


def test_ai_access_roles_are_never_insights_roles() -> None:
    for role in sec.INSIGHTS_ROLES:
        assert not sec.is_ai_access_role(role), role


def test_flow_and_ai_roles_are_ai_access_roles() -> None:
    for role in ("ACC Flow Pilot", "Flow User", "AI Trusted Runtime", "MCP Client"):
        assert sec.is_ai_access_role(role), role
    for role in ("System Manager", "Insights User", "Insights Admin", "Agent"):
        assert not sec.is_ai_access_role(role), role


def test_setting_7_refuses_an_insights_grant_on_an_ai_or_protected_doctype() -> None:
    for doctype in ("AI Session", "AI Operation", "HD Ticket", "Appointment"):
        found = sec.violations(_snap(insights_grants=(doctype,)))
        assert len(found) == 1, doctype
        assert found[0].startswith("Setting 7"), doctype


def test_setting_7_allows_an_insights_grant_on_insights_doctypes_only() -> None:
    grants = (
        "Insights Query v3",
        "Insights Chart v3",
        "Insights Dashboard v3",
        "Insights Workbook",
    )
    assert sec.violations(_snap(insights_grants=grants)) == []


# Final OMEN rehearsal F-1: the migrate after `install-app insights` on a site that already has
# ai_call_center. `assert_compliant` is run here over a stand-in `frappe` (the same fake as the
# bench test), so the order of the writes and commits is checked without a bench.


class _Boom(Exception):
    pass


class _FakeSite:
    def __init__(self, tables: list[Any], *, delete_works: bool = True) -> None:
        self.tables = tables
        self.delete_works = delete_works
        self.allow_download = True
        self.committed_download = True
        self.import_logs: list[Any] = []
        self.events: list[tuple[Any, ...]] = []

    def set_single_value(self, doctype: str, field: str, value: int) -> None:
        self.events.append(("set", doctype, field, value))
        if field == "allow_download":
            self.allow_download = bool(value)

    def commit(self) -> None:
        self.events.append(("commit",))
        self.committed_download = self.allow_download

    def delete(self, doctype: str, filters: dict[str, Any]) -> None:
        names = set(filters["name"][1])
        self.events.append(("delete", doctype, tuple(sorted(names))))
        if self.delete_works:
            self.tables = [row for row in self.tables if row.name not in names]

    def install(self, monkeypatch: Any) -> None:
        import types

        def throw(message: str, exc: type = _Boom) -> None:
            raise exc(message)

        logger = types.SimpleNamespace(info=lambda *args, **kwargs: None)
        fake = types.SimpleNamespace(
            ValidationError=ValueError,
            PermissionError=PermissionError,
            throw=throw,
            logger=lambda name: logger,
            db=types.SimpleNamespace(
                set_single_value=self.set_single_value, commit=self.commit, delete=self.delete
            ),
        )
        monkeypatch.setitem(sys.modules, "frappe", fake)
        monkeypatch.setattr(sec, "insights_installed", lambda: True)
        monkeypatch.setattr(
            sec,
            "read_snapshot",
            lambda: _snap(
                tables=tuple(self.tables),
                allow_download=self.allow_download,
                import_logs=tuple(self.import_logs),
            ),
        )


def test_hub_order_the_action_log_listing_is_removed_after_download_is_committed(
    monkeypatch: Any,
) -> None:
    site = _FakeSite(
        [
            sec.TableRow("caf7403814", "tabAI Action Log", False),
            sec.TableRow("s2", "tabAI Session", False),
            sec.TableRow("s3", "tabItem", False),
        ]
    )
    site.install(monkeypatch)
    sec.assert_compliant()  # does not raise
    assert [row.name for row in site.tables] == ["s2", "s3"]
    assert site.allow_download is False and site.committed_download is False
    assert site.events == [
        ("set", "Insights Settings", "allow_download", 0),
        ("set", "Insights Settings", "enable_data_store", 0),
        ("commit",),
        ("delete", "Insights Table v3", ("caf7403814",)),
        ("commit",),
    ]


def test_a_stored_action_log_copy_fails_closed_with_download_committed_off(
    monkeypatch: Any,
) -> None:
    site = _FakeSite([sec.TableRow("caf7403814", "tabAI Action Log", True)])
    site.install(monkeypatch)
    try:
        sec.assert_compliant()
    except ValueError as error:
        assert "Setting 2" in str(error) and "Setting 1" in str(error)
    else:
        raise AssertionError("a stored AI Action Log copy must fail the migrate")
    assert [row.name for row in site.tables] == ["caf7403814"]
    assert site.committed_download is False
    assert all(event[0] != "delete" for event in site.events)


def test_a_remediation_that_cannot_remove_the_listing_fails_closed(monkeypatch: Any) -> None:
    site = _FakeSite([sec.TableRow("caf7403814", "tabAI Action Log", False)], delete_works=False)
    site.install(monkeypatch)
    try:
        sec.assert_compliant()
    except ValueError as error:
        assert "Setting 2: Insights table caf7403814 reads AI Action Log" in str(error)
    else:
        raise AssertionError("a listing that could not be removed must fail the migrate")
    assert site.committed_download is False


def test_removable_action_log_tables_lists_only_unstored_action_log_rows() -> None:
    snapshot = _snap(
        tables=(
            sec.TableRow("a", "tabAI Action Log", False),
            sec.TableRow("b", "AI Action Log", False),
            sec.TableRow("c", "tabAI Action Log", True),
            sec.TableRow("d", "tabAI Session", False),
        )
    )
    assert sec.removable_action_log_tables(snapshot) == ("a", "b")


def _doc(table: Any, *, new: bool, stored: int = 0) -> Any:
    import types

    return types.SimpleNamespace(table=table, stored=stored, is_new=lambda: new)


def _frappe_that_throws(monkeypatch: Any) -> None:
    import types

    def throw(message: str, exc: type = _Boom) -> None:
        raise exc(message)

    logger = types.SimpleNamespace(warning=lambda *args, **kwargs: None)
    monkeypatch.setitem(
        sys.modules,
        "frappe",
        types.SimpleNamespace(
            PermissionError=PermissionError, throw=throw, logger=lambda name: logger
        ),
    )


def test_a_new_action_log_table_row_is_refused(monkeypatch: Any) -> None:
    _frappe_that_throws(monkeypatch)
    for table in ("tabAI Action Log", "AI Action Log"):
        try:
            sec.refuse_action_log_table(_doc(table, new=True), "validate")
        except PermissionError:
            continue
        raise AssertionError(table)
    for other in ("tabItem", "tabAI Session", "", None):
        sec.refuse_action_log_table(_doc(other, new=True), "validate")


def test_a_save_of_an_existing_action_log_row_is_never_refused(monkeypatch: Any) -> None:
    # PR #71 review B-1: Insights' own import ends with a save of the existing row (stored = 1).
    # Refusing that save would hide a Data Store copy; the next migrate must see stored = 1 and
    # fail on settings 1 and 2.
    _frappe_that_throws(monkeypatch)
    for table in ("tabAI Action Log", "AI Action Log"):
        for stored in (0, 1):
            sec.refuse_action_log_table(_doc(table, new=False, stored=stored), "validate")
    snapshot = _snap(tables=(sec.TableRow("caf7403814", "tabAI Action Log", True),))
    problems = sec.violations(snapshot)
    assert any(p.startswith("Setting 1:") for p in problems), problems
    assert any(p.startswith("Setting 2:") for p in problems), problems


def test_an_import_log_for_the_action_log_is_a_violation_of_any_status() -> None:
    for table in ("tabAI Action Log", "AI Action Log"):
        for status in ("Failed", "Completed", "In Progress", ""):
            problems = sec.violations(_snap(import_logs=(sec.ImportLogRow("log1", table, status),)))
            assert len(problems) == 1 and problems[0].startswith("Setting 1 and 2:"), problems
            assert "log1" in problems[0] and "AI Action Log" in problems[0]
    others = (
        sec.ImportLogRow("a", "tabItem", "Completed"),
        sec.ImportLogRow("b", "tabAI Session", ""),
    )
    # Other logs are not setting 2 breaches here (a stored AI Session copy is judged on its row).
    assert sec.violations(_snap(import_logs=others)) == []


def test_an_import_log_for_the_action_log_fails_the_migrate_even_when_no_table_row_remains(
    monkeypatch: Any,
) -> None:
    # The orphaned-copy case of PR #71 review B-1 (c): the listing was deleted, the Data Store
    # copy and its log remain.
    site = _FakeSite([sec.TableRow("s3", "tabItem", False)])
    site.import_logs = [sec.ImportLogRow("log1", "tabAI Action Log", "Failed")]
    site.install(monkeypatch)
    try:
        sec.assert_compliant()
    except ValueError as error:
        assert "Setting 1 and 2: Insights Table Import Log log1" in str(error)
    else:
        raise AssertionError("an import log for AI Action Log must fail the migrate")
    assert site.committed_download is False
    site.import_logs = []
    sec.assert_compliant()  # no log, no copy: compliant again


# The "Update Tables" wrapper (PR #71 review B-1 (a)). upstream_guard imports CRM, Helpdesk and
# Telephony, so it cannot be loaded here; the two functions that make up the behaviour are taken
# from its source and run over a stand-in frappe.


def _wrapper_namespace(events: list[tuple[Any, ...]], native_fails: bool = False) -> dict[str, Any]:
    import ast
    import types

    tree = ast.parse((APP / "upstream_guard.py").read_text(encoding="utf-8"))
    wanted = {"guarded_call", "purge_action_log_after_update_tables"}
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert {f.name for f in functions} == wanted

    def call(native: Any, **kwargs: Any) -> Any:
        events.append(("native", native, kwargs))
        if native_fails:
            raise _Boom("native failed")
        return {"native": "result"}

    namespace: dict[str, Any] = {
        "Any": Any,
        "Callable": object,
        "frappe": types.SimpleNamespace(call=call),
        "insights_security": types.SimpleNamespace(
            purge_action_log_tables=lambda: events.append(("purge",))
        ),
    }
    module = ast.Module(body=list[ast.stmt](functions), type_ignores=[])
    code = compile(module, "upstream_guard", "exec")
    exec(code, namespace)  # noqa: S102 - two functions of our own source over a stand-in frappe
    return namespace


def test_update_tables_wrapper_runs_the_native_then_purges_and_returns_its_result() -> None:
    events: list[tuple[Any, ...]] = []
    ns = _wrapper_namespace(events)
    guard = ns["guarded_call"](
        "insights.api.data_sources.update_data_source_tables",
        lambda **kwargs: events.append(("check", kwargs)),
        after=ns["purge_action_log_after_update_tables"],
    )
    assert guard(data_source="Site DB") == {"native": "result"}
    assert events == [
        ("check", {"data_source": "Site DB"}),
        (
            "native",
            "insights.api.data_sources.update_data_source_tables",
            {"data_source": "Site DB"},
        ),
        ("purge",),
    ]


def test_update_tables_wrapper_does_not_purge_after_a_native_that_raises() -> None:
    # Frappe rolls the request back, so the rows the native inserted are gone with it; the purge
    # has nothing to do.
    events: list[tuple[Any, ...]] = []
    ns = _wrapper_namespace(events, native_fails=True)
    guard = ns["guarded_call"](
        "insights.api.data_sources.update_data_source_tables",
        lambda **kwargs: None,
        after=ns["purge_action_log_after_update_tables"],
    )
    try:
        guard(data_source="Site DB")
    except _Boom:
        pass
    else:
        raise AssertionError("the native's error must propagate")
    assert [event[0] for event in events] == ["native"]


def test_update_tables_wrapper_is_wired_in_the_registry_the_hooks_and_the_guard_call() -> None:
    native = "insights.api.data_sources.update_data_source_tables"
    wrapper = "ai_call_center.upstream_guard.insights_update_data_source_tables"
    guard = (APP / "upstream_guard.py").read_text(encoding="utf-8")
    hooks = (APP / "hooks.py").read_text(encoding="utf-8")
    # The registry (GUARDED_UPSTREAM_CALLS) names the native through INSIGHTS_DATA_SOURCES.
    assert 'INSIGHTS_DATA_SOURCES = "insights.api.data_sources"' in guard
    assert (
        'f"{INSIGHTS_DATA_SOURCES}.update_data_source_tables": '
        'f"{OWNER}.insights_update_data_source_tables"' in guard
    )
    # The guard purges after the native, and keeps the native's POST verb.
    block = guard[guard.index("insights_update_data_source_tables = guard_native(") :]
    block = block[: block.index("\n)\n")]
    assert 'f"{INSIGHTS_DATA_SOURCES}.update_data_source_tables"' in block
    assert "after=purge_action_log_after_update_tables" in block
    assert 'methods=["POST"]' in block
    # hooks.py maps the dotted native to the wrapper (override_whitelisted_methods).
    assert f'"{native}": (\n\t\t"{wrapper}"\n\t)' in hooks or f'"{native}": "{wrapper}"' in hooks


# Setting 1 at run time (Insights 3.51.2 Data Store import job, refused by a before_job hook).

IMPORT_JOB = sec.DATA_STORE_IMPORT_JOB


def test_the_import_job_guard_refuses_exactly_what_setting_1_forbids() -> None:
    for table in (
        "tabHD Ticket",
        "HD Ticket",
        "tabAppointment",
        "tabContact",
        "tabTP Call Log",
        "tabAI Session",
        "tabAI Action Log",
    ):
        assert sec.is_protected_import_job(IMPORT_JOB, {"table_name": table}, PROTECTED), table
        found = sec.violations(_snap(tables=(sec.TableRow("T", table, True),)))
        assert any(p.startswith("Setting 1:") for p in found), (table, found)
    for table in ("tabItem", "Item"):
        assert not sec.is_protected_import_job(IMPORT_JOB, {"table_name": table}, PROTECTED)
        found = sec.violations(_snap(tables=(sec.TableRow("T", table, True),)))
        assert not any(p.startswith("Setting 1") for p in found), (table, found)


def test_the_import_job_guard_fails_closed_on_no_table_name() -> None:
    for kwargs in ({}, None, "not a dict", {"table_name": ""}, {"table_name": None}):
        assert sec.is_protected_import_job(IMPORT_JOB, kwargs, PROTECTED), kwargs
    assert sec.is_protected_import_job(IMPORT_JOB, {"table_name": "public.tabHD Ticket"}, PROTECTED)
    assert not sec.is_protected_import_job(IMPORT_JOB, {"table_name": "public.tabItem"}, PROTECTED)


def test_the_import_job_guard_ignores_every_other_job() -> None:
    assert sec.DATA_STORE_IMPORT_JOB == (
        "insights.insights.doctype.insights_data_source_v3."
        "data_warehouse.execute_warehouse_table_import"
    )
    protected = {"table_name": "tabHD Ticket"}
    for method in (
        "frappe.sessions.clear_expired_sessions",
        "insights.api.data_store.sync_tables",
        "insights.insights.doctype.insights_table_import_job."
        "insights_table_import_job.execute_table_import_job",
        "",
        None,
    ):
        assert not sec.is_protected_import_job(method, protected, PROTECTED), method


def test_the_before_job_hook_raises_for_a_protected_import_and_returns_for_the_rest(
    monkeypatch: Any,
) -> None:
    _frappe_that_throws(monkeypatch)
    monkeypatch.setattr(sec, "acc_protected_tables", lambda: PROTECTED)
    try:
        sec.refuse_protected_import_job(
            method=IMPORT_JOB,
            kwargs={"data_source": "Site DB", "table_name": "tabHD Ticket"},
            transaction_type="job",
        )
    except PermissionError as error:
        assert "tabHD Ticket" in str(error) and "setting 1" in str(error)
    else:
        raise AssertionError("a protected Data Store import must be refused")
    assert (
        sec.refuse_protected_import_job(
            method=IMPORT_JOB,
            kwargs={"data_source": "Site DB", "table_name": "tabItem"},
            transaction_type="job",
        )
        is None
    )

    def unloaded() -> frozenset[str]:
        raise AssertionError("another job must not load the protected set")

    monkeypatch.setattr(sec, "acc_protected_tables", unloaded)
    assert (
        sec.refuse_protected_import_job(
            method="frappe.sessions.clear_expired_sessions",
            kwargs={"table_name": "tabHD Ticket"},
            transaction_type="job",
        )
        is None
    )


def test_the_other_ai_doctypes_stay_listed_and_only_a_stored_copy_is_a_breach(
    monkeypatch: Any,
) -> None:
    names = (
        "AI Confirmation",
        "AI Event Delivery",
        "AI Handoff Grant",
        "AI Management Proposal",
        "AI Operation",
        "AI Operation Event",
        "AI Session",
        "AI Verification Challenge",
    )
    unstored = tuple(sec.TableRow(f"u{i}", f"tab{name}", False) for i, name in enumerate(names))
    snapshot = _snap(tables=unstored)
    assert sec.violations(snapshot) == []
    assert sec.removable_action_log_tables(snapshot) == ()
    site = _FakeSite(list(unstored))
    site.install(monkeypatch)
    sec.assert_compliant()  # listing is not a breach: no delete, no failure
    assert [row.name for row in site.tables] == [row.name for row in unstored]
    assert all(event[0] != "delete" for event in site.events)
    for i, name in enumerate(names):
        stored = sec.TableRow(f"s{i}", f"tab{name}", True)
        found = sec.violations(_snap(tables=(stored,)))
        assert len(found) == 1 and found[0].startswith("Setting 1:"), (name, found)
        assert sec.is_protected_import_job(IMPORT_JOB, {"table_name": f"tab{name}"}, PROTECTED)
