"""hooks.py must assign each hook name once, register the AUTO-02 event hooks and booking guards.

A second ``doc_events = {...}`` (or ``has_permission``, ...) silently overrides the first: earlier
handlers are dropped with no error. Static check; the Frappe suite proves the hooks run.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[1] / "apps/ai_call_center/ai_call_center/hooks.py"
GUARDED_NAMES = (
    "doc_events",
    "has_permission",
    "permission_query_conditions",
    "override_whitelisted_methods",
    "notification_config",
)
BLIND = ("Event", "Event Participants", "ToDo", "Communication", "Communication Link")


def _assignments() -> dict[str, list[ast.expr]]:
    found: dict[str, list[ast.expr]] = {}
    for node in ast.parse(HOOKS.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value: ast.expr = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            names = [node.target.id] if isinstance(node.target, ast.Name) else []
            value = node.value
        else:
            continue
        for name in names:
            found.setdefault(name, []).append(value)
    return found


def _duplicate_dict_keys(source: str) -> list[str]:
    """``"line N: key"`` for every constant key repeated within one dict literal, at any depth.

    Python keeps the last value of a repeated key and drops the earlier ones without any error.
    """
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Dict):
            continue
        seen: set[object] = set()
        for key in node.keys:
            # ``None`` is a ``**spread`` entry, not a key.
            if not isinstance(key, ast.Constant):
                continue
            if key.value in seen:
                found.append(f"line {key.lineno}: {key.value!r}")
            seen.add(key.value)
    return found


def _mapping(name: str) -> dict[str, ast.expr]:
    (value,) = _assignments()[name]
    assert isinstance(value, ast.Dict), name
    return {
        str(k.value): v
        for k, v in zip(value.keys, value.values, strict=True)
        if isinstance(k, ast.Constant)
    }


def _string(node: ast.expr) -> str:
    assert isinstance(node, ast.Constant), ast.dump(node)
    return str(node.value)


def _strings(node: ast.expr) -> list[str]:
    """One hook value: a string, or a list of strings where several guards share a DocType."""
    if isinstance(node, ast.List):
        return [_string(element) for element in node.elts]
    return [_string(node)]


def test_every_hook_name_is_assigned_once() -> None:
    duplicated = {name for name, values in _assignments().items() if len(values) > 1}
    assert not duplicated, f"hooks assigned more than once: {sorted(duplicated)}"
    for name in GUARDED_NAMES:
        assert len(_assignments().get(name, [])) == 1, name


def test_no_dict_literal_in_hooks_repeats_a_key() -> None:
    # A second "HD Ticket" entry in doc_events silently replaced the first when #25 (AUTO-02) and
    # #27 (ticket_guard) were merged: ticket.resolved never fired. ``_mapping`` builds a dict too,
    # so a repeated key (a second "ToDo" in has_permission) is merged silently. Merge into one
    # entry (a list for several handlers) instead.
    duplicated = _duplicate_dict_keys(HOOKS.read_text(encoding="utf-8"))
    assert not duplicated, f"dict literal keys repeated in hooks.py: {duplicated}"


def test_duplicate_key_detector_sees_repeats_at_every_depth() -> None:
    assert _duplicate_dict_keys('x = {"a": 1, "a": 2}') == ["line 1: 'a'"]
    assert _duplicate_dict_keys('x = {"a": {"b": 1, "b": 2}}') == ["line 1: 'b'"]
    assert _duplicate_dict_keys('x = {"a": {"b": {"c": 1, "c": 2}}}') == ["line 1: 'c'"]
    assert _duplicate_dict_keys('x = {"a": {"b": 1}, "c": {"b": 2}}') == []
    assert _duplicate_dict_keys('x = {"a": 1, **y, "b": 2}') == []


def test_event_hooks_are_registered_in_doc_events() -> None:
    (value,) = _assignments()["doc_events"]
    assert isinstance(value, ast.Dict)
    keys = {k.value for k in value.keys if isinstance(k, ast.Constant)}
    assert {"AI Operation", "HD Ticket", "Contact", "User"} <= keys
    # The keys alone would pass with the wrong (or a misspelled) handler: pin the handler paths too.
    handlers = _handlers(value)
    assert handlers[("AI Operation", "on_update")] == ["ai_call_center.events.on_operation_update"]
    assert handlers[("HD Ticket", "on_update")] == ["ai_call_center.events.on_ticket_update"]
    assert handlers[("User", "on_update")] == [
        "ai_call_center.staff_sessions.on_user_change",
        "ai_call_center.booking_guard.on_booking_blind_role_change",
    ]
    assert "ai_call_center.profile.on_contact_update" in handlers[("Contact", "on_update")]


def test_the_insights_action_log_listing_doc_events_are_registered() -> None:
    # Final OMEN rehearsal F-1: Insights lists tabAI Action Log on every data-source save.
    # The doc event deletes the listing right after Insights' own on_update; the validate
    # event refuses a document write of such a row.
    (value,) = _assignments()["doc_events"]
    assert isinstance(value, ast.Dict)
    handlers = _handlers(value)
    assert handlers[("Insights Data Source v3", "on_update")] == [
        "ai_call_center.insights_security.purge_action_log_tables"
    ]
    assert handlers[("Insights Table v3", "validate")] == [
        "ai_call_center.insights_security.refuse_action_log_table"
    ]
    (after_migrate,) = _assignments()["after_migrate"]
    assert "ai_call_center.insights_security.assert_compliant" in _strings(after_migrate)


def test_doc_event_handlers_of_the_booking_guards_are_registered() -> None:
    events = _mapping("doc_events")
    assert {"Event", "Email Queue"} <= set(events)
    event = events["Event"]
    assert isinstance(event, ast.Dict)
    assert "before_insert" in {k.value for k in event.keys if isinstance(k, ast.Constant)}


def test_booking_records_are_blind_to_ai_roles_in_both_permission_hooks() -> None:
    has_permission = _mapping("has_permission")
    conditions = _mapping("permission_query_conditions")
    assert "Appointment" in has_permission
    for doctype in BLIND:
        assert any(
            s.endswith("ai_blind_has_permission") for s in _strings(has_permission[doctype])
        ), doctype
        assert any(
            s.endswith("ai_blind_query_conditions") for s in _strings(conditions[doctype])
        ), doctype


def test_the_calendar_method_and_the_notification_counter_are_overridden() -> None:
    methods = _mapping("override_whitelisted_methods")
    assert _string(methods["frappe.desk.doctype.event.event.get_events"]).endswith(
        "desk_guard.get_events"
    )
    (config,) = _assignments()["notification_config"]
    assert _string(config).endswith("desk_guard.get_notification_config")


def _handlers(doc_events: ast.Dict) -> dict[tuple[str, str], list[str]]:
    """``{(doctype, event): [dotted handler paths]}`` for the literal ``doc_events`` dict."""
    found: dict[tuple[str, str], list[str]] = {}
    for doctype, events in zip(doc_events.keys, doc_events.values, strict=True):
        if not (isinstance(doctype, ast.Constant) and isinstance(events, ast.Dict)):
            continue
        for event, handler in zip(events.keys, events.values, strict=True):
            if not isinstance(event, ast.Constant):
                continue
            nodes = handler.elts if isinstance(handler, ast.List) else [handler]
            found[(str(doctype.value), str(event.value))] = [
                n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)
            ]
    return found


def test_event_handler_paths_resolve_to_module_level_names() -> None:
    # Text search, not ast.parse: the app sources use Python 3.14 syntax; this suite runs on 3.12.
    (value,) = _assignments()["doc_events"]
    assert isinstance(value, ast.Dict)
    package = HOOKS.parent
    for (doctype, event), paths in _handlers(value).items():
        for path in paths:
            module, _, function = path.removeprefix("ai_call_center.").rpartition(".")
            source = (package / (module.replace(".", "/") + ".py")).read_text(encoding="utf-8")
            # A module-level ``def`` or a module-level assignment (e.g. ``on_x = _guarded(_x)``).
            assert re.search(rf"^(def {function}\(|{function} = )", source, re.MULTILINE), (
                f"{doctype}.{event}: {path}"
            )


def test_nod02b_handlers_are_registered() -> None:
    # NOD-02b (docs/12 §2.2/§2.3): the Nod deny-only hooks are ANDed with the KB-TKT guards on
    # HD Ticket, so each DocType maps to a list that holds both handlers, and DocShare /
    # extend_doctype_class / after_install / after_migrate carry the nod_access entries.
    (doc_events_value,) = _assignments()["doc_events"]
    assert isinstance(doc_events_value, ast.Dict)
    handlers = _handlers(doc_events_value)
    assert handlers[("DocShare", "validate")] == [
        "ai_call_center.nod_access.refuse_assignment_share",
        "ai_call_center.booking_guard.refuse_booking_share",
        "ai_call_center.flow_guard.refuse_pilot_session_share",
    ]

    has_permission = _mapping("has_permission")
    assert "ai_call_center.nod_access.ticket_has_permission" in _strings(
        has_permission["HD Ticket"]
    )
    assert "ai_call_center.ticket_guard.ticket_has_permission" in _strings(
        has_permission["HD Ticket"]
    )

    conditions = _mapping("permission_query_conditions")
    assert "ai_call_center.nod_access.ticket_query_conditions" in _strings(conditions["HD Ticket"])
    assert "ai_call_center.ticket_guard.ticket_permission_query_conditions" in _strings(
        conditions["HD Ticket"]
    )

    assert _strings(_mapping("extend_doctype_class")["Assignment Rule"]) == [
        "ai_call_center.nod_access.TicketAssignmentRule"
    ]
    for hook_name in ("after_install", "after_migrate"):
        (hook_value,) = _assignments()[hook_name]
        assert "ai_call_center.nod_access.apply" in _strings(hook_value), hook_name


def test_f_evt_appointment_list_and_blind_share_handlers_are_registered() -> None:
    # F-EVT: the Appointment list condition (S1); the role-transition purge on Has Role and User
    # (S2), wired alongside the staff_sessions handlers that were there before (lists, in that
    # order); and the install/migrate cleanup of booking-record shares after nod_access.apply (S2).
    conditions = _mapping("permission_query_conditions")
    assert _strings(conditions["Appointment"]) == [
        "ai_call_center.booking_guard.ai_blind_query_conditions"
    ]
    (doc_events_value,) = _assignments()["doc_events"]
    assert isinstance(doc_events_value, ast.Dict)
    handlers = _handlers(doc_events_value)
    purge = "ai_call_center.booking_guard.on_booking_blind_role_change"
    assert handlers[("Has Role", "after_insert")] == [
        "ai_call_center.staff_sessions.on_has_role_change",
        purge,
    ]
    assert handlers[("Has Role", "on_update")] == [
        "ai_call_center.staff_sessions.on_has_role_change",
        purge,
    ]
    assert handlers[("Has Role", "on_trash")] == [
        "ai_call_center.staff_sessions.on_has_role_change"
    ]
    # F-EVT (S2): the purge runs after the row is deleted (on_trash runs before the delete).
    assert handlers[("Has Role", "after_delete")] == [purge]
    assert handlers[("User", "on_trash")] == ["ai_call_center.staff_sessions.on_user_change"]
    for hook_name in ("after_install", "after_migrate"):
        (hook_value,) = _assignments()[hook_name]
        names = _strings(hook_value)
        cleanup = "ai_call_center.booking_guard.apply_blind_share_cleanup"
        assert names.index(cleanup) > names.index("ai_call_center.nod_access.apply"), hook_name


def test_the_insights_update_tables_call_is_overridden() -> None:
    # PR #71 review B-1: "Update Tables" lists the site tables with bulk_insert (no document
    # event). The wrapper runs the native, then purges the AI Action Log listing
    # (upstream_guard.insights_update_data_source_tables).
    methods = _mapping("override_whitelisted_methods")
    assert _string(methods["insights.api.data_sources.update_data_source_tables"]) == (
        "ai_call_center.upstream_guard.insights_update_data_source_tables"
    )


def test_the_insights_data_store_import_guard_is_a_before_job_hook() -> None:
    # README 5.1 setting 1 at run time. Frappe runs before_job hooks before the job method, and a
    # raise ends the job (frappe/utils/background_jobs.py _execute_job).
    (before_job,) = _assignments()["before_job"]
    assert "ai_call_center.insights_security.refuse_protected_import_job" in _strings(before_job)
