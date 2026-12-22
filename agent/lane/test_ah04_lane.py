"""ACC verification lane: the AH-04 booking scenario against the real Frappe site (Phase 2 PR 1a).

Runs only in the non-required acc-lane CI job (.github/workflows/acc-lane.yml), against the site
that job built and served. It lives outside agent/tests/ so the hermetic network guard in
tests/conftest.py keeps blocking the network for every hermetic test.

The test never skips. A missing environment variable, an unreadable credential or a failed check
is a FAIL. The verdict file is written from a finally block whenever its path is set. It holds no
timestamps, record names or credentials, so the same outcome gives the same bytes.

The verification code is read from the simulated test inbox (BL-01) by the person the job creates
for it, and typed on the code entry. The code is never written to the verdict or the output.
"""

from __future__ import annotations

import json
import os
import stat
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx2
from livekit.agents import AgentSession
from livekit.agents.llm import FunctionCall, FunctionCallOutput, FunctionToolCall
from tests.booking_support import BOOK
from tests.fake_llm import FakeLLM, FakeLLMResponse
from tests.test_booking_scenarios import harness_confirms, say

from receptionist.agent import Receptionist
from receptionist.call_log import CallLogWriter
from receptionist.config import ApiCredential
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.secrets import Secret
from receptionist.session_runtime import SessionRuntime

SCHEMA = "acc-lane-verdict/1"
SCENARIO = "AH-04-lane"
# Reserved exit map for the future full ah-check (PR 2): 0 is PASS, the rest FAIL.
EXIT_MAP = {"0": "PASS", "1": "FAIL", "4": "FAIL", "5": "FAIL", "6": "FAIL"}

ENV_FRAPPE_URL = "ACC_LANE_FRAPPE_URL"
ENV_CREDS_FILE = "ACC_LANE_CREDS_FILE"
ENV_VERDICT_PATH = "ACC_LANE_VERDICT_PATH"

BUSINESS_TZ = "America/Jamaica"
CONTACT_EMAIL = "alex.rivera@example.test"
SERVICE = "sunrise-sound-bath"
RECEPTIONIST = "receptionist"
TRUSTED = "trusted_runtime"
ADMIN = "administrator"
INBOX = "test_inbox"
INBOX_LIST = "/api/method/ai_call_center.api.verification.list_test_messages"
# The seeded principal names (seed/02_user.json); Administrator reads back only. The inbox person
# (role AI Test Inbox only) is created by the job on its own disposable site, never by a seed.
PRINCIPALS = {
    RECEPTIONIST: "ai-receptionist",
    TRUSTED: "ai-trusted-runtime",
    ADMIN: "Administrator",
    INBOX: "lane.inbox@example.test",
}

# Every check the verdict must contain and pass. A run that stops early is FAIL (incomplete).
REQUIRED_CHECKS = (
    "appointment.count",
    "appointment.operation",
    "appointment.status",
    "booking.committed",
    "book.retry_same_key",
    "call_log.count",
    "call_log.status",
    "crm_call_log.count",
    "event.duration",
    "find.slot_found",
    "find.timezone",
    "inbox.admin_refused",
    "inbox.ai_refused",
    "propose.committed",
    "seed.contact",
    "seed.time_zone",
    "session.count",
    "session.started",
    "verify.entered",
)

# Caller turns. The FakeLLM answers a turn only when its text matches one of these exactly.
T_VERIFY = "Hi, I would like a sunrise sound bath. My email is alex.rivera@example.test."
T_FIND = "Any sound bath times on that day?"
T_PROPOSE = "The first time, please."
T_BOOK = "Yes, book it."


class LaneEnvError(RuntimeError):
    """Missing or invalid lane configuration. Messages name variables, never values."""


@dataclass
class Ledger:
    """The verdict's checks. Each check carries only ids, booleans and counts."""

    checks: list[dict[str, Any]] = field(default_factory=list)
    first_failure: str | None = None

    def check(self, check_id: str, ok: bool, expected: str, observed: str) -> None:
        self.checks.append({"id": check_id, "ok": ok, "expected": expected, "observed": observed})
        if not ok and self.first_failure is None:
            self.first_failure = check_id

    def fail(self, check_id: str, observed: str) -> None:
        self.check(check_id, False, "no error", observed)

    def _complete(self) -> bool:
        return set(REQUIRED_CHECKS) <= {str(c["id"]) for c in self.checks}

    @property
    def verdict(self) -> str:
        passed = all(c["ok"] is True for c in self.checks)
        return "PASS" if passed and self._complete() and self.first_failure is None else "FAIL"

    def document(self) -> dict[str, Any]:
        failure = self.first_failure
        if failure is None and not self._complete():
            failure = "incomplete"
        return {
            "schema": SCHEMA,
            "scenario": SCENARIO,
            "verdict": self.verdict,
            "first_failure": failure,
            "checks": sorted(self.checks, key=lambda c: str(c["id"])),
            "exit_map": EXIT_MAP,
        }


def write_verdict(path: Path, ledger: Ledger) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(ledger.document(), indent=2, sort_keys=True) + "\n"
    path.write_text(text, encoding="utf-8")


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise LaneEnvError(f"{name} is not set; the lane fails rather than skips")
    return value


@dataclass(frozen=True)
class LaneEnv:
    frappe_url: str
    creds_file: Path


def _lane_env() -> LaneEnv:
    return LaneEnv(
        frappe_url=_required_env(ENV_FRAPPE_URL).rstrip("/"),
        creds_file=Path(_required_env(ENV_CREDS_FILE)),
    )


def _load_credentials(path: Path) -> dict[str, ApiCredential]:
    if os.name == "posix" and stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise LaneEnvError("the credentials file must be mode 600")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise LaneEnvError("the credentials file is not a JSON object")
    creds: dict[str, ApiCredential] = {}
    for role, principal in PRINCIPALS.items():
        entry = raw.get(role)
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(k), str) and entry[k] for k in ("api_key", "api_secret")
        ):
            raise LaneEnvError(f"the credentials for {role} are missing")
        creds[role] = ApiCredential(
            principal=principal,
            api_key=Secret(entry["api_key"]),
            api_secret=Secret(entry["api_secret"]),
        )
    return creds


class FaultOnceTransport(httpx2.AsyncBaseTransport):
    """Wraps the real transport. The first booking.book response is dropped after Frappe has
    answered, so the booking commits, and a transport error is raised instead. FrappeClient's
    single retry must then resend the same Idempotency-Key. Every send is recorded as (path, key).
    """

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self._inner = inner
        self.sent: list[tuple[str, str | None]] = []
        self.dropped = False

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        self.sent.append((path, request.headers.get("Idempotency-Key")))
        response = await self._inner.handle_async_request(request)
        if path == BOOK and not self.dropped:
            self.dropped = True
            await response.aclose()
            raise httpx2.ReadTimeout("lane: booking response dropped once")
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


class _Admin:
    """Read-only REST reads as the Administrator principal (no writes from the lane)."""

    def __init__(self, http: httpx2.AsyncClient, credential: ApiCredential) -> None:
        self._http = http
        self._credential = credential

    async def _get(self, path: str, params: dict[str, str]) -> Any:
        headers = {"Authorization": self._credential.authorization()}
        response = await self._http.get(path, params=params, headers=headers)
        response.raise_for_status()
        return response.json()

    async def rows(self, doctype: str, filters: list[list[Any]], fields: list[str]) -> list[Any]:
        params = {
            "filters": json.dumps(filters),
            "fields": json.dumps(fields),
            "limit_page_length": "500",
        }
        body = await self._get(f"/api/resource/{quote(doctype)}", params)
        data = body.get("data", []) if isinstance(body, dict) else []
        return [row for row in data if isinstance(row, dict)]

    async def single(self, doctype: str) -> dict[str, Any]:
        body = await self._get(
            "/api/method/frappe.client.get", {"doctype": doctype, "name": doctype}
        )
        message = body.get("message") if isinstance(body, dict) else None
        return message if isinstance(message, dict) else {}


@dataclass(frozen=True)
class _Call:
    client: FrappeClient
    trusted: FrappeClient
    runtime: SessionRuntime
    writer: CallLogWriter


@asynccontextmanager
async def _open_call(
    frappe_url: str,
    receptionist: ApiCredential,
    trusted: ApiCredential,
    transport: httpx2.AsyncBaseTransport,
    ref: str,
) -> AsyncIterator[_Call]:
    """The same shape as tests.session_support.open_call, over the real transport. That helper
    needs a FakeSite for its clock and transport, so it cannot run against the live site."""
    context = SessionContext()
    async with (
        FrappeClient(frappe_url, receptionist, session=context, transport=transport) as client,
        FrappeClient(frappe_url, trusted, session=context, transport=transport) as trusted_client,
    ):
        runtime = SessionRuntime(client, trusted_client, external_session_ref=ref, clock=_now)
        writer = CallLogWriter(trusted_client, runtime, call_key=ref, clock=_now)
        try:
            yield _Call(client, trusted_client, runtime, writer)
        finally:
            await writer.end(disconnected=True)  # calls.end_call_log, before end_session
            await runtime.close(disconnected=True)


def _now() -> datetime:
    return datetime.now(UTC)


def _business_day(now: datetime) -> str:
    """Two days ahead in the business time zone, moved to a weekday (inside the 14-day window)."""
    day = now.astimezone(ZoneInfo(BUSINESS_TZ)).date() + timedelta(days=2)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day.isoformat()


def _add_tool_step(
    llm: FakeLLM, trigger: str, name: str, arguments: dict[str, Any], call_id: str
) -> None:
    """Add a scripted tool call for one caller turn. Entries are added at runtime, after the real
    output of the previous step is known, so no expected tool output is hard-coded."""
    llm.fake_response_map[trigger] = FakeLLMResponse(
        input=trigger,
        content="",
        ttft=0,
        duration=0,
        tool_calls=[FunctionToolCall(name=name, arguments=json.dumps(arguments), call_id=call_id)],
    )


def _tool_output(session: AgentSession[None], name: str) -> dict[str, Any]:
    """The parsed output of the latest call to `name` in this session's history, or {}."""
    items = list(session.history.items)
    names = {item.call_id: item.name for item in items if isinstance(item, FunctionCall)}
    outputs = [
        item.output
        for item in items
        if isinstance(item, FunctionCallOutput) and names.get(item.call_id) == name
    ]
    if not outputs:
        return {}
    parsed = json.loads(outputs[-1])
    return parsed if isinstance(parsed, dict) else {}


def _minutes(start: str, end: str) -> int | None:
    try:
        delta = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    except ValueError:
        return None
    return round(delta.total_seconds() / 60)


def _site_naive(starts_at: str) -> str:
    """The Appointment.scheduled_time value: the naive wall time in the site time zone."""
    return datetime.fromisoformat(starts_at).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class _Booked:
    starts_at: str
    ends_at: str


async def _check_seed(ledger: Ledger, admin: _Admin) -> None:
    contacts = await admin.rows("Contact", [["email_id", "=", CONTACT_EMAIL]], ["name"])
    ledger.check(
        "seed.contact",
        len(contacts) == 1,
        "1 contact",
        "1 contact" if len(contacts) == 1 else f"seed_missing:contact ({len(contacts)})",
    )
    settings = await admin.single("System Settings")
    zone = settings.get("time_zone")
    ledger.check("seed.time_zone", zone == BUSINESS_TZ, BUSINESS_TZ, str(zone))


class _Inbox:
    """The simulated test inbox (BL-01) on the job's own site, as the lane's inbox person."""

    def __init__(
        self,
        http: httpx2.AsyncClient,
        admin: _Admin,
        creds: dict[str, ApiCredential],
        ref: str,
    ) -> None:
        self._http = http
        self._admin = admin
        self._creds = creds
        self._ref = ref

    async def _list(self, role: str) -> httpx2.Response:
        headers = {"Authorization": self._creds[role].authorization()}
        return await self._http.post(INBOX_LIST, json={}, headers=headers)

    async def check_refusals(self, ledger: Ledger) -> None:
        """Administrator and the AI receptionist are refused. Only the status is recorded."""
        for check_id, role in (("inbox.admin_refused", ADMIN), ("inbox.ai_refused", RECEPTIONIST)):
            status = (await self._list(role)).status_code
            ledger.check(check_id, status == 403, "HTTP 403", f"HTTP {status}")

    async def code(self) -> Secret | None:
        """The code of the challenge this lane started, or None when it cannot be read. No error
        text or response body leaves this method, so the code cannot reach the output."""
        try:
            sessions = await self._admin.rows(
                "AI Session", [["external_session_ref", "=", self._ref]], ["name"]
            )
            challenges = await self._admin.rows(
                "AI Verification Challenge", [["session", "=", sessions[0]["name"]]], ["name"]
            )
            started = {row["name"] for row in challenges}
            response = await self._list(INBOX)
            response.raise_for_status()
            messages = response.json()["message"]["data"]["messages"]
            codes = [m["code"] for m in messages if m["challenge_id"] in started]
            return Secret(codes[0]) if len(codes) == 1 else None
        except Exception:
            return None


async def _converse(
    ledger: Ledger,
    call: _Call,
    transport: FaultOnceTransport,
    inbox: _Inbox,
    day: str,
) -> _Booked | None:
    """Verify the caller, find a slot, propose it, confirm it on the trusted screen, and book.
    Returns the booked slot, or None once a check has failed."""
    started = await call.runtime.start()
    ledger.check("session.started", started, "true", str(started).lower())
    if not started:
        return None
    call.writer.start()  # calls.start_call_log at connect, as a tracked task
    agent = Receptionist(call.client, trusted=call.trusted, clock=_now)
    llm = FakeLLM()
    _add_tool_step(llm, T_VERIFY, "verify_customer", {"contact_ref": CONTACT_EMAIL}, "lane-vc-1")
    find_args = {"service_code": SERVICE, "local_date": day}
    _add_tool_step(llm, T_FIND, "find_slots", find_args, "lane-fs-1")
    async with AgentSession(llm=llm) as session:
        await session.start(agent)
        await say(session, T_VERIFY)
        await inbox.check_refusals(ledger)
        entry = agent.verification_entry
        code = await inbox.code()
        if entry is None or code is None:
            ledger.check("verify.entered", False, "verified", "code could not be read")
            return None
        verified = await entry.submit(code.reveal()) == "verified"
        ledger.check("verify.entered", verified, "verified", "verified" if verified else "refused")
        if not verified:
            return None

        await say(session, T_FIND)
        found = _tool_output(session, "find_slots")
        raw_data = found.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        raw_slots = data.get("slots")
        slots: list[Any] = raw_slots if isinstance(raw_slots, list) else []
        ledger.check(
            "find.slot_found",
            len(slots) > 0,
            "at least 1 slot",
            f"slots={len(slots)}" if slots else "seed_missing:slot",
        )
        zone = data.get("timezone")
        ledger.check("find.timezone", zone == BUSINESS_TZ, BUSINESS_TZ, str(zone))
        if not slots:
            return None
        first = slots[0]
        slot_id = str(first["slot_id"])
        starts_at, ends_at = str(first["starts_at"]), str(first["ends_at"])

        _add_tool_step(
            llm, T_PROPOSE, "propose_booking", {"action": "book", "slot_id": slot_id}, "lane-pb-1"
        )
        await say(session, T_PROPOSE)
        proposal = _tool_output(session, "propose_booking")
        ledger.check(
            "propose.committed",
            proposal.get("status") == "committed",
            "committed",
            str(proposal.get("status")),
        )
        if proposal.get("status") != "committed":
            return None

        await harness_confirms(agent)
        _add_tool_step(llm, T_BOOK, "book", {"slot_id": slot_id}, "lane-bk-1")
        await say(session, T_BOOK)
        booked = _tool_output(session, "book")
        ledger.check(
            "booking.committed",
            booked.get("status") == "committed",
            "committed",
            str(booked.get("status")),
        )

        keys = [key for path, key in transport.sent if path == BOOK]
        same_key = len(keys) == 2 and keys[0] is not None and keys[0] == keys[1]
        ledger.check(
            "book.retry_same_key",
            transport.dropped and same_key,
            "2 sends with one key after a dropped response",
            f"sends={len(keys)} dropped={transport.dropped} same_key={same_key}",
        )
    return _Booked(starts_at=starts_at, ends_at=ends_at)


async def _check_records(ledger: Ledger, admin: _Admin, booked: _Booked) -> None:
    """Read the result back as Administrator. Counts are the retry proof: a second committed
    appointment for the same slot would make appointment.count 2."""
    naive = _site_naive(booked.starts_at)
    appointments = await admin.rows(
        "Appointment",
        [["ai_service_code", "=", SERVICE], ["scheduled_time", "=", naive]],
        ["name", "status", "calendar_event", "ai_operation"],
    )
    ledger.check(
        "appointment.count",
        len(appointments) == 1,
        "1",
        str(len(appointments)),
    )
    if len(appointments) == 1:
        appointment = appointments[0]
        ledger.check(
            "appointment.status",
            appointment.get("status") == "Open",
            "Open",
            str(appointment.get("status")),
        )
        operation = str(appointment.get("ai_operation") or "")
        operations = (
            await admin.rows("AI Operation", [["name", "=", operation]], ["name"])
            if operation
            else []
        )
        ledger.check(
            "appointment.operation",
            len(operations) == 1,
            "an AI Operation links the appointment",
            "linked" if len(operations) == 1 else "missing",
        )
        event_name = str(appointment.get("calendar_event") or "")
        events = (
            await admin.rows("Event", [["name", "=", event_name]], ["starts_on", "ends_on"])
            if event_name
            else []
        )
        observed = (
            _minutes(str(events[0].get("starts_on")), str(events[0].get("ends_on")))
            if events
            else None
        )
        expected = _minutes(booked.starts_at, booked.ends_at)
        ledger.check(
            "event.duration",
            observed is not None and observed == expected,
            f"{expected} minutes",
            f"{observed} minutes",
        )


async def _check_session(ledger: Ledger, admin: _Admin, ref: str) -> None:
    """One AI Session and one call log, whether or not the call booked."""
    sessions = await admin.rows("AI Session", [["external_session_ref", "=", ref]], ["name"])
    ledger.check("session.count", len(sessions) == 1, "1", str(len(sessions)))
    if len(sessions) == 1:
        name = sessions[0]["name"]
        tp = await admin.rows("TP Call Log", [["name", "=", f"AI-CALL-{name}"]], ["name", "status"])
        ledger.check("call_log.count", len(tp) == 1, "1", str(len(tp)))
        ledger.check(
            "call_log.status",
            len(tp) == 1 and tp[0]["status"] == "Completed",
            "Completed",
            str(tp[0]["status"]) if tp else "none",
        )
        crm = await admin.rows("CRM Call Log", [["name", "=", f"AI-CRM-CALL-{name}"]], ["name"])
        ledger.check("crm_call_log.count", len(crm) == 1, "1", str(len(crm)))


async def _run(ledger: Ledger, env: LaneEnv, creds: dict[str, ApiCredential]) -> None:
    ref = f"lane-ah04-{uuid.uuid4().hex[:12]}"
    day = _business_day(_now())
    inner = httpx2.AsyncHTTPTransport()
    transport = FaultOnceTransport(inner)
    try:
        async with httpx2.AsyncClient(
            base_url=env.frappe_url,
            timeout=httpx2.Timeout(30.0),
            follow_redirects=False,
            trust_env=False,
        ) as http:
            admin = _Admin(http, creds[ADMIN])
            await _check_seed(ledger, admin)
            inbox = _Inbox(http, admin, creds, ref)
            async with _open_call(
                env.frappe_url, creds[RECEPTIONIST], creds[TRUSTED], transport, ref
            ) as call:
                booked = await _converse(ledger, call, transport, inbox, day)
            # The runtime closed on exit above, so the call log exists before the read-back.
            if booked is not None:
                await _check_records(ledger, admin, booked)
            await _check_session(ledger, admin, ref)
    finally:
        await inner.aclose()


async def test_ah04_lane_books_over_the_real_frappe_site() -> None:
    verdict_raw = os.environ.get(ENV_VERDICT_PATH, "").strip()
    ledger = Ledger()
    try:
        env = _lane_env()
        creds = _load_credentials(env.creds_file)
        await _run(ledger, env, creds)
    except LaneEnvError as exc:
        ledger.fail("env", str(exc))
    except Exception as exc:
        ledger.fail("scenario", type(exc).__name__)
    finally:
        if verdict_raw:
            write_verdict(Path(verdict_raw), ledger)
    if ledger.verdict != "PASS":
        failure = ledger.document()["first_failure"]
        raise AssertionError(f"ACC lane verdict FAIL (first failure: {failure})")
