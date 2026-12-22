"""HANDOFF-01: the static staff page (``agent/demo/staff.html`` + ``staff.js``) stays in step with
the worker endpoint and says only what it can know.

Hermetic: no browser and no network. The page's route and request body are read from ``staff.js``
and driven through the real endpoint logic (contract fake behind it), so a renamed route or field
fails here. The page is also checked for the demo's safety rules: a version-pinned CDN script with a
literal SRI digest, no HTML sinks or eval, no browser storage or URL-borne token, no console logging
and nothing that looks like a credential, plus honesty: it is labelled synthetic, is not a console,
and never claims a completed handoff.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from receptionist.config import ApiCredential, HandoffSettings
from receptionist.handoff_endpoint import ROUTE, HandoffEndpoint
from receptionist.secrets import Secret
from tests.contract_fake import FakeSite
from tests.handoff_support import STAFF_USER, handoff_call, request_grant

AGENT_DIR = Path(__file__).resolve().parents[1]
DEMO = AGENT_DIR / "demo"
HTML = (DEMO / "staff.html").read_text(encoding="utf-8")
JS = (DEMO / "staff.js").read_text(encoding="utf-8")
README = (AGENT_DIR / "README.md").read_text(encoding="utf-8")
ORIGIN = "http://127.0.0.1:5173"

CDN = re.compile(
    r'<script src="(https://cdn\.jsdelivr\.net/npm/livekit-client@(\d+\.\d+\.\d+)'
    r'/dist/livekit-client\.umd\.js)"\s+integrity="(sha384-[A-Za-z0-9+/]{64})"\s+'
    r'crossorigin="anonymous"></script>'
)
PINNED_URL = "https://cdn.jsdelivr.net/npm/livekit-client@2.24.1/dist/livekit-client.umd.js"
PINNED_SRI = "sha384-GpoGEkJlx2sLomFuCCD/fOOaQojhrcwfW03ncXAYsWGWrC3G72awbt2c21WDrOvH"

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

SECRET_PATTERNS = (
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # JWT (an access token)
    re.compile(r"\bAPI[A-Za-z0-9]{8,}\b"),  # LiveKit API key shape
    re.compile(r"[A-Za-z0-9]{32,}"),  # long opaque value (LiveKit API secret shape)
    re.compile(r"(?i)(api[_-]?secret|api[_-]?key)\s*[:=]"),
)


def page_route() -> str:
    match = re.search(r'route: "([^"]+)"', JS)
    assert match is not None, "route not found in staff.js"
    return match.group(1)


def page_request_fields() -> list[str]:
    match = re.search(r"roomToken: \(token\) => \(\{(.*)\}\),", JS)
    assert match is not None, "request builder not found in staff.js"
    return re.findall(r'"(\w+)": token', match.group(1))


def test_page_uses_exactly_the_endpoint_route_and_request_field() -> None:
    assert page_route() == ROUTE
    assert page_request_fields() == ["handoff_token"]
    # No other request: one fetch, one POST, no credentials or referrer sent.
    assert JS.count("fetch(") == 1 and 'method: "POST"' in JS
    assert 'credentials: "omit"' in JS and 'referrerPolicy: "no-referrer"' in JS
    assert 'cache: "no-store"' in JS


async def test_page_requests_drive_the_real_endpoint_and_every_reply_field_is_read(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        token = await request_grant(site, await h.escalate())
        endpoint = HandoffEndpoint(
            h.handoff,
            HandoffSettings(
                host="127.0.0.1",
                port=8787,
                staff_origins=(ORIGIN,),
                livekit_api_key=Secret("MARKER-livekit-key"),
                livekit_api_secret=Secret("MARKER-x" * 6),
            ),
        )
        body = json.dumps(dict.fromkeys(page_request_fields(), token)).encode()
        reply = await endpoint.process(origin=ORIGIN, content_type="application/json", body=body)
        assert reply.status == 200
        payload = json.loads(reply.body)
        assert payload["identity"] == STAFF_USER
        # Fields the page reads: the verdict, the room token and the display name.
        for field in ("result", "room_token", "name"):
            assert f".{field}" in JS and field in payload, field


def test_cdn_script_is_the_pinned_livekit_client_with_its_sri() -> None:
    # The literal URL, version (2.24.1) and SRI digest the page must load;
    # a bump is a deliberate edit here.
    (cdn,) = CDN.findall(HTML)
    assert cdn == (PINNED_URL, "2.24.1", PINNED_SRI)
    assert f"livekit-client@{cdn[1]}" in README
    assert re.findall(r'<script src="([^"]+)"', HTML) == [PINNED_URL, "staff.js"]
    assert len(re.findall(r"<script\b", HTML)) == 2
    assert not re.search(r"\son[a-z]+\s*=", HTML)


@pytest.mark.parametrize("needle", FORBIDDEN)
def test_page_has_no_html_sinks_eval_storage_url_token_or_logging(needle: str) -> None:
    assert needle not in HTML and needle not in JS


def test_page_contains_no_credentials() -> None:
    html = CDN.sub("", HTML)
    for text in (html, JS):
        for pattern in SECRET_PATTERNS:
            assert pattern.search(text) is None, pattern.pattern


def test_the_handoff_token_is_cleared_at_once_and_sent_only_in_the_one_request() -> None:
    clear, use = JS.index('$("token").value = ""'), JS.index("await requestRoomToken(base")
    assert clear < use  # the field is emptied before the request is made
    assert JS.count("REQUEST.roomToken(") == 1 and "location" not in JS
    assert 'type="password"' in HTML and 'id="token"' in HTML


def test_page_is_labelled_synthetic_is_not_a_console_and_never_claims_a_completed_handoff() -> None:
    text = " ".join(re.sub(r"<[^>]+>", " ", HTML).split())
    assert "Synthetic-data demo harness" in text
    assert "not a call-center console: no queue, no tickets" in text
    assert "<title>Staff handoff join demo (synthetic data)</title>" in HTML
    # It cannot see the server's commit, and says so; it never reports a transfer itself.
    assert "This page cannot see that commit" in text
    assert "a sign, not proof" in text
    for claim in ("handoff complete", "transferred", "handoff is done", "transfer succeeded"):
        assert claim not in (text + JS).lower()
    # No queue or ticket UI: the only inputs are the three fields.
    assert re.findall(r'<input id="(\w+)"', HTML) == ["url", "endpoint", "token"]
    assert re.findall(r'<button id="([\w-]+)"', HTML) == ["join-call", "leave", "start-audio"]


def test_readme_documents_the_page_and_what_it_does_not_prove() -> None:
    assert "demo/staff.html" in README and "demo/staff.js" in README
    assert "a basic voice call is not proof" in " ".join(README.split()).lower()


def test_the_staff_page_plays_remote_audio_only_never_its_own_microphone() -> None:
    """The caller's audio reaches the staff member through the remote-track subscription; the
    page's own microphone is a local track and never subscribed, so it is never attached."""
    handler = re.search(r"r\.on\(E\.TrackSubscribed,.*?\n    \}\);", JS, re.DOTALL)
    assert handler is not None
    assert "LK.Track.Kind.Audio" in handler.group(0) and "track.attach()" in handler.group(0)
    assert "localParticipant.setMicrophoneEnabled(true)" in JS
    assert "LocalTrackPublished" not in JS  # nothing attaches the page's own tracks
