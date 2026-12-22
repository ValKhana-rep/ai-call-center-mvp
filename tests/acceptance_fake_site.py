"""In-memory stand-ins for the host site and for Docker, used only by the acceptance tests.

``FakeSite`` is a ``Transport``: it answers the published ``ai_call_center`` methods and the few
native reads the scripts use, with the rules the real boundary applies that matter to these checks:

* the principal comes from the ``Authorization`` token (trusted runtime, receptionist, read-only,
  test inbox);
* trusted-runtime and test-inbox methods answer HTTP 403 ``forbidden`` to the receptionist, before
  any validation (boundary ``enforce`` authorizes before dispatch);
* keyed methods (``contract.PUBLISHED_METHODS``) answer HTTP 400 ``invalid_request`` without an
  ``Idempotency-Key``, so a script that forgets the header cannot pass;
* ``book`` replays the stored result for the same key and creates exactly one Appointment and
  one Event the first time.

Failure toggles (``replay_creates_event`` and friends) let a test make the site misbehave in one
precise way. Nothing here opens a socket.
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

API = "/api/method/ai_call_center.api."
KEYED = {
    "session.start_session",
    "verification.complete_verification",
    "booking.propose_booking",
    "booking.book",
    "ticket.create_ticket",
}
RUNTIME_ONLY = {
    "session.start_session",
    "session.end_session",
    "verification.complete_verification",
    "booking.confirm_booking_choice",
}
PRINCIPALS = {
    "tr-key-value:tr-secret-value": "trusted",
    "rc-key-value:rc-secret-value": "receptionist",
    "rb-key-value:rb-secret-value": "readback",
    "ti-key-value:ti-secret-value": "inbox",
}


def envelope(
    status: str, /, http: int = 200, *, op: str | None = None, **data: Any
) -> tuple[int, str]:
    message: dict[str, Any] = {"status": status, "correlation_id": "corr-1", "data": data}
    if op:
        message["operation_id"] = op
    return http, json.dumps({"message": message})


def refusal(http: int, code: str) -> tuple[int, str]:
    body = {"message": {"status": "rejected", "code": code, "correlation_id": "corr-1"}}
    return http, json.dumps(body)


@dataclass
class FakeSite:
    """The site. ``up`` False makes every request fail like a stopped frontend."""

    up: bool = True
    calls: list[str] = field(default_factory=list)
    keyed_without_key: list[str] = field(default_factory=list)
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    challenges: dict[str, dict[str, Any]] = field(default_factory=dict)
    confirmations: dict[str, dict[str, Any]] = field(default_factory=dict)
    appointments: dict[str, dict[str, Any]] = field(default_factory=dict)
    events: dict[str, dict[str, Any]] = field(default_factory=dict)
    tickets: list[dict[str, Any]] = field(default_factory=list)
    operations: dict[str, dict[str, Any]] = field(default_factory=dict)  # AI Operation audit rows
    stored: dict[str, tuple[int, str]] = field(default_factory=dict)
    clock: int = 0
    seq: int = 0
    # misbehaviour toggles
    book_omits_calendar_event: bool = False
    replay_creates_event: bool = False
    replay_edits_appointment: bool = False
    receptionist_may_confirm: bool = False
    receptionist_may_end_session: bool = False
    replay_creates_closed_appointment: bool = False  # an extra non-Open Appointment on replay
    appointment_links_wrong_event: bool = False
    book_commits_without_appointment: bool = False  # committed envelope, Event, no Appointment
    book_partial_appointment: bool = False  # a failing book that leaves a Closed Appointment
    appointment_links_wrong_operation: bool = False
    forced: dict[str, tuple[int, str]] = field(default_factory=dict)  # method -> raw answer
    forced_receptionist: dict[str, tuple[int, str]] = field(default_factory=dict)
    book_failure: tuple[int, str] | None = None
    book_partial_event: bool = False  # a failing book that still leaves an Event behind
    fail_reads: set[str] = field(default_factory=set)  # get_value doctypes that answer 403
    native_status: int | None = None  # forced answer for the receptionist's native requests
    on_call: Callable[[str], None] | None = None  # hook, may raise
    replay_touches_confirmation: bool = False  # the replay re-saves the confirmation row
    book_leaves_confirmation_unconsumed: bool = False  # a commit that never consumes the token
    confirm_does_not_persist: bool = False  # assent answers ok but the row never becomes confirmed
    ticket_omits_id: bool = False  # a created ticket whose response carries no ``ticket_id``
    system_settings: dict[str, Any] = field(
        default_factory=lambda: {"time_zone": "America/Jamaica", "enable_mcp": 0}
    )

    # -- helpers ------------------------------------------------------------------------------
    def _tick(self) -> str:
        self.clock += 1
        return f"2026-12-14 10:00:{self.clock:02d}"

    def _next(self, prefix: str) -> str:
        self.seq += 1
        return f"{prefix}-{self.seq:04d}"

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        if not self.up:
            raise urllib.error.URLError("site is down")
        url = urllib.parse.urlsplit(request.full_url)
        path = url.path
        label = path.removeprefix("/api/method/").removeprefix("ai_call_center.api.")
        self.calls.append(label)
        if self.on_call is not None:
            self.on_call(label)
        principal = PRINCIPALS.get(
            (request.get_header("Authorization") or "").removeprefix("token "), "nobody"
        )
        query = dict(urllib.parse.parse_qsl(url.query))
        raw = request.data
        body: dict[str, Any] = json.loads(raw) if isinstance(raw, bytes) else {}
        native_path = (
            path.startswith(("/api/resource/", "/api/v2/document/")) or "frappe.client" in path
        )
        if principal == "receptionist" and native_path:
            if self.native_status is not None:
                return self.native_status, "{}"
            if self.receptionist_may_confirm and request.get_method() == "POST":
                self.sessions["unauthorized-write"] = {}
                return 200, json.dumps({"data": {"name": "created"}})
            return 403, json.dumps({"exc_type": "PermissionError"})
        if path.startswith(API):
            return self._ai(path.removeprefix(API), request, principal, {**query, **body})
        if path.startswith("/api/method/frappe.client."):
            return self._native(path.rsplit(".", 1)[-1], principal, query)
        if path == "/api/v2/document/AI%20Session":
            # ``frappe/api/v2.py`` ``document_list``: ``{data, has_next_page}``.
            if principal != "readback" or "AI Session" in self.fail_reads:
                return 403, json.dumps({"exc_type": "PermissionError"})
            assert query == {
                "fields": '["name", "creation"]',
                "order_by": "creation desc, name desc",
                "limit": "5",
            }, query
            return 200, json.dumps({"data": self.newest_sessions(), "has_next_page": False})
        return 404, json.dumps({"exc_type": "DoesNotExistError"})

    # -- AI methods ---------------------------------------------------------------------------
    def _ai(
        self, name: str, request: urllib.request.Request, principal: str, params: dict[str, Any]
    ) -> tuple[int, str]:
        if name in self.forced:
            return self.forced[name]
        if principal == "receptionist" and name in self.forced_receptionist:
            return self.forced_receptionist[name]
        if principal == "nobody":
            return refusal(401, "unauthenticated")
        if name == "session.end_session" and principal == "receptionist":
            if self.receptionist_may_end_session:
                return self._end_session(request.get_header("X-ai-session"))
            return refusal(403, "forbidden")
        if name == "verification.list_test_messages" and principal != "inbox":
            return refusal(403, "forbidden")
        if name in RUNTIME_ONLY and principal != "trusted":
            if name == "booking.confirm_booking_choice" and self.receptionist_may_confirm:
                for confirmation in self.confirmations.values():
                    confirmation["status"] = "confirmed"
                    confirmation["modified"] = self._tick()
                return envelope("ok")
            return refusal(403, "forbidden")
        key = request.get_header("Idempotency-key")
        if name in KEYED and not key:
            self.keyed_without_key.append(name)
            return refusal(400, "invalid_request")
        session = request.get_header("X-ai-session")
        handler = getattr(self, "_m_" + name.replace(".", "_"), None)
        if handler is None:
            return refusal(404, "not_found")
        result: tuple[int, str] = handler(params, key, session)
        return result

    def _m_ping(
        self, params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        return envelope("ok", pong=True)

    def _m_session_start_session(
        self, params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        session_id = self._next("AIS")
        token = self._next("session") + "-" + "s" * 24
        self.sessions[token] = {
            "id": session_id,
            "creation": f"{self._tick()}.123456",
            "ref": params.get("external_session_ref"),
            "verified": False,
            "state": "active",
            "ended_at": None,
            "outcome": None,
            "modified": self._tick(),
        }
        return envelope(
            "committed", op=self._next("op"), session_token=token, session_id=session_id
        )

    def _end_session(self, session: str | None) -> tuple[int, str]:
        record = self.sessions.get(session or "")
        if record is None:
            return refusal(401, "session_expired")
        record.update(state="ended", ended_at=self._tick(), outcome="abandoned")
        record["modified"] = self._tick()
        return envelope("ok", session_id=record["id"])

    def _m_session_end_session(
        self, params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        return self._end_session(session)

    def _m_verification_verify_customer(
        self, params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        if session not in self.sessions:
            return refusal(401, "session_expired")
        if not str(params.get("contact_ref", "")).endswith("@example.test"):
            return refusal(404, "not_found")
        cid = self._next("CHAL")
        self.challenges[cid] = {
            "failed_attempts": 0,
            "consumed_at": None,
            "outcome": None,
            "modified": self._tick(),
            "session": session,
            "contact": params.get("contact_ref"),
        }
        return envelope("ok", challenge_id=cid)

    def _m_verification_list_test_messages(
        self, params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        messages = [
            {"challenge_id": cid, "contact_hint": "***", "code": "482913"}
            for cid, challenge in self.challenges.items()
            if not challenge.get("code_read")
        ]
        for challenge in self.challenges.values():
            challenge["code_read"] = True  # each code once
        return envelope("ok", messages=messages)

    def _m_verification_complete_verification(
        self, params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        challenge = self.challenges.get(str(params.get("challenge_id")))
        if challenge is None:
            return refusal(404, "not_found")
        challenge.update(consumed_at=self._tick(), outcome="verified", modified=self._tick())
        old = challenge["session"]
        previous = self.sessions.pop(old, {})
        token = self._next("session") + "-" + "v" * 24
        self.sessions[token] = {
            **previous,
            "verified": True,
            "contact": challenge["contact"],
            "modified": self._tick(),
        }
        return envelope("committed", op=self._next("op"), session_token=token)

    def _m_booking_find_slots(
        self, params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        if session not in self.sessions:
            return refusal(401, "session_expired")
        day = str(params["local_date"]).replace("-", "")
        slots = [{"slot_id": f"slot-{day}-{hhmm}"} for hhmm in ("0900", "1000", "1100")]
        return envelope("ok", slots=slots, timezone="America/Jamaica")

    def _m_booking_propose_booking(
        self, params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        if not self.sessions.get(session or "", {}).get("verified"):
            return refusal(403, "policy_refused")
        op = self._next("op")
        token = "confirm-" + self._next("tok") + "-" + "c" * 20
        self.confirmations[token] = {
            "status": "pending",
            "confirmed_at": None,
            "consumed_at": None,
            "consumed_by_operation": None,
            "revoked_at": None,
            "modified": self._tick(),
            "proposal_operation": op,
        }
        return envelope("committed", op=op, confirmation_token=token, action="book")

    def _m_booking_confirm_booking_choice(
        self, params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        confirmation = self.confirmations.get(str(params.get("confirmation_token")))
        if confirmation is None:
            return refusal(404, "not_found")
        if self.confirm_does_not_persist:
            return envelope("ok", action="book")
        confirmation.update(status="confirmed", confirmed_at=self._tick(), modified=self._tick())
        return envelope("ok", action="book")

    def _m_booking_book(
        self, params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        assert key is not None
        if key in self.stored:
            replay = self.stored[key]
            if self.replay_creates_event:
                self.events[self._next("EV-OTHER")] = {
                    "subject": "Appointment with Someone Else",
                    "starts_on": self.events[next(iter(self.events))]["starts_on"],
                    "modified": self._tick(),
                    "status": "Open",
                }
            if self.replay_edits_appointment:
                for appointment in self.appointments.values():
                    appointment["modified"] = self._tick()
            if self.replay_touches_confirmation:
                for held in self.confirmations.values():
                    held["modified"] = self._tick()
            if self.replay_creates_closed_appointment:
                first = next(iter(self.appointments.values()))
                self.appointments[self._next("APMT-Extra")] = {
                    **first,
                    "status": "Closed",
                    "ai_operation": "op-extra",
                    "modified": self._tick(),
                }
            return replay
        if self.book_failure is not None:
            if self.book_partial_event:
                self.events[self._next("EV-PARTIAL")] = {
                    "subject": "Appointment with Jordan Lee",
                    "starts_on": "2026-12-14 09:00:00",
                    "modified": self._tick(),
                    "status": "Open",
                }
            if self.book_partial_appointment:
                slot = str(params.get("slot_id", "slot-20261214-0900")).split("-")
                starts = (
                    f"{slot[1][:4]}-{slot[1][4:6]}-{slot[1][6:]} {slot[2][:2]}:{slot[2][2:]}:00"
                )
                self.appointments[self._next("APMT-Partial")] = {
                    "ai_operation": "op-partial",
                    "ai_resource": "agent-pool",
                    "status": "Closed",
                    "scheduled_time": starts,
                    "calendar_event": None,
                    "customer_email": self.sessions.get(session or "", {}).get("contact"),
                    "modified": self._tick(),
                }
            return self.book_failure
        confirmation = self.confirmations.get(str(params.get("confirmation_token")))
        if confirmation is None or confirmation["status"] != "confirmed":
            return refusal(403, "policy_refused")
        op = self._next("op")
        if not self.book_leaves_confirmation_unconsumed:
            confirmation.update(
                status="consumed",
                consumed_at=self._tick(),
                consumed_by_operation=op,
                modified=self._tick(),
            )
        appointment_id = f"APMT-Jordan Lee-{self.seq:04d}"
        self.seq += 1
        event_id = f"EV{self.seq:05d}"
        slot = str(params["slot_id"]).split("-")
        starts = f"{slot[1][:4]}-{slot[1][4:6]}-{slot[1][6:]} {slot[2][:2]}:{slot[2][2:]}:00"
        self.events[event_id] = {
            "subject": "Appointment with Jordan Lee",
            "starts_on": starts,
            "modified": self._tick(),
            "status": "Open",
            "event_type": "Public",
        }
        if not self.book_commits_without_appointment:  # the toggle: an Event but no Appointment
            self.appointments[appointment_id] = {
                "ai_operation": "op-wrong" if self.appointment_links_wrong_operation else op,
                "ai_resource": "agent-pool",
                "status": "Open",
                "scheduled_time": starts,
                "ai_last_operation": op,
                "calendar_event": "EV-WRONG" if self.appointment_links_wrong_event else event_id,
                "customer_email": self.sessions.get(session or "", {}).get("contact"),
                "modified": self._tick(),
            }
        data: dict[str, Any] = {
            "appointment_id": appointment_id,
            "status": "Open",
            "starts_at": starts,
            "calendar_event_id": event_id,
        }
        if self.book_omits_calendar_event:
            del data["calendar_event_id"]
        result = envelope("committed", op=op, **data)
        self.stored[key] = result
        return result

    def _m_ticket_create_ticket(
        self, params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        op = self._next("op")
        ticket = {
            "name": self._next("HD"),
            "team": "Billing",
            "priority": "Medium",
            "subject": params.get("summary"),
            "ai_operation": op,
        }
        self.tickets.append(ticket)
        self.operations[op] = {
            "status": "committed",
            "kind": "ticket.create_ticket",
            "target_doctype": "HD Ticket",
            "target_name": ticket["name"],
        }
        shown: dict[str, Any] = {} if self.ticket_omits_id else {"ticket_id": ticket["name"]}
        return envelope(
            "committed",
            op=op,
            **shown,
            team=ticket["team"],
            priority=ticket["priority"],
            status="Open",
            version="v1",
        )

    # -- native reads -------------------------------------------------------------------------
    def _native(self, name: str, principal: str, query: dict[str, str]) -> tuple[int, str]:
        if principal != "readback":
            return 403, json.dumps({"exc_type": "PermissionError"})
        doctype = query.get("doctype", "")
        if name == "get_count":
            filters = json.loads(query.get("filters", "{}"))
            return 200, json.dumps({"message": self._count(doctype, filters)})
        if name == "get_value":
            if doctype in self.fail_reads:
                return 403, json.dumps({"exc_type": "PermissionError"})
            filters = (
                json.loads(query["filters"])
                if query["filters"].startswith("{")
                else query["filters"]
            )
            fields = json.loads(query["fieldname"])
            record = self._find(doctype, filters)
            if record is None:
                return 200, json.dumps({"message": {}})
            return 200, json.dumps({"message": {f: record.get(f) for f in fields}})
        return 404, "{}"

    def newest_sessions(self) -> list[dict[str, str]]:
        rows = [{"name": s["id"], "creation": s["creation"]} for s in self.sessions.values()]
        return sorted(rows, key=lambda r: (r["creation"], r["name"]), reverse=True)[:5]

    def _table(self, doctype: str) -> dict[str, dict[str, Any]]:
        return {
            "Appointment": self.appointments,
            "Event": self.events,
            "AI Verification Challenge": self.challenges,
            "AI Confirmation": {v["proposal_operation"]: v for v in self.confirmations.values()},
            "AI Session": {v.get("id", k): v for k, v in self.sessions.items()},
            "HD Ticket": {t["name"]: t for t in self.tickets},
            "AI Operation": self.operations,
            "System Settings": {"System Settings": self.system_settings},
        }.get(doctype, {})

    def _find(self, doctype: str, filters: Any) -> dict[str, Any] | None:
        table = self._table(doctype)
        if isinstance(filters, str):
            return table.get(filters)
        for record in table.values():
            if self._matches(record, filters):
                return record
        return None

    @staticmethod
    def _matches(record: dict[str, Any], filters: dict[str, Any] | list[Any]) -> bool:
        if isinstance(filters, list):
            for clause in filters:
                if not isinstance(clause, (list, tuple)) or len(clause) != 3:
                    return False
                key, op, want = clause
                have = record.get(str(key))
                if op == "=" and have != want:
                    return False
                if op == "!=" and have == want:
                    return False
                if op == ">" and not (have is not None and str(have) > str(want)):
                    return False
                if op == "<" and not (have is not None and str(have) < str(want)):
                    return False
                if op == ">=" and not (have is not None and str(have) >= str(want)):
                    return False
                if op == "<=" and not (have is not None and str(have) <= str(want)):
                    return False
                if op == "like" and not str(have).startswith(str(want).rstrip("%")):
                    return False
                if op == "not in" and have in want:
                    return False
                if op not in ("=", "!=", ">", "<", ">=", "<=", "like", "not in"):
                    raise ValueError(f"unsupported list-filter operator: {op!r}")
            return True
        for key, want in filters.items():
            have = record.get(key)
            if isinstance(want, list) and want:
                if want[0] != "like":
                    raise ValueError(f"unsupported list-filter operator: {want[0]!r}")
                if not str(have).startswith(str(want[1]).rstrip("%")):
                    return False
            elif have != want:
                return False
        return True

    def _count(self, doctype: str, filters: dict[str, Any] | list[Any]) -> int:
        return sum(1 for r in self._table(doctype).values() if self._matches(r, filters))


@dataclass
class FakeDocker:
    """Container state plus the argv log. ``runner`` has the shape ``acc_outage.Runner``."""

    containers: dict[str, dict[str, Any]] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)
    on_change: Callable[[str, bool], None] | None = None
    fail_start: bool = False
    ignore_stop: bool = False  # stop/pause "succeed" (exit 0) but change nothing
    fail_disrupt: bool = False  # stop/pause fail (exit 1) and change nothing
    demo_marker: bool = True  # whether ``seeding.assert_demo_site`` accepts the site
    exec_calls: list[list[str]] = field(default_factory=list)
    # name -> another container's name: a re-pointed name. Only a NAME is re-pointed; the id a
    # container was inspected with still reaches that very container.
    rebind: dict[str, str] = field(default_factory=dict)

    def find(self, ref: str) -> tuple[str, dict[str, Any]] | None:
        """Resolve an id or a name to ``(name, container)``; ids win, names may be re-pointed."""
        for name, info in self.containers.items():
            if info["id"] == ref:
                return name, info
        real = self.rebind.get(ref, ref)
        return (real, self.containers[real]) if real in self.containers else None

    def add(
        self,
        name: str,
        service: str,
        project: str = "demo",
        *,
        running: bool = True,
        paused: bool = False,
    ) -> None:
        self.containers[name] = {
            "id": container_id(name),
            "project": project,
            "service": service,
            "running": running,
            "paused": paused,
        }

    def runner(self, argv: list[str], timeout: float) -> tuple[int, str]:
        self.calls.append(list(argv))
        if argv[:2] == ["docker", "inspect"]:
            found = self.find(argv[-1])
            if argv[-2] != "--" or found is None:
                return 1, ""
            info = found[1]
            fmt = argv[argv.index("--format") + 1]
            out = (
                fmt.replace("{{.Id}}", info["id"])
                .replace('{{ index .Config.Labels "com.docker.compose.project" }}', info["project"])
                .replace('{{ index .Config.Labels "com.docker.compose.service" }}', info["service"])
                .replace("{{.State.Running}}", str(info["running"]).lower())
                .replace("{{.State.Paused}}", str(info["paused"]).lower())
            )
            return 0, out + "\n"
        if argv[:3] == ["docker", "exec", "--"]:
            self.exec_calls.append(list(argv))
            found = self.find(argv[3])
            container = found[1] if found else None
            if container is None or not container["running"]:
                return 1, ""
            return (0, "") if self.demo_marker else (1, "")
        if (
            len(argv) == 4
            and argv[0] == "docker"
            and argv[2] == "--"
            and self.find(argv[3]) is not None
        ):
            target, info = self.find(argv[3])  # type: ignore[misc]
            verb = argv[1]
            if self.fail_disrupt and verb in ("stop", "pause"):
                return 1, ""
            if self.ignore_stop and verb in ("stop", "pause"):
                return 0, ""
            if verb == "stop":
                info["running"] = False
            elif verb == "start":
                if self.fail_start:
                    return 1, ""
                info["running"] = True
            elif verb == "pause":
                info["paused"] = True
            elif verb == "unpause":
                info["paused"] = False
            else:
                return 1, ""
            if self.on_change is not None:
                self.on_change(target, bool(info["running"]) and not info["paused"])
            return 0, ""
        return 1, ""


def container_id(name: str) -> str:
    """The fake ``docker inspect`` id of a container: 64 hex characters derived from its name."""
    return hashlib.sha256(name.encode()).hexdigest()


ENV = {
    "ACC_BASE_URL": "https://hub.example.test",
    "ACC_SITE": "hub.example.test",
    "ACC_COMPOSE_PROJECT": "demo",
    "ACC_FRONTEND_CONTAINER": "demo-frontend-1",
    "ACC_WORKER_CONTAINER": "demo-worker-1",
    "ACC_WORKER_SERVICE": "agent-worker",
    "ACC_BACKEND_CONTAINER": "demo-backend-1",
    "ACC_TRUSTED_RUNTIME_KEY": "tr-key-value",
    "ACC_TRUSTED_RUNTIME_SECRET": "tr-secret-value",
    "ACC_RECEPTIONIST_KEY": "rc-key-value",
    "ACC_RECEPTIONIST_SECRET": "rc-secret-value",
    "ACC_READBACK_KEY": "rb-key-value",
    "ACC_READBACK_SECRET": "rb-secret-value",
    "ACC_TEST_INBOX_KEY": "ti-key-value",
    "ACC_TEST_INBOX_SECRET": "ti-secret-value",
}


def apply_env(monkeypatch, evidence_root, **extra: str) -> None:  # type: ignore[no-untyped-def]
    """Set the ACC_* environment for a ``main()`` call; undone by the monkeypatch fixture."""
    for name in list(__import__("os").environ):
        if name.startswith("ACC_"):
            monkeypatch.delenv(name)
    for name, value in {**ENV, "ACC_EVIDENCE_ROOT": str(evidence_root), **extra}.items():
        monkeypatch.setenv(name, value)


def make_docker(site: FakeSite | None = None) -> FakeDocker:
    """The demo Compose project: backend, frontend and the agent worker, all running.

    Stopping the frontend or the backend makes the fake site stop answering (they serve booking);
    the worker does not affect the site.
    """
    docker = FakeDocker()
    docker.add("demo-backend-1", "backend")
    docker.add("demo-frontend-1", "frontend")
    docker.add("demo-worker-1", "agent-worker")

    def changed(name: str, active: bool) -> None:
        if site is not None and name in ("demo-backend-1", "demo-frontend-1"):
            site.up = active

    docker.on_change = changed
    return docker
