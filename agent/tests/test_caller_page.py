"""R6: the static caller page (``agent/demo/``) stays in step with the caller channel.

Hermetic: no browser and no network. The page's RPC method names and request payloads are read
from ``caller.js`` and the requests it would send are driven through the real
:class:`CallerChannel` (contract fake behind it), so a renamed method or field fails here. The
page is also checked for the safety rules of the demo: a version-pinned CDN script with SRI, no
HTML sinks or eval, no browser storage or URL-borne token, no console logging and nothing that
looks like a LiveKit key, secret or token.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from receptionist.caller_channel import RPC_CHOICE, RPC_CODE, RPC_DELIVER, RPC_METHODS, RPC_STATE
from receptionist.config import ApiCredential
from tests.contract_fake import FakeSite
from tests.test_caller_channel import live_call, propose, start_challenge

AGENT_DIR = Path(__file__).resolve().parents[1]
DEMO = AGENT_DIR / "demo"
HTML = (DEMO / "caller.html").read_text(encoding="utf-8")
JS = (DEMO / "caller.js").read_text(encoding="utf-8")
README = (AGENT_DIR / "README.md").read_text(encoding="utf-8")

CDN = re.compile(
    r'<script src="(https://cdn\.jsdelivr\.net/npm/livekit-client@(\d+\.\d+\.\d+)'
    r'/dist/livekit-client\.umd\.js)"\s+integrity="(sha384-[A-Za-z0-9+/]{64})"\s+'
    r'crossorigin="anonymous"></script>'
)
PAGE_TO_CHANNEL = {
    "state": RPC_STATE,
    "deliver": RPC_DELIVER,
    "submit": RPC_CODE,
    "answer": RPC_CHOICE,
}


def _block(name: str) -> str:
    match = re.search(rf"const {name} = Object\.freeze\(\{{\n(.*?)\n  \}}\);", JS, re.S)
    assert match is not None, f"{name} table not found in caller.js"
    return match.group(1)


def page_methods() -> dict[str, str]:
    return dict(re.findall(r'^\s*(\w+): "([^"]+)",$', _block("RPC"), re.M))


def page_requests() -> dict[str, list[tuple[str, str]]]:
    """Each request builder as its ``("field", argument)`` pairs, in source order."""
    builders = re.findall(r"^\s*(\w+): \(([^)]*)\) => \(\{(.*)\}\),$", _block("REQUEST"), re.M)
    return {name: re.findall(r'"(\w+)": (\w+)', body) for name, _args, body in builders}


def build(name: str, **arguments: Any) -> dict[str, Any]:
    """The request the page sends for ``name``, with the given argument values."""
    return {field: arguments[argument] for field, argument in page_requests()[name]}


def test_page_uses_exactly_the_channel_methods() -> None:
    methods = page_methods()
    assert {name: methods.get(name) for name in PAGE_TO_CHANNEL} == PAGE_TO_CHANNEL
    assert set(methods.values()) == set(RPC_METHODS)
    # No other method literal anywhere in the page.
    literals = set(re.findall(r"receptionist\.[a-z.]+[a-z]", HTML + JS))
    assert literals <= set(RPC_METHODS)


def test_page_request_fields_match_the_channel() -> None:
    assert page_requests() == {
        "state": [],
        "deliver": [],
        "submit": [("code", "code")],
        "answer": [("ref", "ref"), ("approved", "approved")],
    }


async def test_page_requests_drive_the_real_channel(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    """Verification and confirmation succeed with exactly the requests the page builds, and every
    reply field the page reads is present in the replies."""
    async with live_call(site, credential, trusted_credential) as (_call, agent, room, _notes):
        idle = await room.invoke(RPC_STATE, build("state"))
        assert idle == {"result": "ok", "verification": None, "confirmation": None}

        await start_challenge(agent)
        state = await room.invoke(RPC_STATE, build("state"))
        assert set(state["verification"]) == {"expires_at"}
        delivered = await room.invoke(RPC_DELIVER, build("deliver"))
        assert set(delivered) == {"result", "code"}
        submitted = await room.invoke(RPC_CODE, build("submit", code=delivered["code"]))
        assert submitted == {"result": "verified"}

        await propose(agent)
        state = await room.invoke(RPC_STATE, build("state"))
        choice = state["confirmation"]
        assert set(choice) == {"ref", "action", "summary", "expires_at"}
        answered = await room.invoke(RPC_CHOICE, build("answer", ref=choice["ref"], approved=True))
        assert answered == {"result": "confirmed"}

        for field in {*state, "expires_at", *choice, *delivered}:
            assert f".{field}" in JS, f"page does not read reply field {field!r}"


def test_cdn_script_is_version_pinned_with_sri_and_the_only_external_script() -> None:
    (cdn,) = CDN.findall(HTML)
    url, version, _integrity = cdn
    assert f"livekit-client@{version}" in README
    sources = re.findall(r'<script src="([^"]+)"', HTML)
    assert sources == [url, "caller.js"]
    # No inline script and no inline event handler: all code is in caller.js.
    assert len(re.findall(r"<script\b", HTML)) == 2
    assert not re.search(r"\son[a-z]+\s*=", HTML)


FORBIDDEN = (
    "innerHTML",
    "outerHTML",
    "insertAdjacentHTML",
    "document.write",
    "eval(",
    "new Function",
    "localStorage",
    "sessionStorage",
    "indexedDB",
    "document.cookie",
    "console.",
    "location.search",
    "location.hash",
    "URLSearchParams",
    "history.",
    "postMessage",
)


def test_page_has_no_html_sinks_eval_storage_url_token_or_logging() -> None:
    for text in (HTML, JS):
        for needle in FORBIDDEN:
            assert needle not in text, needle


SECRET_PATTERNS = (
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # JWT (an access token)
    re.compile(r"\bAPI[A-Za-z0-9]{8,}\b"),  # LiveKit API key shape
    re.compile(r"[A-Za-z0-9]{32,}"),  # long opaque value (LiveKit API secret shape)
    re.compile(r"(?i)(api[_-]?secret|api[_-]?key)\s*[:=]"),
)


def test_page_contains_no_credentials() -> None:
    # The SRI digest is the only long opaque value allowed.
    html = CDN.sub("", HTML)
    for text in (html, JS):
        for pattern in SECRET_PATTERNS:
            assert pattern.search(text) is None, pattern.pattern


def _track_subscribed_handler() -> str:
    match = re.search(r"r\.on\(E\.TrackSubscribed,.*?\n    \}\);", JS, re.DOTALL)
    assert match is not None, "TrackSubscribed handler not found in caller.js"
    return match.group(0)


def test_page_attaches_audio_from_any_remote_participant_not_only_the_agent() -> None:
    """After an authorized takeover the caller must hear the admitted staff member (a standard
    participant, not ``ParticipantKind.AGENT``); only the page's own microphone is excluded."""
    handler = _track_subscribed_handler()
    assert "LK.Track.Kind.Audio" in handler
    assert "append(track.attach())" in handler
    assert "participant !== r.localParticipant" in handler
    assert "ParticipantKind" not in handler  # no longer filtered to the agent kind
    # Autoplay unblocking applies to every attached element, whoever published it.
    assert "AudioPlaybackStatusChanged" in JS and "room.startAudio()" in JS
    assert "TrackUnsubscribed" in JS and "track.detach()" in JS


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_handler_attaches_agent_and_staff_audio_but_not_its_own_microphone() -> None:
    script = f"""
const attached = [];
const handlers = {{}};
const local = {{ identity: "caller" }};
const r = {{ on: (event, fn) => {{ handlers[event] = fn; }}, localParticipant: local }};
const E = {{ TrackSubscribed: "subscribed" }};
const LK = {{ Track: {{ Kind: {{ Audio: "audio", Video: "video" }} }} }};
const $ = () => ({{ append: (el) => attached.push(el) }});
{_track_subscribed_handler()}
const track = (kind, name) => ({{ kind, attach: () => name }});
const standard = {{ identity: "staff", kind: 0 }};
const agent = {{ identity: "agent", kind: 4 }};
handlers.subscribed(track("audio", "agent-audio"), null, agent);
handlers.subscribed(track("audio", "staff-audio"), null, standard);
handlers.subscribed(track("video", "staff-video"), null, standard);
handlers.subscribed(track("audio", "own-audio"), null, local);
console.log(JSON.stringify(attached));
"""
    node = shutil.which("node") or "node"
    out = subprocess.run(  # noqa: S603 - fixed argv, test-owned script
        [node, "-e", script], capture_output=True, text=True, check=True
    )
    assert json.loads(out.stdout) == ["agent-audio", "staff-audio"]
