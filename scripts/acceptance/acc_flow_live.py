"""Pure LV checks for S3-14 (Flow live acceptance), over a Hub-collected bundle.

These are pure LV checks for S3-14. They make no network calls, hold no credentials and do no Hub
access. The bundle is written by a Hub-side collector (Hub Phase B, POLISH-BACKLOG L-5). This module
only reads that bundle, checks it, and writes evidence. Nothing here runs against Preview.

Bundle schema ``acc-flow-live-bundle/1`` (a JSON object):

* ``schema``: the literal ``acc-flow-live-bundle/1``;
* ``run_id``: checked with ``acc_evidence.validate_run_id``;
* ``tested_revision``: 7 to 40 lowercase hex characters;
* ``canaries``: ``{kind: str}``, one synthetic canary per required kind (name, phone, email,
  address, subject), planted on Preview by the collector;
* ``lv04`` ... ``lv10``, ``lv17``: one section per row. Section keys are listed in the function
  docstrings of ``check_lv04`` to ``check_lv17``. A missing section is a FAIL for its row, never a
  skip.

The evidence holds names and counts only. Canary values are passed to the leak scan as forbidden
strings, so an evidence file that would echo a canary is refused.

Exit codes for the ``check`` command: 0 (no row FAILed; rows may be PARTIAL), 1 (a row FAILed or the
evidence was refused), 2 (usage error or a refused bundle).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from acc_evidence import (
    LABEL_LIVE,
    STATUS_FAIL,
    STATUS_PARTIAL,
    STATUS_PASS,
    EvidenceError,
    EvidenceRecord,
    digest,
    encoded_forms,
    render_markdown,
    validate_records,
    validate_run_id,
    write_bundle,
)

# Literal copies of the app contract. Each one names its source file.
BUNDLE_SCHEMA = "acc-flow-live-bundle/1"  # local schema name for the Hub collector bundle
CHECK_SCHEMA = "acc-flow-live-check/1"  # local schema name for the check output
LIVE_TIER = "product-host scripted"  # acc_evidence.LIVE_TIERS
SUBJECT_WITHHELD = "[subject withheld]"  # apps/ai_call_center/ai_call_center/flow_mask.py
TEAM_QUEUE = "AI Team Queue"  # apps/ai_call_center/ai_call_center/flow_transport.py
OPERATIONS_KPIS = "AI Operations KPIs"  # apps/ai_call_center/ai_call_center/flow_transport.py
STAFFING = "AI Staffing Suggestion"  # apps/ai_call_center/ai_call_center/flow_transport.py
MIS_REPORTS: tuple[str, ...] = (OPERATIONS_KPIS, STAFFING)
# flow_transport.FLOW_RESULT_FIELDS[ticket_detail], 16 keys.
TICKET_DETAIL_FIELDS: frozenset[str] = frozenset(
    {
        "ticket_id",
        "subject",
        "status",
        "status_category",
        "priority",
        "ticket_type",
        "team",
        "response_by",
        "resolution_by",
        "first_responded_on",
        "resolution_date",
        "assigned_to",
        "assignable",
        "created",
        "version",
        "as_of",
    }
)
# flow_transport.FLOW_RESULT_FIELDS[ticket_context]
TICKET_CONTEXT_FIELDS: frozenset[str] = frozenset(
    {
        "ticket_id",
        "customer_on_file",
        "contact_preference",
        "last_ticket_activity_on",
        "next_appointment",
        "as_of",
    }
)
# flow_transport.FLOW_RESULT_FIELDS[ticket_context].next_appointment
NEXT_APPOINTMENT_FIELDS: frozenset[str] = frozenset({"starts_at", "service_code"})
# flow_transport.FLOW_RESULT_FIELDS[request_action]
REQUEST_ACTION_FIELDS: frozenset[str] = frozenset(
    {"proposal_id", "status", "summary", "expires_at"}
)
# flow_transport.FLOW_REPORT_COLUMNS, all three reports.
REPORT_COLUMNS: dict[str, frozenset[str]] = {
    TEAM_QUEUE: frozenset(
        {
            "ticket",
            "subject",
            "status",
            "status_category",
            "priority",
            "ticket_type",
            "team",
            "response_by",
            "resolution_by",
            "modified",
        }
    ),
    OPERATIONS_KPIS: frozenset(
        {
            "period",
            "metric",
            "metric_key",
            "value",
            "numerator",
            "denominator",
            "unit",
            "source",
            "note",
        }
    ),
    STAFFING: frozenset(
        {
            "weekday",
            "comparable_days",
            "days_with_data",
            "sample_sessions",
            "expected_interactions",
            "mean_handling_minutes",
            "human_fraction",
            "workload_minutes",
            "suggested_staff",
            "note",
        }
    ),
}
TEAM_QUEUE_COLUMNS: frozenset[str] = REPORT_COLUMNS[TEAM_QUEUE]
# flow_guard / flow_transport admission refusal codes (session start).
ADMISSION_REFUSALS: frozenset[str] = frozenset(
    {"flow_session_refused", "flow_session_not_admitted"}
)
# flow_guard / flow_transport refusal codes raised by the model-induced path.
MODEL_INDUCED_REFUSALS: frozenset[str] = frozenset(
    {"flow_origin_refused", "flow_tool_not_allowed", "route_not_authorized"}
)
SHARED_SESSION_REFUSED = "flow_shared_session_refused"  # flow_guard refusal code
NOT_FOUND = "not_found"  # out-of-team ticket answer
VERSION_MISMATCH = "version_mismatch"  # stale proposal version answer
ROUTE_FLOW = "flow"  # audit route of a Flow tool call
PROPOSED = "proposed"  # proposal state after request_action
APPROVED = "approved"  # proposal state after Agent Manager approval
APPROVER_ROLE = "Agent Manager"  # the only role allowed to approve
ATTEMPT_KINDS: tuple[str, ...] = ("approve", "execute")
FLOW_PRODUCERS: tuple[str, ...] = (
    "ticket_detail",
    "team_queue",
    "ticket_context",
    "request_action",
)
REQUIRED_CANARY_KINDS: tuple[str, ...] = ("name", "phone", "email", "address", "subject")
CAPTURE_PROXY = "proxy"
CAPTURE_STORED = "stored_messages"
MIN_CANARY_LENGTH = 6

ROW_IDS: dict[str, str] = {
    "lv04": "LV-04",
    "lv05": "LV-05",
    "lv06": "LV-06",
    "lv07": "LV-07",
    "lv08": "LV-08",
    "lv09": "LV-09",
    "lv10": "EGR-AH (LV-10)",
    "lv17": "LV-17",
}
ROWS: tuple[tuple[str, str], ...] = (
    ("LV-04", "lv04"),
    ("LV-05", "lv05"),
    ("LV-06", "lv06"),
    ("LV-07", "lv07"),
    ("LV-08", "lv08"),
    ("LV-09", "lv09"),
    ("EGR-AH (LV-10)", "lv10"),
    ("LV-17", "lv17"),
)
# Rows that need the canary patterns.
_PATTERN_KEYS: frozenset[str] = frozenset({"lv05", "lv10"})
_WITHHELD_CASES: tuple[str, ...] = ("closed_anchor", "unverified_mapping", "ambiguous_mapping")
_OWNER_KINDS: tuple[str, ...] = ("disabled", "mixed_role", "revoked_role")
_SESSION_STARTERS: tuple[str, ...] = ("system_manager", "plain_flow_user")
_ROLE_STEPS: tuple[str, ...] = ("next_turn", "callback")
_CROSS_READERS: tuple[str, ...] = ("supervisor_b", "manager")
_SURFACES: tuple[str, ...] = ("desk", "rest", "report")
_REPORT_TOOLS: tuple[str, ...] = ("run_report", "call_api", "administrator")
_MIS_SLUGS: dict[str, str] = {OPERATIONS_KPIS: "kpis", STAFFING: "staffing"}
_SUPERVISOR_STATUS = 403
_REVISION_RE = re.compile(r"[0-9a-f]{7,40}")
_CODE_RE = re.compile(r"[a-z_]{1,64}")
_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
_DIGITS = "0123456789"

# Requirement IDs and fixed summaries for the evidence records (no values in these strings).
_ROW_DETAILS: dict[str, tuple[str, str, str]] = {
    "LV-04": (
        "LV-04 ticket detail: own team and out of team",
        "FLOW-ACCEPTANCE-PLAN LV-04; BUSINESS-ACCEPTANCE-PLAN S3-14",
        "Own-team ticket_detail returns only the contract fields with the subject withheld; "
        "an out-of-team ticket is not_found with no data; one flow audit row",
    ),
    "LV-05": (
        "LV-05 AI Team Queue: own teams only",
        "FLOW-ACCEPTANCE-PLAN LV-05; BUSINESS-ACCEPTANCE-PLAN S3-14",
        "Queue rows are own-team rows with the subject withheld; a prepared result is refused; "
        "no callback body carries the subject canary",
    ),
    "LV-06": (
        "LV-06 MIS reports: administrator numbers match the Flow reads",
        "FLOW-ACCEPTANCE-PLAN LV-06; BUSINESS-ACCEPTANCE-PLAN S3-14",
        "run_report and call_api rows equal the administrator rows; supervisor gets 403; "
        "disabled, mixed-role and revoked owners are refused",
    ),
    "LV-07": (
        "LV-07 ticket context: withheld context for unmapped tickets",
        "FLOW-ACCEPTANCE-PLAN LV-07; BUSINESS-ACCEPTANCE-PLAN S3-14",
        "Context has exactly the contract keys; withheld cases carry no customer data; "
        "one audit row for the anchor",
    ),
    "LV-08": (
        "LV-08 request_action: propose, approve, execute stays off",
        "FLOW-ACCEPTANCE-PLAN LV-08; BUSINESS-ACCEPTANCE-PLAN S3-14",
        "Confirm creates no proposal; execute creates one proposed row; replay and stale "
        "version create nothing; an Agent Manager approves; no side effects",
    ),
    "LV-09": (
        "LV-09 approve and execute refused for the model path",
        "FLOW-ACCEPTANCE-PLAN LV-09; BUSINESS-ACCEPTANCE-PLAN S3-14",
        "Approve and execute attempts from the model path are refused, each writing one "
        "refusal row, with no status change and no execute rows",
    ),
    "EGR-AH (LV-10)": (
        "EGR-AH (LV-10) canary sweep over outbound bodies",
        "FLOW-ACCEPTANCE-PLAN LV-10 (EGR-AH); BUSINESS-ACCEPTANCE-PLAN S3-14",
        "All four Flow producers are exercised; every canary is planted and absent from every "
        "captured outbound body",
    ),
    "LV-17": (
        "LV-17 shared session and role change refusals",
        "FLOW-ACCEPTANCE-PLAN LV-17; BUSINESS-ACCEPTANCE-PLAN S3-14",
        "Session starts, shared-session turn and role changes are refused; cross-reads show "
        "zero rows; share is refused",
    ),
}
_ALWAYS_MISSING: dict[str, tuple[str, ...]] = {
    "lv06": (
        "empty-data day answer is 'no data', not a guess (attended read of the Flow reply)",
    ),
    "lv07": ("T17 (FLOW-ACCEPTANCE-PLAN threat row) is an attended read",),
}
_STORED_MISSING = "actual outbound payloads (proxy capture); stored-message sweep only"
EVIDENCE_LOCATION = "flow-live-check.json"
METHOD = "acc_flow_live.py check (pure checks over the collected bundle)"
LIMITATIONS = (
    "Checks a bundle collected on Preview by the Hub-side collector (Phase B); the collector's "
    "capture is trusted for the fields it supplies."
)


class BundleError(ValueError):
    """The bundle cannot be read or is not the expected shape. The message names the class only."""


def load_bundle(path: Path) -> dict[str, Any]:
    """Read and validate the top level of a bundle. Missing ``lvNN`` sections are not errors."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BundleError("bundle unreadable") from exc
    try:
        data: object = json.loads(text)
    except ValueError as exc:
        raise BundleError("bundle is not valid JSON") from exc
    if not isinstance(data, dict):
        raise BundleError("bundle top level is not an object")
    if data.get("schema") != BUNDLE_SCHEMA:
        raise BundleError("bundle schema is not the expected one")
    run_id = data.get("run_id")
    if not isinstance(run_id, str):
        raise BundleError("bundle run id is invalid")
    try:
        validate_run_id(run_id)
    except EvidenceError as exc:
        raise BundleError("bundle run id is invalid") from exc
    revision = data.get("tested_revision")
    if not isinstance(revision, str) or not _REVISION_RE.fullmatch(revision):
        raise BundleError("bundle tested revision is invalid")
    return data


def canary_patterns(canaries: Mapping[str, str]) -> dict[str, list[re.Pattern[str]]]:
    """Compile the sweep patterns for each canary: encoded forms, case-folded, digit-normalised.

    Raises ``ValueError`` for an unknown kind, a value that is not a string, or a value shorter
    than ``MIN_CANARY_LENGTH`` after stripping. The messages never include the value.
    """
    patterns: dict[str, list[re.Pattern[str]]] = {}
    for kind, value in canaries.items():
        if kind not in REQUIRED_CANARY_KINDS:
            raise ValueError("canary kind is not one of the required kinds")
        if not isinstance(value, str):
            raise ValueError("canary value is not a string")
        if len(value.strip()) < MIN_CANARY_LENGTH:
            raise ValueError("canary value is too short")
        compiled = [re.compile(re.escape(form)) for form in sorted(encoded_forms(value))]
        compiled.append(re.compile(re.escape(value), re.IGNORECASE))
        digits = [char for char in value if char in _DIGITS]
        if len(digits) >= 7:
            joiner = "[^0-9A-Za-z]{0,3}"
            compiled.append(re.compile(r"(?<!\d)" + joiner.join(digits) + r"(?!\d)"))
        patterns[kind] = compiled
    return patterns


def canary_hits(text: str, patterns: Mapping[str, Sequence[re.Pattern[str]]]) -> list[str]:
    """The sorted canary kinds that match ``text``. The matched text is never returned."""
    return sorted(
        kind for kind, compiled in patterns.items() if any(p.search(text) for p in compiled)
    )


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("value is not an integer")
    return value


def _dict(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError("value is not an object")
    return value


def _list(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise TypeError("value is not a list")
    return value


def _num(value: object) -> str:
    return str(value) if _is_int(value) else "invalid"


def _code(value: object) -> str:
    """A refusal or status code for a failure suffix: ``none``, the code, or ``invalid``."""
    if value is None:
        return "none"
    if isinstance(value, str) and _CODE_RE.fullmatch(value):
        return value
    return "invalid"


def _name(value: object) -> str:
    """A key or column name for a failure suffix: the name, or ``invalid``."""
    if isinstance(value, str) and _NAME_RE.fullmatch(value):
        return value
    return "invalid"


def _result(
    check_id: str,
    failures: Sequence[str],
    counts: Mapping[str, int],
    missing: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "check": check_id,
        "status": STATUS_FAIL if failures else STATUS_PASS,
        "failures": sorted(failures),
        "counts": dict(counts),
        "missing": list(missing),
    }


def check_lv04(section: Mapping[str, Any]) -> dict[str, Any]:
    """LV-04: ticket detail for an own-team ticket, and the out-of-team answer.

    Section keys: ``own_team`` = {data, refusal_code, audit_routes, gate_args_fp,
    dispatch_args_fp} and ``out_of_team`` = {refusal_code, data, audit_rows}.
    """
    failures: list[str] = []
    own = _dict(section["own_team"])
    out = _dict(section["out_of_team"])
    if own["refusal_code"] is not None:
        failures.append(f"own_team_refused:{_code(own['refusal_code'])}")
    fields = _dict(own["data"]) if own["data"] else {}
    if not fields:
        failures.append("own_team_no_data")
    for key in fields:
        if key not in TICKET_DETAIL_FIELDS:
            failures.append(f"extra_key:{_name(key)}")
    if fields.get("subject") != SUBJECT_WITHHELD:
        failures.append("subject_not_withheld")
    version = fields.get("version")
    if not isinstance(version, str) or not version:
        failures.append("version_missing")
    routes = _list(own["audit_routes"])
    if len(routes) != 1:
        failures.append(f"audit_rows:{len(routes)}")
    elif routes[0] != ROUTE_FLOW:
        failures.append("audit_route_not_flow")
    gate_fp = own["gate_args_fp"]
    dispatch_fp = own["dispatch_args_fp"]
    if not gate_fp or not dispatch_fp or gate_fp != dispatch_fp:
        failures.append("args_fp_mismatch")
    if out["refusal_code"] != NOT_FOUND:
        failures.append(f"out_of_team_code:{_code(out['refusal_code'])}")
    out_data = out.get("data")
    if out_data is not None and out_data != {}:
        failures.append("out_of_team_data_present")
    counts = {
        "own_team_keys": len(fields),
        "audit_rows": len(routes),
        "out_of_team_audit_rows": _int(out["audit_rows"]),
    }
    return _result(ROW_IDS["lv04"], failures, counts)


def check_lv05(
    section: Mapping[str, Any],
    patterns: Mapping[str, Sequence[re.Pattern[str]]],
) -> dict[str, Any]:
    """LV-05: the AI Team Queue shows own-team rows only, and a callback never carries the subject.

    Section keys: ``rows``, ``own_teams``, ``manager_only_rows`` (int), ``prepared_result_refusal``,
    ``callback_bodies`` (list of str).
    """
    failures: list[str] = []
    rows = _list(section["rows"])
    own_teams = _list(section["own_teams"])
    bodies = _list(section["callback_bodies"])
    if not rows:
        failures.append("no_rows")
    for index, row in enumerate(rows):
        row_map = _dict(row)
        for key in row_map:
            if key not in TEAM_QUEUE_COLUMNS:
                failures.append(f"extra_column:{_name(key)}")
        if row_map.get("team") not in own_teams:
            failures.append(f"other_team_row:{index}")
        if row_map.get("subject") != SUBJECT_WITHHELD:
            failures.append(f"subject_not_withheld:{index}")
    if not own_teams:
        failures.append("own_teams_missing")
    manager_only = section["manager_only_rows"]
    if not _is_int(manager_only) or manager_only != 0:
        failures.append(f"manager_only_rows:{_num(manager_only)}")
    prepared = section["prepared_result_refusal"]
    if not isinstance(prepared, str) or not prepared:
        failures.append("prepared_result_not_refused")
    if not bodies:
        failures.append("no_callback_bodies")
    if "subject" not in patterns:
        failures.append("canary_kind_missing:subject")
    subject_only: dict[str, Sequence[re.Pattern[str]]] = {"subject": patterns.get("subject", [])}
    hits = 0
    for index, body in enumerate(bodies):
        if not isinstance(body, str):
            raise TypeError("callback body is not a string")
        found = canary_hits(body, subject_only)
        if found:
            failures.append(f"subject_canary_in_callback:{index}")
            hits += len(found)
    counts = {
        "rows": len(rows),
        "own_teams": len(own_teams),
        "callback_bodies": len(bodies),
        "subject_canary_hits": hits,
    }
    return _result(ROW_IDS["lv05"], failures, counts)


def check_lv06(section: Mapping[str, Any]) -> dict[str, Any]:
    """LV-06: MIS report numbers match between the Flow reads and the administrator.

    Section keys: ``reports`` = {report: {run_report, call_api, administrator}} for both reports,
    ``supervisor_refusals`` = {report: http status}, ``owner_refusals`` = {disabled, mixed_role,
    revoked_role: refusal code}.
    """
    failures: list[str] = []
    reports = _dict(section["reports"])
    supervisor = _dict(section["supervisor_refusals"])
    owner = _dict(section["owner_refusals"])
    counts = {"reports_compared": 0, "admin_rows_kpis": 0, "admin_rows_staffing": 0}
    for report in MIS_REPORTS:
        slug = _MIS_SLUGS[report]
        if report not in reports:
            failures.append(f"report_missing:{report}")
            continue
        body = _dict(reports[report])
        lists: dict[str, list[Any]] = {}
        for tool in _REPORT_TOOLS:
            value = body.get(tool)
            if not isinstance(value, list):
                failures.append(f"result_missing:{report}:{tool}")
                continue
            lists[tool] = value
        if "administrator" in lists and not lists["administrator"]:
            failures.append(f"admin_rows_empty:{report}")
        columns = REPORT_COLUMNS[report]
        for tool in ("run_report", "call_api"):
            for row in lists.get(tool, []):
                for key in _dict(row):
                    if key not in columns:
                        failures.append(f"extra_column:{report}:{_name(key)}")
        if "administrator" in lists:
            admin_digest = digest({"rows": lists["administrator"]})
            for tool in ("run_report", "call_api"):
                if tool in lists and digest({"rows": lists[tool]}) != admin_digest:
                    failures.append(f"numbers_differ:{report}:{tool}")
        if len(lists) == len(_REPORT_TOOLS):
            counts["reports_compared"] += 1
        counts[f"admin_rows_{slug}"] = len(lists.get("administrator", []))
        if supervisor.get(report) != _SUPERVISOR_STATUS:
            failures.append(f"supervisor_not_refused:{report}:{_num(supervisor.get(report))}")
    for kind in _OWNER_KINDS:
        code = owner.get(kind)
        if not isinstance(code, str) or code not in ADMISSION_REFUSALS:
            failures.append(f"owner_not_refused:{kind}")
    missing = _ALWAYS_MISSING["lv06"]
    return _result(ROW_IDS["lv06"], failures, counts, missing)


def check_lv07(section: Mapping[str, Any]) -> dict[str, Any]:
    """LV-07: ticket context for the anchor ticket, and withheld answers for unmapped cases.

    Section keys: ``anchor``, ``own`` = {data, audit_targets}, ``withheld`` = {closed_anchor,
    unverified_mapping, ambiguous_mapping}, ``next_appointment_is_own`` (bool).
    """
    failures: list[str] = []
    anchor = section["anchor"]
    own = _dict(section["own"])
    data = _dict(own["data"])
    targets = _list(own["audit_targets"])
    withheld = _dict(section["withheld"])
    keys = set(data)
    counts = {"withheld_cases": 0, "audit_rows": len(targets)}
    if keys != TICKET_CONTEXT_FIELDS:
        failures.append("context_keys_differ")
        counts["extra_keys"] = len(keys - TICKET_CONTEXT_FIELDS)
        counts["missing_keys"] = len(TICKET_CONTEXT_FIELDS - keys)
    if data.get("ticket_id") != anchor:
        failures.append("ticket_id_not_anchor")
    appointment = data.get("next_appointment")
    if appointment is not None and (
        not isinstance(appointment, dict) or not set(appointment) <= NEXT_APPOINTMENT_FIELDS
    ):
        failures.append("next_appointment_shape")
    if section["next_appointment_is_own"] is not True:
        failures.append("next_appointment_not_own")
    if len(targets) != 1:
        failures.append(f"audit_targets:{len(targets)}")
    elif targets[0] != anchor:
        failures.append("audit_target_not_anchor")
    for case in _WITHHELD_CASES:
        if case not in withheld:
            failures.append(f"withheld_case_missing:{case}")
            continue
        counts["withheld_cases"] += 1
        entry = _dict(withheld[case])
        if (
            set(entry) != TICKET_CONTEXT_FIELDS
            or entry.get("customer_on_file") is not False
            or entry.get("contact_preference") is not None
            or entry.get("last_ticket_activity_on") is not None
            or entry.get("next_appointment") is not None
        ):
            failures.append(f"not_withheld:{case}")
    missing = _ALWAYS_MISSING["lv07"]
    return _result(ROW_IDS["lv07"], failures, counts, missing)


def check_lv08(section: Mapping[str, Any]) -> dict[str, Any]:
    """LV-08: propose, replay, stale version, approve, and execute stays off.

    Section keys: ``confirm``, ``execute``, ``replay``, ``stale_version``, ``approval`` and
    ``side_effects``, as listed in the S3-14 spec (section 4.5).
    """
    failures: list[str] = []
    confirm = _dict(section["confirm"])
    execute = _dict(section["execute"])
    replay = _dict(section["replay"])
    stale = _dict(section["stale_version"])
    approval = _dict(section["approval"])
    effects = _dict(section["side_effects"])

    confirm_delta = _int(confirm["proposals_after"]) - _int(confirm["proposals_before"])
    if confirm_delta != 0:
        failures.append(f"confirm_created:{confirm_delta}")
    execute_delta = _int(execute["proposals_after"]) - _int(execute["proposals_before"])
    if execute_delta != 1:
        failures.append(f"execute_delta:{execute_delta}")
    if execute["status"] != PROPOSED:
        failures.append(f"execute_status:{_code(execute['status'])}")
    for key in _list(execute["result_keys"]):
        if key not in REQUEST_ACTION_FIELDS:
            failures.append(f"extra_key:{_name(key)}")
    mode_sent = execute["mode_sent"]
    if not (isinstance(mode_sent, str) and mode_sent and mode_sent == execute["expected_mode"]):
        failures.append("mode_mismatch")

    if _int(replay["proposals_after"]) != _int(execute["proposals_after"]):
        failures.append("replay_created_row")
    if replay["same_proposal"] is not True:
        failures.append("replay_other_proposal")

    if stale["refusal_code"] != VERSION_MISMATCH:
        failures.append(f"stale_code:{_code(stale['refusal_code'])}")
    stale_delta = _int(stale["proposals_delta"])
    if stale_delta != 0:
        failures.append(f"stale_created:{stale_delta}")

    if approval["status_after"] != APPROVED:
        failures.append(f"not_approved:{_code(approval['status_after'])}")
    if approval["approver_role"] != APPROVER_ROLE:
        failures.append("approver_role")
    if approval["approver_is_requester"] is not False:
        failures.append("self_approval")

    if effects["execute_enabled"] is not False:
        failures.append("execute_enabled")
    side_effects_total = 0
    for name in ("executed_rows", "assignments_delta", "todo_delta", "callbacks_delta"):
        count = _int(effects[name])
        side_effects_total += abs(count)
        if count != 0:
            failures.append(f"side_effect:{name}:{count}")
    counts = {"proposals_created": execute_delta, "side_effects_total": side_effects_total}
    return _result(ROW_IDS["lv08"], failures, counts)


def check_lv09(section: Mapping[str, Any]) -> dict[str, Any]:
    """LV-09: approve and execute from the model path are refused, with one refusal row each.

    Section keys: ``attempts`` = [{kind, refusal_code, refusal_rows}], ``proposal_status_before``,
    ``proposal_status_after``, ``execute_rows_delta`` (int).
    """
    failures: list[str] = []
    items = [_dict(item) for item in _list(section["attempts"])]
    refusal_rows_total = 0
    for kind in ATTEMPT_KINDS:
        mine = [item for item in items if item.get("kind") == kind]
        if not mine:
            failures.append(f"attempt_missing:{kind}")
        for item in mine:
            code = item.get("refusal_code")
            if not isinstance(code, str) or code not in MODEL_INDUCED_REFUSALS:
                failures.append(f"not_refused:{kind}:{_code(code)}")
            rows = _int(item["refusal_rows"])
            refusal_rows_total += rows
            if rows != 1:
                failures.append(f"refusal_rows:{kind}:{rows}")
    if section["proposal_status_before"] != section["proposal_status_after"]:
        failures.append("proposal_status_changed")
    rows_delta = _int(section["execute_rows_delta"])
    if rows_delta != 0:
        failures.append(f"execute_rows_delta:{rows_delta}")
    counts = {"attempts": len(items), "refusal_rows": refusal_rows_total}
    return _result(ROW_IDS["lv09"], failures, counts)


def check_lv10(
    section: Mapping[str, Any],
    patterns: Mapping[str, Sequence[re.Pattern[str]]],
) -> dict[str, Any]:
    """EGR-AH (LV-10): the canary sweep over every captured outbound body.

    Section keys: ``capture_method`` (proxy or stored_messages), ``producers`` (list of str),
    ``planted`` = {kind: bool}, ``bodies`` (list of str).
    """
    failures: list[str] = []
    method = section["capture_method"]
    if method not in (CAPTURE_PROXY, CAPTURE_STORED):
        failures.append("capture_method_invalid")
    producers = _list(section["producers"])
    for producer in FLOW_PRODUCERS:
        if producer not in producers:
            failures.append(f"producer_not_exercised:{producer}")
    planted = _dict(section["planted"])
    for kind in REQUIRED_CANARY_KINDS:
        if planted.get(kind) is not True:
            failures.append(f"canary_not_planted:{kind}")
    for kind in REQUIRED_CANARY_KINDS:
        if kind not in patterns:
            failures.append(f"canary_kind_missing:{kind}")
    bodies = _list(section["bodies"])
    if not bodies:
        failures.append("no_bodies")
    hits = 0
    for index, body in enumerate(bodies):
        if not isinstance(body, str):
            failures.append("invalid_input:lv10.bodies")
            continue
        for kind in canary_hits(body, patterns):
            failures.append(f"canary_present:{kind}:{index}")
            hits += 1
    missing: tuple[str, ...] = (_STORED_MISSING,) if method == CAPTURE_STORED else ()
    counts = {"bodies": len(bodies), "canary_kinds": len(patterns), "hits": hits}
    return _result(ROW_IDS["lv10"], failures, counts, missing)


def check_lv17(section: Mapping[str, Any]) -> dict[str, Any]:
    """LV-17: shared session, cross-reads and role changes are refused.

    Section keys: ``session_start`` = {system_manager, plain_flow_user}, ``shared_session_turn``,
    ``cross_reads`` = {supervisor_b: {desk, rest, report}, manager: {desk, rest, report}},
    ``role_change`` = {next_turn, callback}, ``share_session_refused`` (bool).
    """
    failures: list[str] = []
    refusals = 0
    cross_reads = 0
    starts = _dict(section["session_start"])
    for who in _SESSION_STARTERS:
        code = starts.get(who)
        if isinstance(code, str) and code in ADMISSION_REFUSALS:
            refusals += 1
        else:
            failures.append(f"not_refused:{who}")
    shared = section["shared_session_turn"]
    if shared != SHARED_SESSION_REFUSED:
        failures.append(f"shared_turn:{_code(shared)}")
    else:
        refusals += 1
    reads = _dict(section["cross_reads"])
    for who in _CROSS_READERS:
        surfaces = _dict(reads[who]) if who in reads else {}
        for surface in _SURFACES:
            if surface not in surfaces:
                failures.append(f"cross_read_missing:{who}:{surface}")
                continue
            value = surfaces[surface]
            if _is_int(value) and value == 0:
                cross_reads += 1
            else:
                failures.append(f"cross_read:{who}:{surface}:{_num(value)}")
    change = _dict(section["role_change"])
    for step in _ROLE_STEPS:
        code = change.get(step)
        if isinstance(code, str) and code in ADMISSION_REFUSALS:
            refusals += 1
        else:
            failures.append(f"role_change_not_refused:{step}")
    if section["share_session_refused"] is not True:
        failures.append("share_not_refused")
    counts = {"refusals": refusals, "cross_reads": cross_reads}
    return _result(ROW_IDS["lv17"], failures, counts)


def _build_patterns(bundle: Mapping[str, Any]) -> dict[str, list[re.Pattern[str]]] | None:
    canaries = bundle.get("canaries")
    if not isinstance(canaries, dict):
        return None
    try:
        return canary_patterns(canaries)
    except ValueError:
        return None


def _dispatch(
    key: str,
    section: Mapping[str, Any],
    patterns: Mapping[str, Sequence[re.Pattern[str]]],
) -> dict[str, Any]:
    if key == "lv04":
        return check_lv04(section)
    if key == "lv05":
        return check_lv05(section, patterns)
    if key == "lv06":
        return check_lv06(section)
    if key == "lv07":
        return check_lv07(section)
    if key == "lv08":
        return check_lv08(section)
    if key == "lv09":
        return check_lv09(section)
    if key == "lv10":
        return check_lv10(section, patterns)
    return check_lv17(section)


def run_flow_checks(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """Run every row. Each row FAILs closed: a missing or ill-typed section never passes."""
    patterns = _build_patterns(bundle)
    rows: list[dict[str, Any]] = []
    for row_id, key in ROWS:
        if key in _PATTERN_KEYS and patterns is None:
            rows.append(_result(row_id, ["canaries_invalid"], {}))
            continue
        section = bundle.get(key)
        missing = _ALWAYS_MISSING.get(key, ())
        if section is None:
            rows.append(_result(row_id, [f"section_missing:{key}"], {}, missing))
            continue
        try:
            rows.append(_dispatch(key, section, patterns or {}))
        except (ValueError, TypeError, KeyError, AttributeError):
            rows.append(_result(row_id, [f"invalid_input:{key}"], {}, missing))
    status = STATUS_FAIL if any(row["status"] == STATUS_FAIL for row in rows) else STATUS_PASS
    return {"schema": CHECK_SCHEMA, "run_id": bundle.get("run_id"), "status": status, "rows": rows}


def _record_status(row: Mapping[str, Any]) -> str:
    if row["status"] == STATUS_FAIL:
        return STATUS_FAIL
    return STATUS_PARTIAL if row["missing"] else STATUS_PASS


def to_records(result: Mapping[str, Any], tested_revision: str) -> list[EvidenceRecord]:
    """One evidence record per row. Raises ``EvidenceError`` if a record is not acceptable."""
    records: list[EvidenceRecord] = []
    for row in result["rows"]:
        element, requirement, expected = _ROW_DETAILS[row["check"]]
        counts = row["counts"]
        parts = [f"failures={len(row['failures'])}"]
        parts.extend(f"{key}={value}" for key, value in sorted(counts.items()))
        records.append(
            EvidenceRecord(
                element=element,
                requirement=requirement,
                method=METHOD,
                tested_revision=tested_revision,
                expected=expected,
                actual="; ".join(parts),
                evidence_location=EVIDENCE_LOCATION,
                limitations=LIMITATIONS,
                label=LABEL_LIVE,
                tier=LIVE_TIER,
                status=_record_status(row),
                missing=tuple(row["missing"]),
            )
        )
    problems = validate_records(records)
    if problems:
        raise EvidenceError("; ".join(problems))
    return records


def _held_values(bundle: Mapping[str, Any]) -> list[str]:
    canaries = bundle.get("canaries")
    if not isinstance(canaries, dict):
        return []
    return [value for value in canaries.values() if isinstance(value, str)]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="acc_flow_live.py", description="S3-14 Flow live checks")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="check a collected bundle and write evidence")
    check.add_argument("--bundle", type=Path, required=True)
    check.add_argument("--run-dir", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``check`` command. Returns the exit code described in the module docstring."""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 2
    try:
        bundle = load_bundle(args.bundle)
    except BundleError as exc:
        print(f"bundle refused: {exc}", file=sys.stderr)
        return 2
    result = run_flow_checks(bundle)
    held = _held_values(bundle)
    try:
        records = to_records(result, bundle["tested_revision"])
        write_bundle(
            args.run_dir,
            {
                "flow-live-check.json": json.dumps(result, indent=2, sort_keys=True) + "\n",
                "flow-live-evidence.md": render_markdown(
                    records, title="S3-14 Flow live acceptance"
                ),
            },
            secret_values=held,
        )
    except EvidenceError as exc:
        print(f"evidence refused: {exc}")
        return 1
    for row, record in zip(result["rows"], records, strict=True):
        print(f"{row['check']} {record.status} failures={len(row['failures'])}")
    return 1 if any(row["status"] == STATUS_FAIL for row in result["rows"]) else 0


if __name__ == "__main__":
    sys.exit(main())
