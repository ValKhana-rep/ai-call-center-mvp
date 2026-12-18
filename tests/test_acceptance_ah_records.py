"""AH record checks (S2-8): offline, no site, no credentials, no Python on the laptop.

Every input is a made-up snapshot pair built from the expected-records contract. The tests cover
the read-only SQL (T-P1), the parser (T-P2), each AH scenario passing (T-P3), the failure modes
(T-P4), the never-connected classification (T-P5), session expiry (T-P6), binding (T-P7), the CLI
exit codes (T-P8), the snapshot command (T-P9) and that no raw user reaches an output (T-P10).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import acc_ah_records as ah
import acc_voice_records

CALL_KEY = "acc-call-01jf3x8q2v7m4k9n6p5r3t2w1y"
SESSION = "6f1c2a9e"
TP_NAME = f"AI-CALL-{SESSION}"
CRM_NAME = f"AI-CRM-CALL-{SESSION}"
RUN_ID = "run-ah-1"
SITE = "preview.localhost"
STAFF = "staff.fake@example.test"
RUNTIME = "runtime.fake@example.test"
PRE_PAIR = ("2026-12-18T09:00:04.000000+00:00", "2026-12-18T09:00:05.000000+00:00")
POST_PAIR = ("2026-12-18T10:00:00.000000+00:00", "2026-12-18T10:30:00.000000+00:00")
# Site clock is America/Jamaica (UTC-5, no DST): 05:00 site is 10:00 UTC.
SITE_START = "2026-12-18 05:01:00.000000"
SITE_END = "2026-12-18 05:05:00.000000"
SITE_EXPIRES_LATE = "2026-12-18 06:00:00.000000"
SITE_ACTIVE = "2026-12-18 05:20:00.000000"
SCENARIOS = [f"AH-0{n}" for n in range(1, 9)]
EXPECTED = ah.load_expected(ah.EXPECTED_DEFAULT)
STAFF_SHA = ah.user_sha(STAFF)
RUNTIME_SHA = ah.user_sha(RUNTIME)


def _fill(key: str, row: dict[str, Any]) -> dict[str, Any]:
    """A row with exactly the aliases of its table (missing aliases are null)."""
    return {alias: row.get(alias) for alias in sorted(ah.AH_ALIASES[key])}


def _empty() -> dict[str, list[dict[str, Any]]]:
    return {key: [] for key in ah.AH_KEYS}


def _snap(
    label: str, pair: tuple[str, str], tables: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    filled = {key: [_fill(key, r) for r in tables.get(key, [])] for key in ah.AH_KEYS}
    return {
        "schema": ah.AH_SCHEMA,
        "label": label,
        "run_id": RUN_ID,
        "site": SITE,
        "started_at": pair[0],
        "taken_at": pair[1],
        "tables": filled,
    }


def _life(seq: int, reason: str, data: dict[str, Any]) -> dict[str, Any]:
    details = {
        "v": 1,
        "event": reason,
        "call_key": CALL_KEY,
        "seq": seq,
        "at": SITE_START,
        "ticket": None,
        "data": data,
    }
    return {
        "name": f"ALOG-{seq:04d}",
        "creation": SITE_START,
        "correlation_id": f"{CALL_KEY}:{seq}",
        "reason": reason,
        "details": json.dumps(details),
    }


def _session(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "name": SESSION,
        "creation": SITE_START,
        "modified": SITE_END,
        "external_session_ref": CALL_KEY,
        "state": "ended",
        "started_at": SITE_START,
        "ended_at": SITE_END,
        "expires_at": SITE_EXPIRES_LATE,
        "last_activity_at": SITE_ACTIVE,
        "outcome": "completed",
    }
    row.update(over)
    return row


def _pair(scenario: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """A pre and post snapshot in which `scenario` passes every rule."""
    sc = ah._scenario_record(EXPECTED, scenario)
    rec = sc["records"]
    pre_t = _empty()
    post_t = _empty()
    contact = {"name": "CON-0001", "creation": "2026-12-01 09:00:00.000000"}
    contact["modified"] = contact["creation"]
    pre_t["contacts"].append(dict(contact))
    post_t["contacts"].append(dict(contact))
    post_t["sessions"].append(_session())

    spec_t = rec["HD Ticket"]
    block = {"room_stay": "Room stay request", "dining": "Dining request"}
    tickets = []
    for i in range(int(spec_t["count"])):
        tickets.append(
            {
                "name": f"HD-{i + 1:04d}",
                "creation": SITE_START,
                "modified": SITE_END,
                "agent_group": spec_t.get("team"),
                "priority": spec_t.get("priority"),
                "ticket_type": spec_t.get("ticket_type"),
                "status": spec_t.get("status"),
                "ai_handoff_type": spec_t.get("ai_handoff_type") or None,
                "ai_handoff_status": spec_t.get("ai_handoff_status") or None,
                "acc_call_live": "0",
                "has_contact": "1" if spec_t.get("contact_link") else "0",
                "request_subject": block.get(spec_t.get("request_block")),
            }
        )
    post_t["tickets"].extend(tickets)
    first = tickets[0]["name"] if tickets else None

    # Operations and their events, one per expected operation event.
    for n, event in enumerate(sc["operation_events"], start=1):
        is_appt = event.startswith("appointment.")
        target = ("Appointment", "APPT-N0001") if is_appt else ("HD Ticket", first or "HD-0000")
        post_t["operations"].append(
            {
                "name": f"OP-{n:04d}",
                "creation": SITE_START,
                "session_id": SESSION,
                "target_doctype": target[0],
                "target_name": target[1],
            }
        )
        post_t["op_events"].append(
            {
                "name": f"OPE-{n:04d}",
                "creation": SITE_START,
                "parent": f"OP-{n:04d}",
                "event_type": event,
            }
        )

    # Lifecycle rows: one per counted event, with the details shape of events.md.
    data_for: dict[str, dict[str, Any]] = {
        "escalation.requested": {"n": 1},
        "staff.joined": {"n": 1},
        "call.ended": {"staff_ms": 1000 if sc["staff_actions"] else 0},
    }
    seq = 0
    for reason, count in sc["lifecycle_events"].items():
        for _ in range(count):
            seq += 1
            post_t["lifecycle"].append(_life(seq, reason, data_for.get(reason, {})))

    tr_spec = rec["AI Call Transcript"]
    if int(tr_spec["count"]) > 0:
        post_t["transcripts"].append(
            {
                "name": "TR-0001",
                "creation": "2026-12-18 05:02:00.000000",
                "call_key": CALL_KEY,
                "ai_session": SESSION,
                "ticket": first,
                "tp_call_log": TP_NAME,
                "crm_call_log": CRM_NAME,
                "segment_count": "4",
                "staff_segments": str(tr_spec["staff_segments"]),
                "truncated": "0",
            }
        )

    tp_spec = rec["TP Call Log"]
    crm_spec = rec["CRM Call Log"]
    post_t["tp_logs"].append(
        {
            "name": TP_NAME,
            "creation": "2026-12-18 05:02:00.000000",
            "modified": SITE_END,
            "status": tp_spec["status"],
            "type": "Incoming",
            "duration": "60",
            "start_time": SITE_START,
            "end_time": SITE_END,
            "receiver_sha": STAFF_SHA if tp_spec["receiver"] == "staff" else RUNTIME_SHA,
            "has_recording": "0",
        }
    )
    post_t["crm_logs"].append(
        {
            "name": CRM_NAME,
            "creation": "2026-12-18 05:02:00.000000",
            "modified": SITE_END,
            "status": crm_spec["status"],
            "type": crm_spec["type"],
            "duration": "60",
            "reference_doctype": "HD Ticket" if crm_spec["reference"] is not None else None,
            "reference_docname": first if crm_spec["reference"] is not None else None,
            "receiver_sha": STAFF_SHA if crm_spec["receiver"] == "staff" else RUNTIME_SHA,
            "has_recording": "0",
        }
    )

    links: list[dict[str, Any]] = []
    for parent, parenttype, log_spec in (
        (TP_NAME, "TP Call Log", tp_spec),
        (CRM_NAME, "CRM Call Log", crm_spec),
    ):
        if log_spec.get("contact_link"):
            links.append(
                {
                    "name": f"LNK-{len(links) + 1}",
                    "parent": parent,
                    "parenttype": parenttype,
                    "link_doctype": "Contact",
                    "link_name": "CON-0001",
                }
            )
    for i in range(int(tp_spec.get("ticket_links", 0))):
        name = tickets[i]["name"] if i < len(tickets) else f"HD-9{i:03d}"
        links.append(
            {
                "name": f"LNK-{len(links) + 1}",
                "parent": TP_NAME,
                "parenttype": "TP Call Log",
                "link_doctype": "HD Ticket",
                "link_name": name,
            }
        )
    post_t["log_links"].extend(links)

    for n, (dt, nm) in enumerate([("TP Call Log", TP_NAME), ("CRM Call Log", CRM_NAME)], start=1):
        post_t["pointers"].append(
            {
                "name": f"CM-{n:04d}",
                "creation": SITE_END,
                "reference_doctype": dt,
                "reference_name": nm,
                "is_pointer": "1",
            }
        )

    alert = rec["Notification Log (Alert)"]
    n_alerts = 1 if alert["count"] == "recipients" else int(alert["count"])
    for i in range(n_alerts):
        post_t["notifications"].append(
            {
                "name": f"NL-A{i:03d}",
                "creation": SITE_START,
                "modified": SITE_START,
                "type": "Alert",
                "document_type": "HD Ticket",
                "document_name": first or "",
                "email_header": f"acc-call:{CALL_KEY}:{i}",
                "for_user_sha": STAFF_SHA,
                "subject_kind": alert.get("subject", "other"),
            }
        )
    assign = rec["Notification Log (Assignment)"]
    for i in range(int(assign["count"])):
        post_t["notifications"].append(
            {
                "name": f"NL-S{i:03d}",
                "creation": SITE_START,
                "modified": SITE_START,
                "type": "Assignment",
                "document_type": "HD Ticket",
                "document_name": first,
            }
        )

    todo = rec["ToDo (HD Ticket)"]
    for i in range(int(todo["count"])):
        post_t["todos"].append(
            {
                "name": f"TD-{i:04d}",
                "creation": SITE_START,
                "modified": SITE_START,
                "status": todo.get("status", "Open"),
                "reference_name": first,
                "allocated_to_sha": STAFF_SHA,
            }
        )

    _appointments(rec, pre_t, post_t)
    return _snap("pre-run", PRE_PAIR, pre_t), _snap("post-hangup", POST_PAIR, post_t)


def _appointments(rec: dict[str, Any], pre_t: dict[str, Any], post_t: dict[str, Any]) -> None:
    """Appointments and events the scenario's counts ask for. Moved ones start in the pre
    snapshot with the same duration; cancelled ones keep their time."""
    ap = rec["Appointment"]
    ev = rec["Event"]
    for k in range(int(ap["modified"])):
        ev_name = f"EVT-M{k:04d}"
        pre_t["appointments"].append(
            {
                "name": f"APPT-M{k:04d}",
                "creation": "2026-12-18 04:00:00.000000",
                "modified": "2026-12-18 04:00:00.000000",
                "status": "Open",
                "scheduled_time": "2026-12-18 05:00:00.000000",
                "calendar_event": ev_name,
                "ai_service_code": "SVC-1",
            }
        )
        post_t["appointments"].append(
            {
                "name": f"APPT-M{k:04d}",
                "creation": "2026-12-18 04:00:00.000000",
                "modified": "2026-12-18 05:02:00.000000",
                "status": "Open",
                "scheduled_time": "2026-12-18 06:30:00.000000",
                "calendar_event": ev_name,
                "ai_service_code": "SVC-1",
            }
        )
    for k in range(int(ev["moved"])):
        ev_name = f"EVT-M{k:04d}"
        pre_t["events"].append(
            {
                "name": ev_name,
                "creation": "2026-12-18 04:00:00.000000",
                "modified": "2026-12-18 04:00:00.000000",
                "starts_on": "2026-12-18 05:00:00.000000",
                "ends_on": "2026-12-18 06:00:00.000000",
            }
        )
        post_t["events"].append(
            {
                "name": ev_name,
                "creation": "2026-12-18 04:00:00.000000",
                "modified": "2026-12-18 05:02:00.000000",
                "starts_on": "2026-12-18 06:30:00.000000",
                "ends_on": "2026-12-18 07:30:00.000000",
            }
        )
    for k in range(int(ap["cancelled"])):
        pre_t["appointments"].append(
            {
                "name": f"APPT-C{k:04d}",
                "creation": "2026-12-18 04:00:00.000000",
                "modified": "2026-12-18 04:00:00.000000",
                "status": "Open",
                "scheduled_time": "2026-12-18 07:00:00.000000",
                "ai_service_code": "SVC-1",
            }
        )
        post_t["appointments"].append(
            {
                "name": f"APPT-C{k:04d}",
                "creation": "2026-12-18 04:00:00.000000",
                "modified": "2026-12-18 05:02:00.000000",
                "status": "Cancelled",
                "scheduled_time": "2026-12-18 07:00:00.000000",
                "ai_service_code": "SVC-1",
            }
        )
    for k in range(int(ap["new"])):
        new_event: str | None = f"EVT-N{k:04d}" if k < int(ev["new"]) else None
        post_t["appointments"].append(
            {
                "name": f"APPT-N{k:04d}",
                "creation": SITE_START,
                "modified": SITE_START,
                "status": ap.get("status", "Open"),
                "scheduled_time": "2026-12-18 06:00:00.000000",
                "calendar_event": new_event,
                "ai_service_code": "SVC-1",
            }
        )
    for k in range(int(ev["new"])):
        post_t["events"].append(
            {
                "name": f"EVT-N{k:04d}",
                "creation": SITE_START,
                "modified": SITE_START,
                "starts_on": "2026-12-18 06:00:00.000000",
                "ends_on": "2026-12-18 07:00:00.000000",
            }
        )


def _eval(
    pre: dict[str, Any], post: dict[str, Any], scenario: str, recipients: int = 1
) -> dict[str, Any]:
    return ah.evaluate_ah_check(
        scenario,
        CALL_KEY,
        pre,
        post,
        EXPECTED,
        staff_sha=STAFF_SHA,
        runtime_sha=RUNTIME_SHA,
        recipients=recipients,
        idle_minutes=15,
        run_id=RUN_ID,
    )


def _rule(result: dict[str, Any], name: str) -> bool:
    hits = [r["ok"] for r in result["results"] if r["rule"] == name]
    assert hits, f"no rule named {name!r}"
    return bool(hits[0])


def _never_pair(
    *, session: bool = True, events: tuple[str, ...] = ("call.requested", "call.ended")
) -> tuple[dict[str, Any], dict[str, Any]]:
    post_t = _empty()
    if session:
        post_t["sessions"].append(_session(outcome="ai_unavailable"))
    for seq, reason in enumerate(events, start=1):
        post_t["lifecycle"].append(_life(seq, reason, {}))
    return _snap("pre-run", PRE_PAIR, _empty()), _snap("post-hangup", POST_PAIR, post_t)


# ---- T-P1: the SQL is read only, bounded and free of forbidden columns ----------------------


def test_t_p1_sql_is_read_only_bounded_and_selects_no_forbidden_columns() -> None:
    sql = ah.AH_SQL
    assert "READ ONLY" in sql
    assert "WITH CONSISTENT SNAPSHOT" in sql
    assert "REPEATABLE READ" in sql
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|REPLACE)\b", sql, re.IGNORECASE)
    row_lines = [line for line in sql.splitlines() if "'t', 'row'" in line]
    assert row_lines
    assert all("LIMIT" in line for line in row_lines)
    for col in ("segments", "chat_context", "description", "owner"):
        assert f"`{col}`" not in sql
    for line in sql.splitlines():
        if "`content`" in line:
            assert "LIKE" in line
        if "`receiver`" in line or "`for_user`" in line or "`allocated_to`" in line:
            assert "SHA2(" in line
        if "`subject`" in line:
            assert "CASE" in line


# ---- T-P2: the parser round trip and its refusals -----------------------------------------


def _render(tables: dict[str, list[dict[str, Any]]]) -> str:
    lines = [
        json.dumps({"t": "started_at", "utc": "2026-12-18T09:00:04.000000"}),
        json.dumps({"t": "taken_at", "utc": "2026-12-18T09:00:05.000000"}),
    ]
    for _key, doctype, _cols, _where in ah.AH_TABLES:
        lines.append(json.dumps({"t": "engine", "table": f"tab{doctype}", "engine_name": "InnoDB"}))
    for key, _doctype, _cols, _where in ah.AH_TABLES:
        rows = tables.get(key, [])
        lines.append(json.dumps({"t": "count", "key": key, "n": len(rows)}))
        for row in rows:
            lines.append(json.dumps({"t": "row", "key": key, **_fill(key, row)}))
    lines.append(json.dumps({"t": "end"}))
    return "\n".join(lines) + "\n"


def _mutate(text: str, fn: Callable[[dict[str, Any]], dict[str, Any] | None]) -> str:
    out = []
    for line in text.splitlines():
        item = fn(json.loads(line))
        if item is not None:
            out.append(json.dumps(item))
    return "\n".join(out) + "\n"


def test_t_p2_parse_round_trip_and_refusals() -> None:
    rows = [{"name": "HD-0001", "creation": SITE_START, "modified": SITE_END, "status": "Open"}]
    text = _render({"tickets": rows})
    parsed = ah.parse_ah_output(text)
    assert parsed["started_at"] == "2026-12-18T09:00:04.000000+00:00"
    assert parsed["tables"]["tickets"] == [_fill("tickets", rows[0])]

    with pytest.raises(ValueError):
        ah.parse_ah_output("\n".join(text.splitlines()[:-1]) + "\n")

    def non_innodb(item: dict[str, Any]) -> dict[str, Any]:
        if item.get("t") == "engine" and item.get("table") == "tabHD Ticket":
            item["engine_name"] = "MyISAM"
        return item

    with pytest.raises(ValueError):
        ah.parse_ah_output(_mutate(text, non_innodb))

    def bad_count(item: dict[str, Any]) -> dict[str, Any]:
        if item.get("t") == "count" and item.get("key") == "tickets":
            item["n"] = 5
        return item

    with pytest.raises(ValueError):
        ah.parse_ah_output(_mutate(text, bad_count))

    def extra_key(item: dict[str, Any]) -> dict[str, Any]:
        if item.get("t") == "row" and item.get("key") == "tickets":
            item["extra"] = 1
        return item

    with pytest.raises(ValueError):
        ah.parse_ah_output(_mutate(text, extra_key))

    dup = _render({"tickets": [rows[0], dict(rows[0])]})
    with pytest.raises(ValueError):
        ah.parse_ah_output(dup)


# ---- T-P3: every scenario passes its own synthetic pair -----------------------------------


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_t_p3_each_scenario_passes(scenario: str) -> None:
    pre, post = _pair(scenario)
    result = _eval(pre, post, scenario)
    failed = [r["rule"] for r in result["results"] if not r["ok"]]
    assert result["status"] == "PASS", failed
    assert all(r["ok"] for r in result["results"])


# ---- T-P4: each named mutation fails the named rule ---------------------------------------


def _drop(key: str, pred: Callable[[dict[str, Any]], bool]) -> Callable[..., None]:
    def run(post: dict[str, Any], _exp: dict[str, Any]) -> None:
        post["tables"][key] = [r for r in post["tables"][key] if not pred(r)]

    return run


def _add(key: str, row: dict[str, Any]) -> Callable[..., None]:
    def run(post: dict[str, Any], _exp: dict[str, Any]) -> None:
        post["tables"][key].append(_fill(key, row))

    return run


def _mut_lifecycle_drop(reason: str) -> Callable[..., None]:
    def run(post: dict[str, Any], _exp: dict[str, Any]) -> None:
        rows = post["tables"]["lifecycle"]
        idx = next(i for i, r in enumerate(rows) if r["reason"] == reason)
        del rows[idx]

    return run


def _mut_transcript_late(post: dict[str, Any], _exp: dict[str, Any]) -> None:
    post["tables"]["transcripts"][0]["creation"] = "2026-12-18 05:09:00.000000"


def _mut_pointer_missing(post: dict[str, Any], _exp: dict[str, Any]) -> None:
    post["tables"]["pointers"] = [
        p for p in post["tables"]["pointers"] if p["reference_name"] != CRM_NAME
    ]


def _mut_ops_mismatch(post: dict[str, Any], _exp: dict[str, Any]) -> None:
    post["tables"]["op_events"] = []


def _mut_alert_subject(post: dict[str, Any], exp: dict[str, Any]) -> None:
    subject = ah._scenario_record(exp, "AH-07")["records"]["Notification Log (Alert)"]
    wrong = "waiting" if subject.get("subject") != "waiting" else "unanswered"
    for row in post["tables"]["notifications"]:
        if row["type"] == "Alert":
            row["subject_kind"] = wrong


def _mut_ticket_type(post: dict[str, Any], exp: dict[str, Any]) -> None:
    spec = ah._scenario_record(exp, "AH-08")["records"]["HD Ticket"]["ticket_type"]
    post["tables"]["tickets"][0]["ticket_type"] = "Booking" if spec != "Booking" else "Enquiry"


def _mut_staff_segments(post: dict[str, Any], _exp: dict[str, Any]) -> None:
    post["tables"]["transcripts"][0]["staff_segments"] = "9"


def _mut_receiver_runtime(post: dict[str, Any], _exp: dict[str, Any]) -> None:
    post["tables"]["tp_logs"][0]["receiver_sha"] = RUNTIME_SHA


def _mut_live(post: dict[str, Any], _exp: dict[str, Any]) -> None:
    post["tables"]["tickets"][0]["acc_call_live"] = "1"


def _mut_second_tp(post: dict[str, Any], _exp: dict[str, Any]) -> None:
    post["tables"]["tp_logs"].append(
        _fill(
            "tp_logs",
            {
                "name": "AI-CALL-OTHER",
                "creation": "2026-12-18 05:02:00.000000",
                "modified": SITE_END,
                "status": "Completed",
                "duration": "60",
                "receiver_sha": STAFF_SHA,
                "has_recording": "0",
            },
        )
    )


def _mut_stray_ticket(post: dict[str, Any], _exp: dict[str, Any]) -> None:
    post["tables"]["tickets"].append(
        _fill(
            "tickets",
            {
                "name": "HD-0777",
                "creation": SITE_START,
                "modified": SITE_START,
                "acc_call_live": "0",
                "has_contact": "0",
            },
        )
    )


def _mut_no_staff_joined(post: dict[str, Any], _exp: dict[str, Any]) -> None:
    rows = post["tables"]["lifecycle"]
    rows[:] = [r for r in rows if r["reason"] != "staff.joined"]


MUTATIONS: list[tuple[str, str, Callable[[dict[str, Any], dict[str, Any]], None], str]] = [
    (
        "AH-02",
        "plus a new Appointment",
        _add(
            "appointments",
            {
                "name": "APPT-X",
                "creation": SITE_START,
                "status": "Open",
                "scheduled_time": "2026-12-18 06:00:00.000000",
            },
        ),
        "Appointment: new count",
    ),
    (
        "AH-02",
        "plus a CRM Lead",
        _add("leads", {"name": "LEAD-X", "creation": SITE_START}),
        "CRM Lead: none new",
    ),
    ("AH-07", "ToDo removed", _drop("todos", lambda r: True), "ToDo (HD Ticket): count"),
    (
        "AH-07",
        "an Email Queue row",
        _add("email_queue", {"name": "EQ-X", "creation": SITE_START}),
        "Email Queue: none new",
    ),
    ("AH-05", "TP receiver_sha = runtime", _mut_receiver_runtime, "TP Call Log: receiver"),
    ("AH-06", "staff_segments = 9", _mut_staff_segments, "AI Call Transcript: staff segments"),
    ("AH-08", "ticket_type differs", _mut_ticket_type, "HD Ticket: fields match the scenario"),
    ("AH-02", "a stray new ticket", _mut_stray_ticket, "HD Ticket: no stray new ticket"),
    ("AH-02", "a second new TP row", _mut_second_tp, f"TP Call Log: one new row named {TP_NAME}"),
    ("AH-02", "acc_call_live = 1", _mut_live, "HD Ticket: acc_call_live cleared"),
    (
        "AH-06",
        "lifecycle missing hold.ended",
        _mut_lifecycle_drop("hold.ended"),
        "lifecycle counts match the scenario",
    ),
    (
        "AH-02",
        "transcript after the session ended",
        _mut_transcript_late,
        "AI Call Transcript: stored before the session ended",
    ),
    (
        "AH-02",
        "missing pointer comment on the CRM log",
        _mut_pointer_missing,
        f"AI Call Transcript: one pointer comment on {CRM_NAME}",
    ),
    (
        "AH-02",
        "operation_events mismatch",
        _mut_ops_mismatch,
        "operation events match the scenario",
    ),
    (
        "AH-07",
        "Alert subject_kind differs",
        _mut_alert_subject,
        "Notification Log (Alert): subject kind",
    ),
    ("AH-05", "no staff.joined", _mut_no_staff_joined, "MIS split matches the scenario"),
]


@pytest.mark.parametrize(
    ("scenario", "label", "mutate", "rule"), MUTATIONS, ids=[m[1] for m in MUTATIONS]
)
def test_t_p4_each_mutation_fails_its_named_rule(
    scenario: str, label: str, mutate: Callable[[dict[str, Any], dict[str, Any]], None], rule: str
) -> None:
    pre, post = _pair(scenario)
    mutate(post, EXPECTED)
    result = _eval(pre, post, scenario)
    assert result["status"] == "FAIL"
    assert _rule(result, rule) is False


def test_t_p4_no_staff_joined_is_also_a_lifecycle_count_failure() -> None:
    pre, post = _pair("AH-05")
    _mut_no_staff_joined(post, EXPECTED)
    result = _eval(pre, post, "AH-05")
    assert _rule(result, "lifecycle counts match the scenario") is False


# ---- T-P5: never connected -----------------------------------------------------------------


def test_t_p5_session_with_only_requested_and_ended_is_never_connected() -> None:
    pre, post = _never_pair()
    assert _eval(pre, post, "AH-01")["status"] == "NEVER_CONNECTED"


def test_t_p5_no_session_and_no_events_is_never_connected() -> None:
    pre, post = _never_pair(session=False, events=())
    assert _eval(pre, post, "AH-01")["status"] == "NEVER_CONNECTED"


def test_t_p5_never_connected_with_a_tp_row_is_not_never_connected() -> None:
    pre, post = _pair("AH-01")
    post["tables"]["lifecycle"] = [
        r for r in post["tables"]["lifecycle"] if r["reason"] != "call.connected"
    ]
    assert _eval(pre, post, "AH-01")["status"] != "NEVER_CONNECTED"


def test_t_p5_never_connected_with_a_new_ticket_fails() -> None:
    pre, post = _never_pair()
    post["tables"]["tickets"] = [_fill("tickets", {"name": "HD-0900", "creation": SITE_START})]
    assert _eval(pre, post, "AH-01")["status"] == "FAIL"


# ---- T-P6: session expiry is INCOMPLETE, not PASS and not FAIL -----------------------------


def _expired_pair(**session_over: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    pre, post = _pair("AH-01")
    post["tables"]["tp_logs"][0]["status"] = "In Progress"
    post["tables"]["transcripts"] = []
    post["tables"]["lifecycle"] = [
        r for r in post["tables"]["lifecycle"] if r["reason"] != "call.ended"
    ]
    session = post["tables"]["sessions"][0]
    session["ended_at"] = None
    session["state"] = "active"
    session.update(session_over)
    return pre, post


def test_t_p6_expired_by_expiry_time_is_incomplete() -> None:
    pre, post = _expired_pair(expires_at="2026-12-18 05:10:00.000000")
    result = _eval(pre, post, "AH-01")
    assert result["status"] == "INCOMPLETE"
    assert result["incomplete_reason"] == "session_expired"
    assert {"call_log_end", "transcript", "call.ended"} <= set(result["missing_writes"])


def test_t_p6_expired_by_idle_rule_is_incomplete() -> None:
    pre, post = _expired_pair(
        expires_at=SITE_EXPIRES_LATE, last_activity_at="2026-12-18 05:10:00.000000"
    )
    result = _eval(pre, post, "AH-01")
    assert result["status"] == "INCOMPLETE"
    assert result["incomplete_reason"] == "session_expired"


def test_t_p6_not_expired_in_progress_is_a_finalization_fail() -> None:
    pre, post = _expired_pair(expires_at=SITE_EXPIRES_LATE, last_activity_at=SITE_ACTIVE)
    result = _eval(pre, post, "AH-01")
    assert result["status"] == "FAIL"
    assert (
        _rule(
            result,
            "finalization complete at post-hangup snapshot "
            "(re-take it after the 10-minute finalize window)",
        )
        is False
    )


# ---- T-P7: binding -------------------------------------------------------------------------


def test_t_p7_post_run_id_mismatch_fails_the_snapshot_rule() -> None:
    pre, post = _pair("AH-01")
    post["run_id"] = "run-other"
    result = _eval(pre, post, "AH-01")
    assert result["status"] == "FAIL"
    assert _rule(result, "snapshots usable and bound to this run") is False


def test_t_p7_pre_taken_after_post_started_fails() -> None:
    pre, post = _pair("AH-01")
    pre["taken_at"] = "2026-12-18T10:00:30.000000+00:00"
    result = _eval(pre, post, "AH-01")
    assert result["status"] == "FAIL"
    assert _rule(result, "snapshots usable and bound to this run") is False


def test_t_p7_session_already_in_pre_fails() -> None:
    pre, post = _pair("AH-01")
    pre["tables"]["sessions"] = [_session()]
    result = _eval(pre, post, "AH-01")
    assert result["status"] == "FAIL"
    assert _rule(result, "call started after the pre-run snapshot") is False


# ---- T-P8: the CLI and its exit codes -------------------------------------------------------


def _write_pair(tmp_path: Path, pre: dict[str, Any], post: dict[str, Any] | None) -> Path:
    run = tmp_path / "run"
    snaps = run / "record-snapshots"
    snaps.mkdir(parents=True)
    (snaps / "ah-pre-run.json").write_text(json.dumps(pre), encoding="utf-8")
    if post is not None:
        (snaps / "ah-post-hangup.json").write_text(json.dumps(post), encoding="utf-8")
    return run


def _check_argv(run: Path, *, scenario: str = "AH-01", call_key: str = CALL_KEY) -> list[str]:
    return [
        "ah-check",
        "--run-dir",
        str(run),
        "--scenario",
        scenario,
        "--call-key",
        call_key,
        "--run-id",
        RUN_ID,
        "--staff-user",
        STAFF,
        "--runtime-user",
        RUNTIME,
    ]


def test_t_p8_pass_writes_both_files_and_exits_zero(tmp_path: Path) -> None:
    pre, post = _pair("AH-01")
    run = _write_pair(tmp_path, pre, post)
    assert acc_voice_records.main(_check_argv(run)) == 0
    result = json.loads((run / "records-ah-check.json").read_text(encoding="utf-8"))
    assert result["status"] == "PASS"
    claim = json.loads((run / "claim-review.json").read_text(encoding="utf-8"))
    assert claim["verdict"] == "pending_review"
    assert [c["id"] for c in claim["claims"]] == EXPECTED_CLAIMS["AH-01"]


EXPECTED_CLAIMS = {s: ah._scenario_record(EXPECTED, s)["claims"] for s in SCENARIOS}


def test_t_p8_incomplete_exits_five(tmp_path: Path) -> None:
    pre, post = _expired_pair(expires_at="2026-12-18 05:10:00.000000")
    run = _write_pair(tmp_path, pre, post)
    assert acc_voice_records.main(_check_argv(run)) == 5


def test_t_p8_never_connected_exits_six(tmp_path: Path) -> None:
    pre, post = _never_pair()
    run = _write_pair(tmp_path, pre, post)
    assert acc_voice_records.main(_check_argv(run)) == 6


def test_t_p8_bad_call_key_is_usage(tmp_path: Path) -> None:
    pre, post = _pair("AH-01")
    run = _write_pair(tmp_path, pre, post)
    assert acc_voice_records.main(_check_argv(run, call_key="bogus")) == 2


def test_t_p8_missing_post_snapshot_fails(tmp_path: Path) -> None:
    pre, _post = _pair("AH-01")
    run = _write_pair(tmp_path, pre, None)
    assert acc_voice_records.main(_check_argv(run)) == 1


# ---- T-P9: the snapshot command, with the bench call replaced ------------------------------


def test_t_p9_snapshot_writes_the_schema_when_the_read_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = _render({})
    monkeypatch.setattr(acc_voice_records, "run_bench_mariadb", lambda **_kw: text)
    out = tmp_path / "ah-pre-run.json"
    code = acc_voice_records.main(
        ["ah-snapshot", "--label", "pre-run", "--run-id", RUN_ID, "--site", SITE, "--out", str(out)]
    )
    assert code == 0
    assert json.loads(out.read_text(encoding="utf-8"))["schema"] == ah.AH_SCHEMA


def test_t_p9_snapshot_failure_exits_one_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**_kw: Any) -> str:
        raise RuntimeError("bench mariadb failed")

    monkeypatch.setattr(acc_voice_records, "run_bench_mariadb", boom)
    out = tmp_path / "ah-pre-run.json"
    code = acc_voice_records.main(
        ["ah-snapshot", "--label", "pre-run", "--run-id", RUN_ID, "--site", SITE, "--out", str(out)]
    )
    assert code == 1
    assert not out.exists()


# ---- T-P10: no raw user in any output -------------------------------------------------------


def test_t_p10_no_raw_user_in_outputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pre, post = _pair("AH-05")
    run = _write_pair(tmp_path, pre, post)
    acc_voice_records.main(_check_argv(run, scenario="AH-05"))
    printed = capsys.readouterr().out
    files = [p.read_text(encoding="utf-8") for p in run.rglob("*.json")]
    report = {"printed": printed, "files": files}
    assert STAFF not in json.dumps(report)
    assert RUNTIME not in json.dumps(report)
