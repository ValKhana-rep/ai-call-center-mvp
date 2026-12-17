"""Council D2 pilot agent (C11-C14): the server-side policy in
``apps/ai_call_center/ai_call_center/flow_pilot_policy.py``.

The module has no Frappe import, so the root suite loads it directly by path (the same way
``test_ci_frappe_shards`` loads its script). The Frappe side (``apps/.../tests/test_flow_pilot.py``)
checks that these constants equal the ACC
names and that the installed agent matches this policy.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO / "apps" / "ai_call_center" / "ai_call_center" / "flow_pilot_policy.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("flow_pilot_policy", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


policy = _load()
AGENT = policy.MANAGEMENT_AGENT
TICKET_DETAIL = "ai_call_center.api.management_read.ticket_detail"
REQUEST_ACTION = "ai_call_center.api.management.request_action"
TEAM_QUEUE = "AI Team Queue"
APPROVE = "ai_call_center.api.management.approve_action"
EXECUTE = "ai_call_center.api.management.execute_action"
ALL_TOOLS = ("call_api", "run_report")


def _call(method: str, args: dict[str, object] | None = None) -> dict[str, object]:
    return {"method": method, "args": args or {}}


def _report(name: str, **filters: object) -> dict[str, object]:
    return {"report_name": name, "filters": dict(filters)}


# --- the pilot set (C14) --------------------------------------------------------------------------


def test_exactly_one_pilot_agent_the_management_assistant() -> None:
    assert set(policy.PILOT_AGENTS) == {"ACC Management Assistant"}


def test_the_pilot_agent_has_exactly_the_two_nod_roles() -> None:
    """T10: the two Nod record roles (``NOD_RECORD_ROLES``), in order; no ``role``."""
    spec = policy.PILOT_AGENTS[AGENT]
    assert spec["roles"] == ("AI Team Supervisor", "AI Operations Manager")
    assert "role" not in spec


def test_no_pilot_target_is_approve_or_execute() -> None:
    for spec in policy.PILOT_AGENTS.values():
        assert APPROVE not in spec["targets"]
        assert EXECUTE not in spec["targets"]


def test_the_pilot_agent_targets_are_the_flow_targets_and_every_report() -> None:
    """T10: the four ``FLOW_TARGETS`` and the three ACC reports."""
    spec = policy.PILOT_AGENTS[AGENT]
    assert spec["targets"] == frozenset(
        {policy.QUERY_REPORT, TICKET_DETAIL, policy.TICKET_CONTEXT, REQUEST_ACTION}
    )
    assert spec["reports"] == frozenset({TEAM_QUEUE, policy.OPERATIONS_KPIS, policy.STAFFING})
    assert policy.TEAM_QUEUE == TEAM_QUEUE


def test_the_policy_constants_equal_the_acc_names() -> None:
    assert policy.TICKET_DETAIL == TICKET_DETAIL
    assert policy.TICKET_CONTEXT == "ai_call_center.api.management_read.ticket_context"
    assert policy.REQUEST_ACTION == REQUEST_ACTION
    for name in ("SUPERVISOR_AGENT", "MIS_AGENT"):  # there is one agent only
        assert not hasattr(policy, name), name


def test_the_policy_labels_the_pilot_restrictions_as_temporary() -> None:
    doc = " ".join((policy.__doc__ or "").split())
    assert "Pilot: temporary restrictions" in doc
    assert (
        "ticket detail, propose action, customer and booking reads run on the Flow transport"
        in doc
    )
    assert "the Nod client was retired on 2026-12-10 and this assistant replaces it" in doc
    assert "NOT the target end state" in doc


# --- Ask only (C14) -------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["Auto", "Auto-approve", "ask", "", None])
def test_every_mode_but_exact_ask_is_refused_for_the_pilot_agent(mode: str | None) -> None:
    assert (
        policy.refusal(AGENT, mode, "call_api", _call(policy.QUERY_REPORT))
        == "flow_pilot_ask_required"
    )


def test_ask_passes_the_kpi_report_through_call_api() -> None:
    args = _call(policy.QUERY_REPORT, _report(policy.OPERATIONS_KPIS, from_date="2026-12-01"))
    assert policy.refusal(AGENT, "Ask", "call_api", args) is None


def test_ask_passes_the_staffing_report_through_run_report() -> None:
    assert policy.refusal(AGENT, "Ask", "run_report", _report(policy.STAFFING)) is None


# --- fixed targets and reports --------------------------------------------------------------------


@pytest.mark.parametrize("method", [APPROVE, EXECUTE])
def test_approve_and_execute_are_refused(method: str) -> None:
    assert (
        policy.refusal(AGENT, "Ask", "call_api", _call(method)) == "flow_pilot_target_not_allowed"
    )


def test_the_agent_reaches_ticket_detail_and_request_action_in_ask_only() -> None:
    for method in (TICKET_DETAIL, REQUEST_ACTION):
        assert policy.refusal(AGENT, "Ask", "call_api", _call(method)) is None
        for mode in ("Auto", "Auto-approve", None):
            assert (
                policy.refusal(AGENT, mode, "call_api", _call(method)) == "flow_pilot_ask_required"
            )


def test_ask_passes_the_team_queue_through_both_report_paths() -> None:
    queue = _report(TEAM_QUEUE, team="Billing", status_category="Open")
    assert policy.refusal(AGENT, "Ask", "run_report", queue) is None
    assert policy.refusal(AGENT, "Ask", "call_api", _call(policy.QUERY_REPORT, queue)) is None


@pytest.mark.parametrize("mode", ["Auto", "Auto-approve", None])
def test_the_team_queue_is_refused_outside_ask(mode: str | None) -> None:
    queue = _report(TEAM_QUEUE)
    assert policy.refusal(AGENT, mode, "run_report", queue) == "flow_pilot_ask_required"
    assert (
        policy.refusal(AGENT, mode, "call_api", _call(policy.QUERY_REPORT, queue))
        == "flow_pilot_ask_required"
    )


def test_a_report_outside_the_pilot_set_is_still_refused() -> None:
    other = _report("AI Action Log")
    assert policy.refusal(AGENT, "Ask", "run_report", other) == "flow_pilot_report_not_allowed"
    assert (
        policy.refusal(AGENT, "Ask", "call_api", _call(policy.QUERY_REPORT, other))
        == "flow_pilot_report_not_allowed"
    )


@pytest.mark.parametrize(
    "tool",
    [
        "create",
        "update",
        "delete",
        "execute",
        "run_action",
        "read_records",
        "describe",
        "search_knowledge",
        "subagent",
        "read",
        "web_fetch",
        "load_skill",
    ],
)
def test_every_other_tool_is_refused_for_the_pilot_agent(tool: str) -> None:
    assert policy.refusal(AGENT, "Ask", tool, {}) == "flow_pilot_tool_not_allowed"


# --- malformed input is refused, never raised -----------------------------------------------------


def test_call_api_without_a_dict_is_refused() -> None:
    assert policy.refusal(AGENT, "Ask", "call_api", None) == "flow_arguments_invalid"
    assert policy.refusal(AGENT, "Ask", "call_api", ["x"]) == "flow_arguments_invalid"


def test_an_unhashable_method_is_refused_not_raised() -> None:
    assert policy.refusal(AGENT, "Ask", "call_api", {"method": [policy.QUERY_REPORT]}) == (
        "flow_pilot_target_not_allowed"
    )


def test_an_unhashable_report_name_is_refused_not_raised() -> None:
    assert policy.refusal(AGENT, "Ask", "run_report", {"report_name": [policy.STAFFING]}) == (
        "flow_pilot_report_not_allowed"
    )


def test_a_query_report_with_no_report_is_refused() -> None:
    assert (
        policy.refusal(AGENT, "Ask", "call_api", {"method": policy.QUERY_REPORT})
        == "flow_pilot_report_not_allowed"
    )


# --- not a pilot agent ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "agent",
    [
        None,
        "",
        "Assistant",
        "ACC Management Assistant 2",
        "ACC Supervisor Assistant",
        "ACC MIS DSS Assistant",
    ],
)
def test_a_session_that_is_not_the_pilot_agent_is_left_to_the_acc_allowlist(
    agent: str | None,
) -> None:
    assert policy.refusal(agent, "Auto", "execute", {}) is None
    assert policy.refusal(agent, None, "call_api", _call(APPROVE)) is None


def test_the_runtime_tool_names_are_the_builtin_slugs() -> None:
    assert ALL_TOOLS == (policy.CALL_TOOL, policy.REPORT_TOOL)


# --- the pinned OpenRouter route (owner directive 2026-12-10) ---------------------------

DEFAULT_ID = "custom_openai/anthropic/claude-haiku-5.5"
FALLBACK_ID = "custom_openai/openai/gpt-oss-120b"
OPENROUTER = "https://openrouter.ai/api/v1"


def _facts(**changes: object) -> dict[str, object]:
    facts: dict[str, object] = {
        "enabled": 1,
        "model_id": DEFAULT_ID,
        "provider": "custom_openai",
        "base_url": OPENROUTER,
        "has_api_key": False,
        "provider_enabled": 1,
        "provider_base_url": OPENROUTER,
    }
    facts.update(changes)
    return facts


def test_the_approved_models_are_the_default_and_the_one_fallback() -> None:
    assert policy.DEFAULT_MODEL == "anthropic/claude-haiku-5.5"
    assert policy.FALLBACK_MODEL == "openai/gpt-oss-120b"
    assert policy.APPROVED_OPENROUTER_MODELS == (policy.DEFAULT_MODEL, policy.FALLBACK_MODEL)
    assert frozenset({DEFAULT_ID, FALLBACK_ID}) == policy.APPROVED_MODEL_IDS
    assert policy.OPENROUTER_BASE_URL == OPENROUTER


def test_flow_stores_the_prefixed_id_and_the_prefix_is_idempotent() -> None:
    assert policy.canonical_model_id("anthropic/claude-haiku-5.5") == DEFAULT_ID
    assert policy.canonical_model_id(DEFAULT_ID) == DEFAULT_ID


@pytest.mark.parametrize("model_id", [DEFAULT_ID, FALLBACK_ID])
def test_the_pinned_route_passes(model_id: str) -> None:
    assert policy.model_refusal(_facts(model_id=model_id)) is None
    assert (
        policy.model_refusal(_facts(base_url=OPENROUTER + "/", provider_base_url=f" {OPENROUTER} "))
        is None
    )


@pytest.mark.parametrize(
    "model_id",
    [
        "anthropic/claude-haiku-5.5",  # the bare id is not what Flow stores
        "custom_openai/google/gemini-3.1-flash-lite",
        "custom_openai/anthropic/claude-haiku-5.5:free",
        "ollama/qwen3",
        "openrouter/anthropic/claude-haiku-5.5",
        "",
        None,
    ],
)
def test_any_other_model_id_is_refused(model_id: str | None) -> None:
    assert policy.model_refusal(_facts(model_id=model_id)) == "flow_pilot_model_not_approved"


def test_a_different_provider_or_a_disabled_or_missing_model_is_refused() -> None:
    assert policy.model_refusal(_facts(provider="openrouter")) == "flow_pilot_model_not_approved"
    assert policy.model_refusal(_facts(provider=None)) == "flow_pilot_model_not_approved"
    assert policy.model_refusal(_facts(enabled=0)) == "flow_pilot_model_not_approved"
    assert policy.model_refusal(None) == "flow_pilot_model_not_approved"
    assert policy.model_refusal({}) == "flow_pilot_model_not_approved"


@pytest.mark.parametrize(
    "changes",
    [
        {"base_url": None},
        {"base_url": ""},
        {"base_url": "https://example.test/v1"},
        {"base_url": "http://openrouter.ai/api/v1"},
        {"base_url": "https://openrouter.ai/api/v1.evil.test"},
        {"base_url": "http://localhost:11434/v1"},
        {"base_url": 7},
        {"has_api_key": True},  # a key on the model beats the provider's key
        {"provider_enabled": 0},
        {"provider_base_url": None},
        {"provider_base_url": "https://example.test/v1"},
    ],
)
def test_a_route_that_is_not_openrouter_or_has_its_own_key_is_refused(
    changes: dict[str, object],
) -> None:
    assert policy.model_refusal(_facts(**changes)) == "flow_pilot_endpoint_not_pinned"


def test_the_approved_ids_in_the_guard_equal_the_policy() -> None:
    """flow_guard.py holds literal strings (read by ast); they must equal the policy."""
    import ast

    guard = (MODULE_PATH.parent / "flow_guard.py").read_text(encoding="utf-8")
    values: dict[str, frozenset[str]] = {}
    for node in ast.parse(guard).body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in {"FLOW_ALLOWED_AGENTS", "FLOW_APPROVED_MODELS"}
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.args[0], ast.Set)
        ):
            values[node.target.id] = frozenset(ast.literal_eval(m) for m in node.value.args[0].elts)
    assert values["FLOW_ALLOWED_AGENTS"] == frozenset(policy.PILOT_AGENTS)
    assert values["FLOW_APPROVED_MODELS"] == policy.APPROVED_MODEL_IDS


# --- no keys, no local inference, no fixtures ------------------


def _tracked_text_files() -> list[Path]:
    suffixes = {".py", ".json", ".md", ".txt", ".yml", ".yaml", ".toml", ".sh", ".env", ".cfg"}
    skipped = {".git", ".venv", "node_modules", "__pycache__"}
    return [
        path
        for path in REPO.rglob("*")
        if path.is_file() and path.suffix in suffixes and not skipped & set(path.parts)
    ]


def test_no_provider_key_is_kept_in_the_repository() -> None:
    """The OpenRouter key lives only in Frappe's Password field, never in a file."""
    import re

    openrouter_key = re.compile("s" + "k-or-[A-Za-z0-9_-]{10,}")
    provider_key = re.compile("s" + "k-[A-Za-z0-9]{32,}")
    offenders = []
    for path in _tracked_text_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        if openrouter_key.search(text) or provider_key.search(text):
            offenders.append(str(path.relative_to(REPO)))
    assert offenders == []


def test_no_fixture_ships_a_flow_provider_model_or_key() -> None:
    """Flow Provider and Flow Model rows (with cached keys) are never shipped as fixtures."""
    hooks = (MODULE_PATH.parent / "hooks.py").read_text(encoding="utf-8")
    assert "Flow Provider" not in hooks.split("doc_events", 1)[0]
    app = MODULE_PATH.parent
    for path in app.rglob("fixtures/*.json"):
        text = path.read_text(encoding="utf-8")
        assert "Flow Provider" not in text and "Flow Model" not in text, path


def test_the_pilot_installer_has_no_local_inference_and_never_activates_the_assistant() -> None:
    source = (MODULE_PATH.parent / "flow_pilot.py").read_text(encoding="utf-8")
    lowered = source.lower()
    for other in ("ollama", "qwen", "11434", "localhost", "127.0.0.1"):
        assert other not in lowered, other
    # the pilot model is inserted disabled and enabled afterwards (see _upsert_model)
    assert "Inserted disabled: FlowModel.after_insert" in source
    assert source.index('{**values, "enabled": 0}') < source.index("doc.enabled = 1")
    assert "ASSISTANT_AGENT" in source


# --- round 3: System Manager self-grant control (docs/12 §2.7) ---
PILOT = "pilot.one@example.test"
PILOT_ROLES = ["AI Operations Manager", "Flow User"]


def test_the_allowlist_parses_a_list_or_a_comma_string_and_fails_closed() -> None:
    assert policy.pilot_accounts([PILOT, " b@example.test ", "", None, 7]) == {
        PILOT,
        "b@example.test",
    }
    assert policy.pilot_accounts(f"{PILOT}, b@example.test,,") == {PILOT, "b@example.test"}
    raws: tuple[object, ...] = (None, "", "  ,  ", [], (), {}, 5, True, {PILOT: 1})
    for raw in raws:
        assert policy.pilot_accounts(raw) == frozenset(), raw


def test_an_allowlisted_plain_pilot_is_admitted() -> None:
    """Positive control: the rule is not a blanket refusal."""
    allow = policy.pilot_accounts([PILOT])
    assert policy.account_refusal(PILOT, PILOT_ROLES, allow) is False
    assert policy.account_refusal(PILOT, [], allow) is False  # roles are the caller's other check


def test_a_pilot_who_is_not_allowlisted_is_refused() -> None:
    allow = policy.pilot_accounts([PILOT])
    assert policy.account_refusal("other@example.test", PILOT_ROLES, allow) is True
    assert policy.account_refusal(PILOT.upper(), PILOT_ROLES, allow) is True  # exact names only


def test_an_allowlisted_system_manager_is_refused() -> None:
    allow = policy.pilot_accounts([PILOT])
    assert policy.account_refusal(PILOT, [*PILOT_ROLES, "System Manager"], allow) is True
    assert policy.account_refusal(PILOT, ["System Manager"], allow) is True


def test_administrator_and_guest_are_refused_even_when_allowlisted_and_holding_every_role() -> None:
    allow = policy.pilot_accounts(["Administrator", "Guest"])
    for owner in ("Administrator", "Guest"):
        assert policy.account_refusal(owner, PILOT_ROLES, allow) is True
    assert (
        policy.account_refusal(
            PILOT, [*PILOT_ROLES, "Administrator"], policy.pilot_accounts([PILOT])
        )
        is True
    )


def test_an_empty_allowlist_refuses_everyone() -> None:
    for owner in (PILOT, "Administrator", "x@example.test", "", None):
        assert policy.account_refusal(owner, PILOT_ROLES, frozenset()) is True
    assert policy.account_refusal(PILOT, PILOT_ROLES, policy.pilot_accounts(None)) is True


def test_the_guard_applies_the_allowlist_and_lists_system_manager_holders() -> None:
    source = (MODULE_PATH.parent / "flow_guard.py").read_text(encoding="utf-8")
    assert "flow_pilot_policy.account_refusal(owner, held, allowlist)" in source
    assert "flow_pilot_policy.PILOT_ACCOUNTS_KEY" in source
    assert '"flow_system_manager_pilot_holders": _system_manager_pilot_holders()' in source
    assert policy.PILOT_ACCOUNTS_KEY == "ai_call_center_flow_pilot_accounts"


# --- round 3: ticket subject placeholder (Council C-2) ---
def test_the_subject_is_withheld_and_the_input_is_untouched() -> None:
    rows = [
        {"ticket": "T-1", "subject": "Call back Jane Doe about her fence", "priority": "High"},
        {"ticket": "T-2", "subject": "", "priority": "Low"},
        {"ticket": "T-3", "priority": "Low"},  # no readable subject: nothing is added
    ]
    before = [dict(row) for row in rows]
    out = policy.withhold_subjects(rows)
    assert [r.get("subject") for r in out] == [
        policy.SUBJECT_PLACEHOLDER,
        policy.SUBJECT_PLACEHOLDER,
        None,
    ]
    assert "subject" not in out[2]
    assert "Jane Doe" not in str(out)
    assert [r["ticket"] for r in out] == ["T-1", "T-2", "T-3"] and out[0]["priority"] == "High"
    assert rows == before
    assert policy.withhold_subjects([]) == [] and policy.withhold_subjects(None) == []


def test_the_report_withholds_subjects_only_for_a_flow_origin_call() -> None:
    source = (
        MODULE_PATH.parent / "ai_call_center" / "report" / "ai_team_queue" / "ai_team_queue.py"
    ).read_text(encoding="utf-8")
    flow_branch = "if flow_guard.is_flow_origin():\n\t\t# Council C-2"
    assert flow_branch in source
    assert "rows = flow_pilot_policy.withhold_subjects(rows)" in source
    # the withholding sits in execute (the served result), after queue_rows, before the return
    execute = source.split("def execute(", 1)[1].split("\n\n\n", 1)[0]
    assert (
        execute.index("queue_rows(")
        < execute.index("is_flow_origin")
        < execute.index("return columns")
    )
    assert (
        "withhold_subjects" not in source.split("def execute(", 1)[0].split("def queue_rows(", 1)[1]
    )


# --- round 4: extra params, helper and embedding models, pin drift, prepared reports ---


@pytest.mark.parametrize(
    "raw",
    [
        '{"model": "openai/other"}',
        {"api_base": "https://example.test/v1"},
        '{"base_url": "https://example.test/v1"}',
        {"api_key": "x"},
        {"temperature": 0.2},  # the allowlist is empty on purpose: even a harmless key is refused
        '{"provider": {"zdr": true}}',
        "not json",
        '["model"]',
        "7",
        7,
        ["model"],
    ],
)
def test_any_extra_param_is_refused_for_an_approved_model(raw: object) -> None:
    assert frozenset() == policy.ALLOWED_EXTRA_PARAMS
    assert policy.extra_params_refusal(raw) == "flow_pilot_extra_params_refused"
    assert policy.model_refusal(_facts(extra_params=raw)) == "flow_pilot_extra_params_refused"


@pytest.mark.parametrize("raw", [None, "", "   ", "{}", {}])
def test_empty_extra_params_pass(raw: object) -> None:
    assert policy.extra_params_refusal(raw) is None
    assert policy.model_refusal(_facts(extra_params=raw)) is None


def test_a_key_that_could_override_the_route_can_never_be_allowed() -> None:
    forbidden = {"model", "api_base", "base_url", "api_key"}
    assert not forbidden & set(policy.ALLOWED_EXTRA_PARAMS)


def test_the_helper_and_embedding_models_must_be_empty() -> None:
    assert policy.aux_model_refusal(None, None) is None
    assert policy.aux_model_refusal("", "") is None
    assert policy.aux_model_refusal("Helper", None) == "flow_pilot_helper_model_set"
    assert policy.aux_model_refusal(None, "Embed") == "flow_pilot_embedding_model_set"
    assert policy.aux_model_refusal("Helper", "Embed") == "flow_pilot_helper_model_set"


def test_a_row_modified_after_the_session_started_is_refused() -> None:
    from datetime import datetime

    created = datetime(2026, 12, 10, 10, 0, 0)
    older, newer = datetime(2026, 12, 10, 9, 0, 0), datetime(2026, 12, 10, 11, 0, 0)
    assert policy.model_refusal(_facts(modified=older, provider_modified=older), created) is None
    assert policy.model_refusal(_facts(modified=None), created) is None
    for changes in ({"modified": newer}, {"provider_modified": newer}):
        assert (
            policy.model_refusal(_facts(**changes), created) == "flow_pilot_model_changed_since_pin"
        )
    # No session creation time (the pin at insert itself): only the current route is checked.
    assert policy.model_refusal(_facts(modified=newer)) is None


def test_the_report_name_is_read_from_both_report_paths() -> None:
    assert policy.report_name_of("run_report", {"report_name": TEAM_QUEUE}) == TEAM_QUEUE
    call = _call(policy.QUERY_REPORT, {"report_name": TEAM_QUEUE})
    assert policy.report_name_of("call_api", call) == TEAM_QUEUE
    assert policy.report_name_of("call_api", {"method": policy.QUERY_REPORT}) is None
    assert policy.report_name_of("call_api", "x") is None
    assert policy.report_name_of("run_report", {"report_name": ["x"]}) is None
