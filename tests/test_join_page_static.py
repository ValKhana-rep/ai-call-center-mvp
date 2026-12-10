"""Static checks on the staff join page (I8): the widget script and its HTML must agree.

A missing element is a silent runtime failure (staff hear nothing, a handler throws), and no bench
is needed to catch it: every id the script looks up must exist in the template, and the page must
carry a CSP.
"""

from __future__ import annotations

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "apps" / "ai_call_center" / "ai_call_center"
HTML = (APP / "www" / "ai-call-center" / "join.html").read_text(encoding="utf-8")
JS = (APP / "public" / "js" / "staff_join.js").read_text(encoding="utf-8")
PY = (APP / "www" / "ai-call-center" / "join.py").read_text(encoding="utf-8")


def test_every_id_the_script_looks_up_exists_in_the_template() -> None:
    used = set(re.findall(r"""\$\(\s*["']([\w-]+)["']\s*\)""", JS))
    used |= set(re.findall(r"""getElementById\(\s*["']([\w-]+)["']\s*\)""", JS))
    declared = set(re.findall(r"""\sid=["']([\w-]+)["']""", HTML))
    assert used, "the id extraction found nothing; the pattern is stale"
    missing = sorted(used - declared)
    assert not missing, f"ids used by staff_join.js but missing from join.html: {missing}"


def test_the_audio_sink_exists_so_call_audio_is_attached() -> None:
    assert 'id="audio-sink"' in HTML


def test_leave_releases_the_grant_even_if_disconnect_throws() -> None:
    leave = JS[JS.index('$("leave").addEventListener') :]
    leave = leave[: leave.index("});")]
    assert "finally" in leave and "release()" in leave.split("finally", 1)[1]


def test_the_csp_is_delivered_as_a_meta_tag_only() -> None:
    """Frappe sends no ``context.headers`` for www pages, so a header line is a false claim."""
    assert 'http-equiv="Content-Security-Policy"' in HTML and "{{ csp }}" in HTML
    assert "join_csp" in PY and "context.csp = csp" in PY
    assert "context.headers =" not in PY


def test_pagehide_releases_the_held_grant_with_a_keepalive_fetch_and_the_csrf_header() -> None:
    hide = JS[JS.index('addEventListener("pagehide"') :]
    assert "keepalive: true" in hide
    assert 'METHOD + "release"' in hide and "X-Frappe-CSRF-Token" in hide
    assert "grant_id: grantId" in hide


def test_every_release_names_the_grant_it_holds() -> None:
    assert 'release", { ticket_id: state.ticket_id }' not in JS
    assert JS.count("grant_id: grantId") == 2  # the release() helper and the pagehide fetch


def test_escalate_is_the_function_the_ai_method_decorator_registers() -> None:
    """A helper between ``@ai_method(...)`` and ``def escalate`` once registered the helper and left
    the tool undecorated, so every escalate call answered 404 not_found."""
    import ast

    tree = ast.parse((APP / "api" / "ticket.py").read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}

    def decorated(node: ast.FunctionDef) -> bool:
        return any(
            isinstance(d, ast.Call) and getattr(d.func, "id", None) == "ai_method"
            for d in node.decorator_list
        )

    assert decorated(functions["escalate"])
    assert not decorated(functions["_notify_warm_transfer"])


def test_a_failed_join_gives_the_grant_and_controls_back_even_if_disconnect_throws() -> None:
    """``join()``'s catch runs ``release()`` and the control reset in a ``finally``, so a throwing
    ``disconnect()`` cannot leave the grant held and the buttons disabled."""
    join = JS[JS.index("async function join()") :]
    join = join[: join.index("async function release()")]
    catch = join[join.index("join failed:") :]
    assert "try {" in catch and "await r.disconnect();" in catch
    protected, rest = catch.split("finally", 1)
    assert "release()" not in protected  # nothing before the finally can skip the release
    assert "if (room === r) room = null;" in rest
    assert "await release();" in rest and "setCallControls(false);" in rest
    assert rest.index("await release();") < rest.index("setCallControls(false);")


def test_the_room_token_request_names_the_ticket_it_joins() -> None:
    """The shared endpoint routes by ``ticket_id`` (a hint it validates): the page must send it."""
    request = JS[JS.index("async function requestRoomToken") :]
    request = request[: request.index("async function", 10)]  # up to the next function
    assert "ticket_id: ticketId" in request and "handoff_token: handoffToken" in request
    assert "requestRoomToken(state.config.endpoint, handoffToken, state.ticket_id)" in JS
