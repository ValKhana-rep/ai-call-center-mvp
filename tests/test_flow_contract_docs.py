"""docs/12 §2.7 (Frappe Flow origin controls) states what the code does, and holds the Flow pilot.

PR #45 review round 1: the contract said the callback gate refuses daemon-side Flow tools, which it
cannot see. These static checks bind the contract text and the hook registration to what
``flow_guard`` enforces, so the claim and the code cannot drift apart. The behaviour itself is
tested on a Frappe site (``test_flow_guard.py``).
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "12_IMPLEMENTATION_CONTRACT_DETAILS.md"
HOOKS = ROOT / "apps" / "ai_call_center" / "ai_call_center" / "hooks.py"
GUARD = ROOT / "apps" / "ai_call_center" / "ai_call_center" / "flow_guard.py"
DAEMON_TOOLS = ("web_fetch", "web_search", "subagent", "read", "grep")


def _section() -> str:
    text = DOC.read_text(encoding="utf-8")
    start = text.index("### 2.7 Frappe Flow origin controls")
    return text[start : text.index("## 3. Persistence", start)]


def _doc_events() -> dict[str, dict[str, str]]:
    tree = ast.parse(HOOKS.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "doc_events" for t in node.targets
        ):
            value = ast.literal_eval(node.value)
            assert isinstance(value, dict)
            return value
    raise AssertionError("doc_events not found")


def test_the_contract_says_the_gate_covers_client_tools_only() -> None:
    section = _section()
    assert "client tools only" in section
    assert "never call back" in section
    for name in (*DAEMON_TOOLS, "Server"):
        assert name in section
    assert "Nothing in this section claims that the gate refuses a daemon-side tool" in section


def test_the_module_docstring_says_the_same() -> None:
    doc = ast.get_docstring(ast.parse(GUARD.read_text(encoding="utf-8"))) or ""
    assert "client tools only" in doc
    assert "never call\nback to Frappe" in doc
    assert "Every other built-in tool is refused" not in doc


def test_the_flow_assistant_is_documented_as_reports_only() -> None:
    section = _section()
    assert "reports-only" in section
    assert "`ticket_detail` and `request_action` are not Flow targets" in section


def test_the_contract_holds_the_pilot_until_masking_is_merged() -> None:
    section = _section()
    assert "#55" in section
    assert "must not run until PR #55" in section
    assert "does **not mask** it" in section


def test_the_unmasked_read_path_of_non_acc_flow_users_is_recorded_as_an_owner_decision() -> None:
    section = _section()
    assert "Known limitation, owner decision needed" in section
    assert "without** an ACC role" in section


def test_the_execute_policy_wording_names_the_accepted_values_and_both_codes() -> None:
    section = _section()
    for token in (
        "`True`",
        "`1`",
        '`"1"`',
        '`"true"`',
        "`execute_disabled`",
        "`mcp_execute_disabled`",
    ):
        assert token in section
    assert "stays OFF under the owner directive" in section
    assert "Desk and REST execute are off on every site until the flag is set" in section


def test_the_contract_mentions_no_check_that_is_not_in_the_repository() -> None:
    assert "Frappe-free" not in _section()


def test_the_daemon_side_controls_are_registered_as_doc_events() -> None:
    events = _doc_events()
    assert events["Flow Agent"]["validate"] == "ai_call_center.flow_guard.validate_flow_agent"
    assert events["Flow Session"]["before_insert"] == "ai_call_center.flow_guard.admit_flow_session"


def _guard_constant(name: str) -> str:
    tree = ast.parse(GUARD.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            value = ast.literal_eval(node.value)
            assert isinstance(value, str)
            return value
    raise AssertionError(f"{name} not found")


def test_the_contract_states_the_trigger_session_refusal_for_every_owner() -> None:
    section = _section()
    assert "refused when the session starts, for every owner" in section
    assert "`flow_trigger_refused`" in section
    assert "flow_session.json:52-58" in section
    assert _guard_constant("FLOW_TRIGGER_SOURCE") == "Trigger"


def test_the_contract_states_the_masking_hook_contract_that_the_code_checks() -> None:
    section = _section()
    module = _guard_constant("FLOW_MASKING_MODULE")
    function = _guard_constant("FLOW_MASKING_FUNCTION")
    assert (module, function) == ("ai_call_center.flow_mask", "mask_callback_body")
    assert f"{module}.{function}" in section
    assert "mask_callback_body(body: bytes | str | None) -> tuple[bytes, int]" in section
    assert f"`{_guard_constant('MASKING_UNAVAILABLE')}`" in section
    assert "Until #55 merges, Flow reports are refused for every ACC principal" in section


def test_the_contract_states_the_deployment_precondition_and_the_existing_session_flag() -> None:
    section = _section()
    assert "Deploy this guard **before** Flow is enabled for ACC users" in section
    assert "`flow_sessions_on_noncompliant_agents`" in section
    assert "ACC never deletes or edits a session" in section


def test_the_contract_separates_what_the_code_enforces_from_configuration() -> None:
    section = _section()
    assert "What is enforced in code, and what is configuration" in section
    assert "*Configuration only, not enforced by these guards:*" in section
    for item in ("designated management assistant", "synthetic accounts", "OpenRouter"):
        assert item in section


def test_the_sync_exemption_covers_any_code_defined_agent() -> None:
    assert "**any code-defined (system-generated) agent**" in _section()
    assert "system sync of **any** code-defined (system-generated) agent" in GUARD.read_text(
        encoding="utf-8"
    )
