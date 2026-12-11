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


def _doc_events() -> dict[str, dict[str, str | list[str]]]:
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


def test_the_flow_assistant_is_documented_with_its_three_targets() -> None:
    section = _section()
    assert "reports-only" in section  # the end-state sentence
    assert "`ticket_detail` and `request_action` are Flow targets" in section
    assert "`execute_action` and `approve_action` are not in it" in section
    assert "`flow_result_shape`" in section
    assert "`flow_args_fp`" in section


def test_the_contract_holds_the_pilot_until_masking_is_merged() -> None:
    section = _section()
    assert "#55" in section
    assert "must not run until PR #55" in section
    assert "does **not mask** it" in section


def test_the_unmasked_read_path_of_non_acc_flow_users_is_closed_by_pilot_only_admission() -> None:
    section = _section()
    assert "Known limitation, owner decision needed" not in section
    assert "Non-ACC Flow users: resolved in round 3" in section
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
    assert events["Flow Session"]["before_insert"] == [
        "ai_call_center.flow_guard.admit_flow_session",
        "ai_call_center.flow_pilot.pin_session",
    ]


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
    assert "Deploy this guard **before** Flow is enabled for any user" in section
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


def _guard_set(name: str) -> frozenset[str]:
    """A module-level ``name: frozenset[str] = frozenset(...)`` of flow_guard.py, read by ast."""
    tree = ast.parse(GUARD.read_text(encoding="utf-8"))
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
        ):
            call = node.value
            assert isinstance(call, ast.Call)
            assert isinstance(call.func, ast.Name) and call.func.id == "frozenset"
            members: set[str] = set()
            for set_node in call.args:
                assert isinstance(set_node, ast.Set)
                members.update(ast.literal_eval(member) for member in set_node.elts)
            return frozenset(members)
    raise AssertionError(f"{name} not found")


def test_the_allowed_agent_set_and_approved_models_are_the_pilot_only() -> None:
    """Default deny: exactly the one pilot agent and its two approved OpenRouter model ids."""
    assert _guard_set("FLOW_ALLOWED_AGENTS") == frozenset({"ACC Management Assistant"})
    assert _guard_set("FLOW_APPROVED_MODELS") == frozenset(
        {"custom_openai/anthropic/claude-haiku-5.5", "custom_openai/openai/gpt-oss-120b"}
    )
    assert _guard_constant("FLOW_SESSION_NOT_ADMITTED") == "flow_session_not_admitted"


def test_the_contract_states_pilot_only_admission_its_backstop_and_the_source_it_rests_on() -> None:
    section = _section()
    assert "Pilot-only session admission, default deny, for every owner" in section
    assert "`flow_guard.FLOW_ALLOWED_AGENTS`" in section
    assert "`flow_guard.FLOW_PILOT_ROLES` (`AI Team Supervisor` or `AI Operations Manager`" in (
        section
    )
    assert "**The allowed set starts empty in PR #45**" in section
    assert "`flow_session_not_admitted`" in section
    assert "`Administrator` (refused outright" in section
    assert "Callback backstop" in section
    for cited in (
        "frappe/flow/lib/session.py:72-83",
        "`client.create_session`, `:84-85`",
        "frappe/flow/api/api.py:111-126",
        "flow_session.py:66-67",
        "frappe/flow/permissions.py:92-96",
    ):
        assert cited in section
    assert "contacts neither the daemon nor any provider" in section


def test_the_contract_states_the_residuals_and_the_cutover_runbook_needs_owner_approval() -> None:
    section = _section()
    assert "**Residuals, stated for the owner:**" in section
    assert "text the pilot manager types or attaches" in section
    assert "a later model switch inside a pilot session" in section
    assert "Cutover runbook for pilot-only admission" in section
    assert "each step needs owner approval; none is code" in section
    for step in (
        "Disable the built-in Assistant",
        "Remove the `Flow User` role from every account except the named pilot accounts",
        "delete **every** Flow Session that pre-dates the guard",
        "`Flow Settings.small_model`",
        "`Flow Knowledge Settings.embedding_model`",
        "`Flow Knowledge Source`",
    ):
        assert step in section
    for finding in (
        "flow_sessions_not_admitted",
        "flow_agents_outside_allowed_set",
        "flow_user_holders_without_pilot_role",
        "flow_model_configuration",
        "flow_models_outside_approved_set",
        "flow_knowledge_sources",
    ):
        assert f"`{finding}`" in section
        assert f'"{finding}"' in GUARD.read_text(encoding="utf-8")


def test_the_turn_methods_and_the_knowledge_defaults_are_pinned_in_code() -> None:
    """Round 4: the four Flow API turn methods are pinned, and no knowledge source is allowed."""
    assert _guard_set("FLOW_TURN_METHODS") == frozenset(
        {"run", "resume", "screen_result", "compact"}
    )
    assert _guard_set("FLOW_ALLOWED_KNOWLEDGE_SOURCE_TYPES") == frozenset()
    assert _guard_constant("FLOW_API_MODULE") == "frappe.flow.api.api"
    assert _guard_constant("FLOW_KNOWLEDGE_SOURCE_REFUSAL") == "flow_knowledge_source_refused"
    assert _guard_constant("FLOW_EMBEDDING_MODEL_REFUSAL") == "flow_embedding_model_refused"


def test_the_knowledge_hooks_are_registered_as_doc_events() -> None:
    events = _doc_events()
    source = events["Flow Knowledge Source"]
    assert source["before_insert"] == "ai_call_center.flow_guard.refuse_flow_knowledge_source"
    assert source["before_validate"] == "ai_call_center.flow_guard.refuse_flow_knowledge_source"
    assert events["Flow Knowledge Settings"] == {
        "before_validate": "ai_call_center.flow_guard.refuse_flow_embedding_model"
    }


def test_the_guarantee_is_scoped_to_what_the_code_enforces() -> None:
    """PR #45 review R3: no claim that no typed turn exists; an explicit cutover precondition."""
    section = _section()
    assert "no Flow session, tool call or typed turn can exist" not in section
    assert "**Guarantee, scoped to what the code enforces:**" in section
    assert "this does **not** say that no typed turn can exist" in section
    assert (
        "**The guarantee holds only while the cutover precondition holds: "
        "`flow_sessions_not_admitted` is empty, "
        "every Flow Session that pre-dates this guard has been deleted, "
        "and the embedding model `Flow Knowledge Settings.embedding_model` is empty "
        "with no Flow Knowledge Source rows "
        "(`flow_model_configuration` and `flow_knowledge_sources` empty)**"
    ) in section
    assert (
        "**`flow_sessions_not_admitted` empty is a precondition of the guarantee above" in section
    )
    assert "a session that looks admitted today" in section
    assert "a run that is in flight when the guard is deployed continues" in section
    doc = ast.get_docstring(ast.parse(GUARD.read_text(encoding="utf-8"))) or ""
    assert "no Flow session, tool call, trigger or typed turn can exist" not in doc
    assert "**What is enforced is exactly this**" in doc
    assert "must be empty (a cutover precondition)" in doc


def test_the_turn_check_states_that_a_cmd_wins_on_every_route_and_the_runbook_order() -> None:
    """PR #45 review R4 (R4-1, Neon N1): a `cmd` is dispatched before the path, on the MCP path too;
    the knowledge sources are deleted before the embedding model is cleared."""
    section = _section()
    assert (
        "Frappe dispatches a truthy `cmd` before it routes on the path, even on `/api/v2/mcp`"
        in section
    )
    assert "the session checked is the one in the top-level request body" in section
    sources = "delete every `Flow Knowledge Source` row (`flow_knowledge_sources`)"
    model = "**before** clearing the embedding model `Flow Knowledge Settings.embedding_model`"
    assert sources in section and model in section
    assert section.index(sources) < section.index(model)
    assert "`flow_knowledge_settings.py:49-62`" in section


def test_the_contract_states_the_turn_check_on_existing_sessions_and_its_source() -> None:
    section = _section()
    assert "**Turn check for existing sessions (round 4):**" in section
    assert "`flow_guard.refuse_flow_session_turn`" in section
    for method in ("`frappe.flow.api.api.run`", "`resume`", "`screen_result`", "`compact`"):
        assert method in section
    for cited in ("api/api.py:184-198", "`api.py:202-209`", "`api.py:213-230`", "`api.py:285-289`"):
        assert cited in section
    assert "unless **both** its owner and the caller pass `admission_refusal`" in section
    assert "exception code `flow_session_refused`" in section


def test_the_contract_states_the_knowledge_residual_and_the_model_identity() -> None:
    section = _section()
    assert "**knowledge ingestion has no session**" in section
    assert "`flow_guard.refuse_flow_knowledge_source`" in section
    assert "`flow_guard.refuse_flow_embedding_model`" in section
    assert "`flow.knowledge_refused`" in section
    assert "the Flow Model **document name** is its title" in section
    assert "`flow_models_outside_approved_set`" in section
    assert "A System Manager can grant themselves the pilot role" in section
    assert "synthetic lifecycle check" in section


def test_the_contract_states_the_pilot_design_and_the_server_script_residual() -> None:
    """PR #52: the pilot section, and Opus #45 R5 N1 (residual d)."""
    section = _section()
    for text in (
        "#### 2.7.1 The Flow pilot",
        "`flow_pilot.pin_session`",
        "**Held until masking.**",
        "**The flag really disables it.**",
        "**The built-in Assistant is not activated.**",
        "anthropic/claude-haiku-5.5",
        "openai/gpt-oss-120b",
        "OpenRouter only: no Ollama, no local inference, no other provider",
    ):
        assert text in section, text
    assert "or a Server Script of type API that calls the Flow API in-process" in section
    assert "`server_script_enabled`" in section
    assert "`safe_exec`'s `call_whitelisted_function`" in section
    # residual (b) no longer says the pilot's model is unpinned
    assert "`flow_pilot.pin_session`, `before_insert`" in section


def test_round_4_pilot_controls_are_documented_and_pinned_in_code() -> None:
    """PR #52 round 4 controls are in the contract and pinned in code."""
    doc = DOC.read_text(encoding="utf-8")
    section = _section()
    for text in (
        "Helper and embedding models must be empty; Extra Params are refused",
        "Daemon route kept consistent by refusing mutation, not by synchronisation",
        "Reports are live-only; prepared reports and background dispatch are refused",
        "Team queue scope (orchestrator ruling, Council confirmation pending)",
        "Residual: identity administration",
        "reset the password of an allowlisted pilot account",
        "#52 must rebase onto #63",
        "`flow_model_extra_params`",
    ):
        assert text in section or text in doc, text
    assert "or approve its provider model id" in section  # runbook step 4 is owned by #63
    assert (
        "so the two approved chat model ids are the only values that could ever be accepted"
        not in section
    )
    assert _guard_set("FLOW_PILOT_FROZEN_METHODS") == frozenset({"set_model", "rewind"})
    events = _doc_events()
    assert events["Flow Model"] == {"validate": "ai_call_center.flow_pilot.validate_flow_model"}
    assert events["Flow Session"]["validate"] == "ai_call_center.flow_pilot.refuse_model_change"
