"""Tagged round reset (S3-6): offline tests with an in-memory backend. No site, no network.

The fake implements the same Backend protocol as the Frappe backend. Every write is logged, so the
invariants can be asserted directly: a plan writes nothing, a default apply deletes nothing,
RETAINED doctypes and evidence rows are never written, and no write carries an ai_* key.
"""

from __future__ import annotations

import inspect
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import acc_round_reset as rr
from acc_round_reset import RoundResetRefused

RUN = "acc-ah-protocol-r1-20261218"
OTHER_RUN = "acc-ah-protocol-r2-20261218"
SITE = "demo-site.test"
CREATED = "2026-12-01 09:00:00"
ROUND_DAY_CREATED = "2026-12-18 09:00:00"
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
FRESH_MARKER = {"site": SITE, "taken_at": "2026-12-18T10:00:00Z"}
CALL_KEY = "acc-call-" + "0" * 26
SYN = rr.SYNTHETIC_TAG


class FakeBackend:
    """In-memory site. ``log`` holds every write as a tuple; ``commits`` counts commits."""

    def __init__(self, *, user: str = "Administrator", absent: tuple[str, ...] = ()) -> None:
        self.user_name = user
        self.absent = set(absent)
        # The site the backend is connected to, and its config: the demo marker and allowlist.
        self.site = SITE
        self.conf: dict[str, Any] = {
            rr.DEMO_MARKER_KEY: rr.DEMO_MARKER_VALUE,
            rr.DEMO_RESET_SITES_KEY: [SITE],
        }
        self.docs: dict[tuple[str, str], dict[str, Any]] = {}
        self.todos: dict[tuple[str, str], int] = {}
        self.sessions: list[tuple[str, str]] = []  # (session name, external ref)
        self.session_times: dict[str, str] = {}  # session name -> creation
        self.operations: list[tuple[str, str, str, str]] = []  # (op, session, target dt, name)
        self.op_info: dict[str, tuple[str, str]] = {}  # op name -> (kind, creation)
        self.events: dict[str, str] = {}
        self.handoffs: dict[str, list[str]] = {}
        self.call_logs: dict[str, list[tuple[str, str]]] = {}
        self.lifecycle: dict[str, list[str]] = {}  # call key -> AI Action Log call.lifecycle names
        self.verified: dict[str, str] = {}  # AI Session name -> verified Contact name
        # HD Ticket name -> the AI Session that created it (its ai_session field). Set with link().
        self.ticket_sessions: dict[str, str] = {}
        self.link_blocked: set[str] = set()  # rows Frappe refuses to delete (LinkExistsError)
        self.deleted_documents: list[tuple[str, str]] = []
        self.versions: list[tuple[str, str]] = []
        self.fail_on: set[str] = set()
        self.log: list[tuple[Any, ...]] = []
        self.savepoints: list[str] = []
        self.rolled_back: list[str] = []
        self.commits = 0

    def add(
        self,
        doctype: str,
        name: str,
        *,
        status: str | None = None,
        creation: str = CREATED,
        tags: tuple[str, ...] = (),
    ) -> None:
        self.docs[(doctype, name)] = {"status": status, "creation": creation, "tags": set(tags)}

    def _row(self, doctype: str, name: str) -> dict[str, Any]:
        return self.docs[(doctype, name)]

    def _maybe_fail(self, name: str) -> None:
        if name in self.fail_on:
            raise RuntimeError("injected")

    # --- reads
    def user(self) -> str:
        return self.user_name

    def site_name(self) -> str:
        return self.site

    def site_config(self) -> dict[str, Any]:
        return self.conf

    def has_table(self, doctype: str) -> bool:
        return doctype not in self.absent

    def rows(self, doctype: str, field: str | None) -> list[tuple[str, str | None, str]]:
        out = []
        for (dt, name), doc in sorted(self.docs.items()):
            if dt == doctype:
                out.append((name, doc["status"] if field else None, doc["creation"]))
        return out

    def tag_map(self, doctype: str) -> dict[str, set[str]]:
        return {name: set(doc["tags"]) for (dt, name), doc in self.docs.items() if dt == doctype}

    def tag_links_for_run(self, run: str) -> list[tuple[str, str]]:
        return [key for key, doc in self.docs.items() if run in doc["tags"]]

    def exists(self, doctype: str, name: str) -> bool:
        return (doctype, name) in self.docs

    def creation_of(self, doctype: str, name: str) -> str:
        return str(self._row(doctype, name)["creation"])

    def session_contact(self, session: str) -> str | None:
        return self.verified.get(session)

    def open_assignments(self, doctype: str, name: str) -> int:
        return self.todos.get((doctype, name), 0)

    def add_session(self, name: str, ref: str, creation: str = ROUND_DAY_CREATED) -> None:
        self.sessions.append((name, ref))
        self.session_times[name] = creation

    def add_op(
        self,
        op: str,
        session: str,
        dt: str,
        name: str,
        *,
        kind: str = "booking.book",
        created: str = ROUND_DAY_CREATED,
    ) -> None:
        self.operations.append((op, session, dt, name))
        self.op_info[op] = (kind, created)

    def sessions_by_ref(self, call_key: str) -> list[str]:
        return [name for name, ref in self.sessions if ref == call_key]

    def session_creation(self, session: str) -> str:
        return self.session_times.get(session, "")

    def operations_for_session(self, session: str) -> list[tuple[str, str, str]]:
        return [(op, dt, name) for op, s, dt, name in self.operations if s == session]

    def operations_on(self, doctype: str, name: str) -> list[tuple[str, str, str, str]]:
        rows = [
            (op, s, self.op_info[op][0], self.op_info[op][1])
            for op, s, dt, target in self.operations
            if (dt, target) == (doctype, name)
        ]
        return sorted(rows, key=lambda row: (row[3], row[0]))

    def ticket_ai_session(self, name: str) -> str | None:
        return self.ticket_sessions.get(name)

    def appointment_event(self, appointment: str) -> str | None:
        return self.events.get(appointment)

    def appointments_for_event(self, event: str) -> list[str]:
        return [appointment for appointment, e in self.events.items() if e == event]

    def handoff_tickets(self, session: str) -> list[str]:
        return self.handoffs.get(session, [])

    def call_logs_for_session(self, session: str) -> list[tuple[str, str]]:
        return self.call_logs.get(session, [])

    def lifecycle_rows(self, call_key: str) -> list[str]:
        return self.lifecycle.get(call_key, [])

    def link(self, doctype: str, name: str, session: str) -> None:
        """The AI created this HD Ticket in ``session`` (its ai_session, as Frappe reads it)."""
        assert doctype == "HD Ticket"
        self.ticket_sessions[name] = session

    def tickets_for_session(self, session: str) -> list[str]:
        return sorted(name for name, s in self.ticket_sessions.items() if s == session)

    # --- writes (logged)
    def add_tag(self, doctype: str, name: str, tag: str) -> None:
        self._maybe_fail(name)
        self.log.append(("add_tag", doctype, name, tag))
        self._row(doctype, name)["tags"].add(tag)

    def set_field(self, doctype: str, name: str, field: str, value: str) -> None:
        self._maybe_fail(name)
        self.log.append(("set_field", doctype, name, field, value))
        self._row(doctype, name)["status"] = value

    def close_assignments(self, doctype: str, name: str) -> None:
        self.log.append(("close_assignments", doctype, name))
        self.todos[(doctype, name)] = 0

    def delete(self, doctype: str, name: str, *, permanently: bool) -> None:
        if name in self.link_blocked:
            raise RoundResetRefused("link_exists")  # as FrappeBackend raises on LinkExistsError
        self.log.append(("delete", doctype, name, permanently))
        del self.docs[(doctype, name)]
        if not permanently:
            self.deleted_documents.append((doctype, name))

    def delete_versions(self, doctype: str, name: str) -> None:
        self.log.append(("delete_versions", doctype, name))
        self.versions = [v for v in self.versions if v != (doctype, name)]

    def deleted_document_count(self, doctype: str, name: str) -> int:
        return sum(1 for d in self.deleted_documents if d == (doctype, name))

    def savepoint(self, name: str) -> None:
        self.savepoints.append(name)

    def rollback(self, name: str) -> None:
        self.rolled_back.append(name)

    def commit(self) -> None:
        self.commits += 1

    def writes(self) -> list[tuple[Any, ...]]:
        return list(self.log)


def baseline_backend() -> FakeBackend:
    b = FakeBackend()
    b.add("Appointment", "APMT-BASE", status="Open", tags=(rr.BASELINE_TAG,))
    b.add("HD Ticket", "TKT-BASE", status="Closed", tags=(rr.BASELINE_TAG,))
    b.add("Contact", "CON-BASE", tags=(rr.BASELINE_TAG,))
    b.add("AI Operation Event", "AOE-BASE")
    return b


def baseline_snapshot() -> dict[str, Any]:
    return rr.take_snapshot(
        baseline_backend(), label="P07", run=RUN, taken_at="2026-12-17T09:00:00Z"
    )


BASE = rr.baseline_pairs(baseline_snapshot())  # the P-07 membership the tag step receives
ROUND = [CALL_KEY]  # the round manifest's call keys in the standard round


def standard_backend(**kwargs: Any) -> FakeBackend:
    """Baseline rows plus one round's rows (run-tagged) and one other run's row."""
    b = baseline_backend()
    b.user_name = kwargs.get("user", "Administrator")
    b.absent = set(kwargs.get("absent", ()))
    b.add("Appointment", "APMT-R1", status="Open", tags=(RUN, SYN))
    b.todos[("Appointment", "APMT-R1")] = 1
    b.add("Event", "EVT-R1", status="Open", tags=(RUN, SYN))
    b.events["APMT-R1"] = "EVT-R1"
    b.add("HD Ticket", "TKT-R1", status="Open", tags=(RUN, SYN))
    b.add("Contact", "CON-R1", creation=ROUND_DAY_CREATED, tags=(RUN, SYN))
    b.add("AI Operation Event", "AOE-R1", tags=(RUN, SYN))
    b.add("AI Operation", "AOP-R1", tags=(RUN, SYN))
    b.add("TP Call Log", "AI-CALL-R1", tags=(RUN, SYN))
    # The round's own protected record names the call: the trusted call-to-round evidence.
    b.add("AI Session", "AI-SESSION-R1", tags=(RUN, SYN))
    b.add_session("AI-SESSION-R1", CALL_KEY)
    b.add_op("AOP-R1", "AI-SESSION-R1", "Appointment", "APMT-R1")
    return b


def plan_default(b: FakeBackend) -> tuple[dict[str, Any], dict[str, Any]]:
    return rr.build_plan(
        b,
        run=RUN,
        hard=False,
        baseline_set=BASE,
        marker=None,
        site=SITE,
        now=NOW,
        call_keys=ROUND,
    )


def apply_default(
    b: FakeBackend, confirm: str, operator: str = "round-operator", marker: Any = FRESH_MARKER
) -> dict[str, Any]:
    return rr.apply_reset(
        b,
        run=RUN,
        hard=False,
        baseline_set=BASE,
        marker=marker,
        site=SITE,
        now=NOW,
        confirm_hash=confirm,
        operator=operator,
        call_keys=ROUND,
    )


def apply_hard(b: FakeBackend, confirm: str, marker: Any = FRESH_MARKER) -> dict[str, Any]:
    return rr.apply_reset(
        b,
        run=RUN,
        hard=True,
        baseline_set=BASE,
        marker=marker,
        site=SITE,
        now=NOW,
        confirm_hash=confirm,
        operator="round-operator",
        call_keys=ROUND,
    )


def test_plan_is_read_only() -> None:
    b = standard_backend()
    plan, pre = plan_default(b)
    assert b.writes() == []
    assert b.commits == 0
    assert b.savepoints == []
    assert pre["schema"] == rr.SNAPSHOT_SCHEMA
    assert plan["plan_hash"] == rr.plan_hash(RUN, SITE, "default", plan["actions"])


def test_default_apply_deletes_nothing() -> None:
    b = standard_backend()
    before = rr.take_snapshot(b, label="pre", run=RUN, taken_at="2026-12-18T11:00:00Z")
    plan, _ = plan_default(b)
    result = apply_default(b, plan["plan_hash"])
    assert [w for w in b.writes() if w[0] == "delete"] == []
    assert b.deleted_documents == []
    after = result["post"]
    for dt, count in before["counts"].items():
        assert after["counts"][dt] >= count
    assert result["result"]["status"] == "PASS"
    assert b.commits == 1


def test_neutralises_only_exact_run_tag() -> None:
    b = standard_backend()
    b.add("HD Ticket", "TKT-OTHER-RUN", status="Open", tags=(OTHER_RUN,))
    b.add("HD Ticket", "TKT-UNTAGGED", status="Open")
    plan, _ = plan_default(b)
    apply_default(b, plan["plan_hash"])
    assert b.docs[("HD Ticket", "TKT-R1")]["status"] == "Closed"
    assert b.docs[("HD Ticket", "TKT-OTHER-RUN")]["status"] == "Open"
    assert b.docs[("HD Ticket", "TKT-UNTAGGED")]["status"] == "Open"


def test_other_run_and_baseline_rows_untouched() -> None:
    b = standard_backend()
    b.add("HD Ticket", "TKT-OTHER-RUN", status="Open", tags=(OTHER_RUN,))
    # A row tagged with this run but named in the baseline is skipped, not touched.
    b.add("Appointment", "APMT-EDGE", status="Open", tags=(RUN, SYN))
    pairs = rr.baseline_pairs(baseline_snapshot()) | {("Appointment", "APMT-EDGE")}
    plan, _ = rr.build_plan(
        b, run=RUN, hard=False, baseline_set=pairs, marker=None, site=SITE, now=NOW, call_keys=ROUND
    )
    touched = {w[2] for w in b.writes()} | {a["name"] for a in plan["actions"]}
    assert "TKT-OTHER-RUN" not in touched
    assert "APMT-BASE" not in touched
    assert "TKT-BASE" not in touched
    assert "CON-BASE" not in touched
    assert "APMT-EDGE" not in touched
    assert {"doctype": "Appointment", "name": "APMT-EDGE", "reason": "baseline_row"} in plan[
        "skipped"
    ]


def test_retained_doctypes_never_written() -> None:
    b = standard_backend()
    plan, _ = plan_default(b)
    result = apply_default(b, plan["plan_hash"])
    written = {w[1] for w in b.writes()}
    assert not written & set(rr.RETAINED)
    assert result["result"]["errors"] == []
    retained_skips = {s["name"] for s in plan["skipped"] if s["reason"] == "retained"}
    assert {"AOE-R1", "AOP-R1", "AI-CALL-R1"} <= retained_skips


def test_no_ai_fields_in_writes() -> None:
    b = standard_backend()
    plan, _ = plan_default(b)
    apply_default(b, plan["plan_hash"])
    for write in b.writes():
        if write[0] == "set_field":
            assert not write[3].startswith("ai_")
            assert write[3] == "status"
    assert any(w[0] == "set_field" for w in b.writes())


def test_apply_idempotent() -> None:
    b = standard_backend()
    plan, _ = plan_default(b)
    apply_default(b, plan["plan_hash"])
    second_plan, _ = plan_default(b)
    assert second_plan["actions"] == []
    writes_before = len(b.writes())
    apply_default(b, second_plan["plan_hash"])
    assert len(b.writes()) == writes_before
    for (dt, _name), doc in b.docs.items():
        if dt in rr.NEUTRAL and RUN in doc["tags"]:
            assert doc["status"] == rr.NEUTRAL[dt][1]
            assert rr.SUPERSEDED_TAG in doc["tags"]


def test_confirm_hash_mismatch_refused() -> None:
    b = standard_backend()
    with pytest.raises(RoundResetRefused) as exc:
        apply_default(b, "0" * 64)
    assert exc.value.code == "hash_mismatch"
    assert b.writes() == []
    assert b.commits == 0


def test_principal_recorded_and_enforced() -> None:
    b = standard_backend()
    plan, _ = plan_default(b)
    assert plan["principal"] == "Administrator"
    guest = standard_backend(user="Guest")
    with pytest.raises(RoundResetRefused) as exc:
        apply_default(guest, plan["plan_hash"])
    assert exc.value.code == "principal"
    assert guest.writes() == []


def test_absent_doctype_reported() -> None:
    b = standard_backend(absent=("AI Call Transcript",))
    plan, pre = plan_default(b)
    assert "AI Call Transcript" in pre["absent"]
    assert "AI Call Transcript" not in pre["rows"]
    assert plan["absent"] == []
    result = apply_default(b, plan["plan_hash"])
    assert result["result"]["status"] == "PASS"


def test_tag_attribution_via_session_operation_event() -> None:
    b = FakeBackend()
    b.add("Appointment", "APMT-X", status="Open", tags=(SYN,))
    b.add("Event", "EVT-X", status="Open", tags=(SYN,))
    b.add("HD Ticket", "TKT-H", status="Open", tags=(SYN,))
    b.add("AI Operation Event", "AOE-X")  # evidence row: never tagged by attribution
    b.add("AI Operation", "AOP-X")
    b.add("AI Session", "AI-SESSION-X")
    b.add_session("AI-SESSION-X", CALL_KEY)
    b.add_op("AOP-X", "AI-SESSION-X", "Appointment", "APMT-X")
    b.events["APMT-X"] = "EVT-X"
    b.handoffs["AI-SESSION-X"] = ["TKT-H"]
    b.lifecycle[CALL_KEY] = ["AI-ACTION-LC-1"]
    b.add("AI Action Log", "AI-ACTION-LC-1", tags=(RUN,))  # the round's lifecycle row
    calls = [CALL_KEY]
    plan = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=calls)
    tagged = {(a["doctype"], a["name"]) for a in plan["actions"]}
    assert tagged == {
        ("Appointment", "APMT-X"),
        ("Event", "EVT-X"),
        ("HD Ticket", "TKT-H"),
    }
    assert ("AI Operation Event", "AOE-X") not in tagged
    # Protected rows of the call are named as evidence, found by the call key, never tagged.
    assert {"doctype": "AI Session", "name": "AI-SESSION-X"} in plan["evidence"]
    assert {"doctype": "AI Operation", "name": "AOP-X"} in plan["evidence"]
    assert {"doctype": "AI Action Log", "name": "AI-ACTION-LC-1"} in plan["evidence"]
    result = rr.tag_apply(
        b,
        run=RUN,
        site=SITE,
        baseline_set=BASE,
        calls=calls,
        confirm_hash=plan["plan_hash"],
        operator="ops",
    )
    assert result["status"] == "PASS"
    assert RUN in b.docs[("Event", "EVT-X")]["tags"]
    assert RUN not in b.docs[("AI Operation Event", "AOE-X")]["tags"]
    assert RUN not in b.docs[("AI Session", "AI-SESSION-X")]["tags"]
    assert RUN not in b.docs[("AI Operation", "AOP-X")]["tags"]
    assert all(w[0] == "add_tag" for w in b.writes())
    assert not [w for w in b.writes() if w[1] in rr.PROTECTED_NO_WRITE]


def _rules(res: dict[str, Any]) -> set[str]:
    return {r["rule"] for r in res["reasons"]}


def test_compare_pass_and_each_fail_reason() -> None:
    b = standard_backend()
    plan, _ = plan_default(b)
    apply_default(b, plan["plan_hash"])
    post = rr.take_snapshot(b, label="post", run=RUN, taken_at="2026-12-18T13:00:00Z")
    assert rr.compare(baseline_snapshot(), post, RUN) == {"status": "PASS", "reasons": []}

    extra_open = rr.take_snapshot(b, label="post", run=RUN, taken_at="2026-12-18T13:00:00Z")
    extra_open["rows"]["Appointment"].append({"name": "APMT-STRAY", "state": "Open", "tags": []})
    res = rr.compare(baseline_snapshot(), extra_open, RUN)
    assert res["status"] == "FAIL"
    assert {"open_appointments_differ", "untagged_extra_rows"} <= _rules(res)

    lost_retained = rr.take_snapshot(b, label="post", run=RUN, taken_at="2026-12-18T13:00:00Z")
    lost_retained["rows"]["AI Operation Event"] = []
    assert "retained_rows_missing" in _rules(rr.compare(baseline_snapshot(), lost_retained, RUN))

    bad = {"schema": "other", "rows": {}}
    bad_res = rr.compare(baseline_snapshot(), bad, RUN)
    assert bad_res["status"] == "FAIL"
    assert _rules(bad_res) == {"snapshot_unusable"}
    assert "run_mismatch" in _rules(rr.compare(baseline_snapshot(), post, OTHER_RUN))


def test_hard_delete_refused_without_fresh_marker() -> None:
    b = standard_backend()
    pairs = rr.baseline_pairs(baseline_snapshot())
    stale = {"site": SITE, "taken_at": "2026-12-17T00:00:00Z"}
    wrong_site = {"site": "other-site.test", "taken_at": "2026-12-18T10:00:00Z"}
    cases = ((None, "marker_missing"), (stale, "marker_stale"), (wrong_site, "marker_site"))
    for marker, code in cases:
        with pytest.raises(RoundResetRefused) as exc:
            rr.build_plan(
                b,
                run=RUN,
                hard=True,
                baseline_set=pairs,
                marker=marker,
                site=SITE,
                now=NOW,
                call_keys=ROUND,
            )
        assert exc.value.code == code
    assert b.writes() == []


def test_hard_delete_only_tagged_deletable() -> None:
    b = standard_backend()
    b.add("Appointment", "APMT-UNTAGGED", status="Open")
    pairs = rr.baseline_pairs(baseline_snapshot())
    plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=True,
        baseline_set=pairs,
        marker=FRESH_MARKER,
        site=SITE,
        now=NOW,
        call_keys=ROUND,
    )
    deleted = {a["name"] for a in plan["actions"] if a["op"] == "delete"}
    assert deleted == {"APMT-R1", "EVT-R1", "TKT-R1"}  # a Contact is never deleted (see below)
    assert "APMT-UNTAGGED" not in deleted
    assert "AOE-R1" not in deleted
    result = apply_hard(b, plan["plan_hash"])
    assert result["result"]["status"] == "PASS"
    assert ("Appointment", "APMT-UNTAGGED") in b.docs
    assert ("AI Operation Event", "AOE-R1") in b.docs
    assert ("Appointment", "APMT-BASE") in b.docs


def test_hard_delete_never_evidence() -> None:
    b = standard_backend()
    pairs = rr.baseline_pairs(baseline_snapshot())
    plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=True,
        baseline_set=pairs,
        marker=FRESH_MARKER,
        site=SITE,
        now=NOW,
        call_keys=ROUND,
    )
    assert all(a["doctype"] not in rr.NEVER_DELETE for a in plan["actions"] if a["op"] == "delete")
    assert "AI Operation" not in {a["doctype"] for a in plan["actions"]}
    result = apply_hard(b, plan["plan_hash"])
    deleted_dts = {w[1] for w in b.writes() if w[0] == "delete"}
    assert not deleted_dts & set(rr.NEVER_DELETE)
    assert result["result"]["errors"] == []


def test_transcript_leaves_no_deleted_document() -> None:
    b = standard_backend()
    b.add("AI Call Transcript", "TR-R1", tags=(RUN, SYN))
    b.versions.append(("AI Call Transcript", "TR-R1"))
    pairs = rr.baseline_pairs(baseline_snapshot())
    plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=True,
        baseline_set=pairs,
        marker=FRESH_MARKER,
        site=SITE,
        now=NOW,
        call_keys=ROUND,
    )
    assert {"doctype": "AI Call Transcript", "name": "TR-R1", "op": "delete"} in plan["actions"]
    result = apply_hard(b, plan["plan_hash"])
    assert result["result"]["errors"] == []
    assert ("delete", "AI Call Transcript", "TR-R1", True) in b.writes()
    assert b.deleted_document_count("AI Call Transcript", "TR-R1") == 0
    assert ("AI Call Transcript", "TR-R1") not in b.versions


def test_contact_created_before_run_refused() -> None:
    b = standard_backend()
    b.add("Contact", "CON-OLD", creation=CREATED, tags=(RUN, SYN))
    pairs = rr.baseline_pairs(baseline_snapshot())
    plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=True,
        baseline_set=pairs,
        marker=FRESH_MARKER,
        site=SITE,
        now=NOW,
        call_keys=ROUND,
    )
    assert not [a for a in plan["actions"] if a["name"] == "CON-OLD" and a["op"] == "delete"]
    assert {"doctype": "Contact", "name": "CON-OLD", "reason": "created_before_run"} in plan[
        "skipped"
    ]


def test_failed_row_is_rolled_back_and_reported() -> None:
    b = standard_backend()
    b.fail_on = {"TKT-R1"}
    plan, _ = plan_default(b)
    result = apply_default(b, plan["plan_hash"])
    assert result["result"]["status"] == "FAIL"
    assert {"doctype": "HD Ticket", "op": "neutralise", "error_class": "RuntimeError"} in result[
        "result"
    ]["errors"]
    assert b.rolled_back
    assert b.docs[("Appointment", "APMT-R1")]["status"] == "Closed"


def test_run_id_and_refusal_codes() -> None:
    assert rr.validate_run(RUN) == RUN
    for bad in ("acc-ah-protocol-r9-20261218", "acc-ah-protocol-r1-20261340", 7):
        with pytest.raises(RoundResetRefused) as exc:
            rr.validate_run(bad)
        assert exc.value.code == "run_malformed"
    assert rr.check_marker(FRESH_MARKER, SITE, NOW) is None


def test_output_has_no_values() -> None:
    b = standard_backend()
    plan, _ = plan_default(b)
    text = json.dumps(rr.summary(plan), sort_keys=True)
    for name in ("APMT-R1", "TKT-R1", "CON-R1", "APMT-BASE", "AI-SESSION-R1"):
        assert name not in text
    assert plan["plan_hash"] in text
    assert set(json.loads(text)) == {
        "run",
        "mode",
        "principal",
        "plan_hash",
        "actions",
        "skipped",
        "absent",
        "calls_without_session",
    }


def test_baseline_pairs_skip_retained_only_doctypes() -> None:
    pairs = rr.baseline_pairs(baseline_snapshot())
    assert ("Appointment", "APMT-BASE") in pairs
    assert ("Contact", "CON-BASE") in pairs
    assert ("AI Operation Event", "AOE-BASE") not in pairs


def test_verified_contact_created_this_round_is_tagged_and_neutralised() -> None:
    b = standard_backend()
    b.add("Contact", "CON-NEW", creation=ROUND_DAY_CREATED, tags=(SYN,))
    b.verified["AI-SESSION-R1"] = "CON-NEW"
    calls = [CALL_KEY]
    tag_plan = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=calls)
    assert ("Contact", "CON-NEW") in {(a["doctype"], a["name"]) for a in tag_plan["actions"]}
    tagged = rr.tag_apply(
        b,
        run=RUN,
        site=SITE,
        baseline_set=BASE,
        calls=calls,
        confirm_hash=tag_plan["plan_hash"],
        operator="ops",
    )
    assert tagged["status"] == "PASS"
    assert RUN in b.docs[("Contact", "CON-NEW")]["tags"]
    plan, _ = plan_default(b)
    assert {"doctype": "Contact", "name": "CON-NEW", "op": "tag_superseded"} in plan["actions"]
    result = apply_default(b, plan["plan_hash"])
    assert result["result"]["status"] == "PASS"
    assert rr.SUPERSEDED_TAG in b.docs[("Contact", "CON-NEW")]["tags"]
    post = rr.take_snapshot(b, label="post", run=RUN, taken_at="2026-12-18T13:00:00Z")
    assert rr.compare(baseline_snapshot(), post, RUN) == {"status": "PASS", "reasons": []}


def test_verified_contact_created_before_run_is_not_tagged() -> None:
    b = standard_backend()
    b.add("Contact", "CON-RETURNING", creation=CREATED)
    b.verified["AI-SESSION-R1"] = "CON-RETURNING"
    plan = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=[CALL_KEY])
    assert ("Contact", "CON-RETURNING") not in {(a["doctype"], a["name"]) for a in plan["actions"]}
    assert {
        "doctype": "Contact",
        "name": "CON-RETURNING",
        "reason": "created_before_run",
    } in plan["skipped"]


def test_call_logs_are_evidence_and_never_tagged() -> None:
    b = standard_backend()
    b.add("TP Call Log", "AI-CALL-AI-SESSION-R1", tags=())
    b.add("CRM Call Log", "AI-CRM-CALL-AI-SESSION-R1", tags=())
    b.call_logs["AI-SESSION-R1"] = [
        ("TP Call Log", "AI-CALL-AI-SESSION-R1"),
        ("CRM Call Log", "AI-CRM-CALL-AI-SESSION-R1"),
    ]
    calls = [CALL_KEY]
    plan = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=calls)
    assert {"doctype": "TP Call Log", "name": "AI-CALL-AI-SESSION-R1"} in plan["evidence"]
    assert {"doctype": "CRM Call Log", "name": "AI-CRM-CALL-AI-SESSION-R1"} in plan["evidence"]
    assert not {a["doctype"] for a in plan["actions"]} & set(rr.CALL_LOG_DOCTYPES)
    result = rr.tag_apply(
        b,
        run=RUN,
        site=SITE,
        baseline_set=BASE,
        calls=calls,
        confirm_hash=plan["plan_hash"],
        operator="ops",
    )
    assert result["status"] == "PASS"
    assert {"doctype": "TP Call Log", "name": "AI-CALL-AI-SESSION-R1"} in result["evidence"]
    assert not [w for w in b.writes() if w[1] in rr.CALL_LOG_DOCTYPES]
    assert RUN not in b.docs[("TP Call Log", "AI-CALL-AI-SESSION-R1")]["tags"]


def test_round_lead_refuses_the_plan() -> None:
    b = standard_backend()
    b.add("CRM Lead", "CRM-LEAD-R1", tags=(RUN, SYN))
    with pytest.raises(RoundResetRefused) as exc:
        plan_default(b)
    assert exc.value.code == "round_lead_present"
    assert b.writes() == []


def test_round_lead_fails_compare() -> None:
    b = standard_backend()
    plan, _ = plan_default(b)
    apply_default(b, plan["plan_hash"])
    b.add("CRM Lead", "CRM-LEAD-R1", tags=(RUN, SYN))
    post = rr.take_snapshot(b, label="post", run=RUN, taken_at="2026-12-18T13:00:00Z")
    res = rr.compare(baseline_snapshot(), post, RUN)
    assert res["status"] == "FAIL"
    assert "round_lead_present" in _rules(res)


def test_link_refused_delete_is_blocked_not_forced() -> None:
    b = standard_backend()
    b.link_blocked = {"TKT-R1"}
    pairs = rr.baseline_pairs(baseline_snapshot())
    plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=True,
        baseline_set=pairs,
        marker=FRESH_MARKER,
        site=SITE,
        now=NOW,
        call_keys=ROUND,
    )
    result = apply_hard(b, plan["plan_hash"])
    assert result["result"]["status"] == "FAIL"
    assert result["result"]["errors"] == []
    assert {"doctype": "HD Ticket", "op": "delete", "error_class": "link_exists"} in result[
        "result"
    ]["blocked"]
    assert ("HD Ticket", "TKT-R1") in b.docs
    assert ("Event", "EVT-R1") not in b.docs  # the unblocked rows still went
    assert ("delete", "HD Ticket", "TKT-R1", False) not in b.writes()


def test_frappe_delete_never_forces() -> None:
    source = inspect.getsource(rr.FrappeBackend.delete)
    assert "force=False" in source
    assert "force=True" not in source


def test_handoff_filter_uses_the_verified_field_name() -> None:
    # AI Handoff Grant links its session as `session` (apps/.../ai_handoff_grant.json).
    source = inspect.getsource(rr.FrappeBackend.handoff_tickets)
    assert 'filters={"session": session}' in source


# --- S3-6c: the tag step and every mode never write a protected or append-only audit doctype ---

BOUNDARY_PY = Path(__file__).resolve().parents[1] / "apps/ai_call_center/ai_call_center/boundary.py"


def _boundary_protected() -> set[str]:
    text = BOUNDARY_PY.read_text(encoding="utf-8")
    block = re.search(r"PROTECTED_DOCTYPES = frozenset\(\s*\{(.*?)\}\s*\)", text, re.S)
    assert block is not None, "boundary.PROTECTED_DOCTYPES not found"
    body = re.sub(r"#[^\n]*", "", block.group(1))  # drop comments, which quote other names
    return set(re.findall(r'"([^"]+)"', body))


def test_protected_mirror_covers_boundary() -> None:
    # AI Call Transcript is protected by the boundary but is the one protected doctype the reset
    # deletes on purpose (HARD_DELETABLE, permanent delete, its own step): mirroring it into
    # PROTECTED_NO_WRITE would make backend.delete refuse it with protected_no_write.
    assert rr.TRANSCRIPT_DOCTYPE in rr.HARD_DELETABLE
    assert rr.TRANSCRIPT_DOCTYPE not in rr.PROTECTED_NO_WRITE
    assert _boundary_protected() - {rr.TRANSCRIPT_DOCTYPE} <= set(rr.PROTECTED_NO_WRITE)
    for dt in ("AI Action Log", "AI Operation Event", "AI Event Delivery", "TP Call Log"):
        assert dt in rr.PROTECTED_NO_WRITE
    assert "Contact" not in rr.PROTECTED_NO_WRITE  # a business row, not an audit row


def _protected_backend() -> FakeBackend:
    b = standard_backend()
    b.add("AI Session", "AI-SESSION-R1", tags=(RUN, SYN))
    b.add("AI Operation", "AOP-R1", tags=(RUN, SYN))
    b.add("AI Action Log", "AI-ACTION-R1")
    b.add("AI Event Delivery", "AED-R1")
    b.add("AI Confirmation", "CONF-R1")
    b.add("AI Handoff Grant", "HG-R1")
    b.add("CRM Call Log", "AI-CRM-CALL-AI-SESSION-R1")
    b.call_logs["AI-SESSION-R1"] = [("CRM Call Log", "AI-CRM-CALL-AI-SESSION-R1")]
    b.lifecycle[CALL_KEY] = ["AI-ACTION-R1"]
    return b


def test_zero_protected_writes_in_every_mode() -> None:
    calls = [CALL_KEY]
    # plan and default apply
    b = _protected_backend()
    _plan, _ = plan_default(b)
    assert b.writes() == []
    confirm = plan_default(b)[0]["plan_hash"]
    apply_default(b, confirm)
    assert not [w for w in b.writes() if w[1] in rr.PROTECTED_NO_WRITE]
    # hard apply, with a fresh marker: the confirm hash must come from the hard plan
    b = _protected_backend()
    hard_plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=True,
        baseline_set=rr.baseline_pairs(baseline_snapshot()),
        marker=FRESH_MARKER,
        site=SITE,
        now=NOW,
        call_keys=ROUND,
    )
    apply_hard(b, hard_plan["plan_hash"])
    assert not [w for w in b.writes() if w[1] in rr.PROTECTED_NO_WRITE]
    # tag: dry run, then confirm
    b = _protected_backend()
    tag_plan = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=calls)
    assert b.writes() == []
    rr.tag_apply(
        b,
        run=RUN,
        site=SITE,
        baseline_set=BASE,
        calls=calls,
        confirm_hash=tag_plan["plan_hash"],
        operator="ops",
    )
    assert not [w for w in b.writes() if w[1] in rr.PROTECTED_NO_WRITE]
    # The round's AI Session carries the run tag from the harness (the trusted evidence). The tag
    # step must leave it exactly as it was, and never add a tag to the lifecycle row.
    assert b.docs[("AI Session", "AI-SESSION-R1")]["tags"] == {RUN, SYN}
    assert RUN not in b.docs[("AI Action Log", "AI-ACTION-R1")]["tags"]


def test_tag_apply_refuses_a_protected_action_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b = _protected_backend()
    calls = [CALL_KEY]
    plan = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=calls)
    action = {"doctype": "AI Session", "name": "AI-SESSION-R1", "op": "tag"}
    forged = {**plan, "actions": [action]}
    monkeypatch.setattr(rr, "tag_plan", lambda *_a, **_k: forged)
    with pytest.raises(RoundResetRefused) as err:
        rr.tag_apply(
            b,
            run=RUN,
            site=SITE,
            baseline_set=BASE,
            calls=calls,
            confirm_hash=plan["plan_hash"],
            operator="ops",
        )
    assert err.value.code == "protected_no_write"
    assert b.writes() == []


def _frappe_without_bench() -> rr.FrappeBackend:
    # No frappe import: _f stays unset, so any write that reached the bench would raise here.
    backend = object.__new__(rr.FrappeBackend)
    backend._read_only = False
    return backend


@pytest.mark.parametrize("doctype", ["AI Session", "AI Action Log", "AI Confirmation"])
def test_frappe_set_field_refuses_a_protected_doctype(doctype: str) -> None:
    with pytest.raises(RoundResetRefused) as err:
        _frappe_without_bench().set_field(doctype, "X-1", "status", "Closed")
    assert err.value.code == "protected_no_write"


@pytest.mark.parametrize("doctype", ["AI Session", "AI Action Log", "AI Confirmation"])
def test_frappe_close_assignments_refuses_a_protected_doctype(doctype: str) -> None:
    with pytest.raises(RoundResetRefused) as err:
        _frappe_without_bench().close_assignments(doctype, "X-1")
    assert err.value.code == "protected_no_write"


@pytest.mark.parametrize("doctype", ["AI Session", "AI Action Log", "AI Confirmation"])
def test_frappe_delete_refuses_a_protected_doctype(doctype: str) -> None:
    with pytest.raises(RoundResetRefused) as err:
        _frappe_without_bench().delete(doctype, "X-1", permanently=False)
    assert err.value.code == "protected_no_write"


# --- S3-6 review fixes (Sol, PR #99): Contact, linked Events, round binding, demo site, marker ---

CALL_KEY_OTHER = "acc-call-" + "1" * 26


def test_contact_is_never_hard_deleted() -> None:
    # A Contact's on_trash hook writes protected rows (profile.py), so it is not deletable at all.
    assert "Contact" not in rr.HARD_DELETABLE
    b = standard_backend()
    pairs = rr.baseline_pairs(baseline_snapshot())
    plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=True,
        baseline_set=pairs,
        marker=FRESH_MARKER,
        site=SITE,
        now=NOW,
        call_keys=ROUND,
    )
    assert "delete" not in {a["op"] for a in plan["actions"] if a["doctype"] == "Contact"}
    result = apply_hard(b, plan["plan_hash"])
    assert result["result"]["status"] == "PASS"
    assert ("Contact", "CON-R1") in b.docs
    assert not [w for w in b.writes() if w[0] == "delete" and w[1] == "Contact"]


def test_execute_refuses_a_forged_contact_delete() -> None:
    b = standard_backend()
    result = rr._execute(b, [{"doctype": "Contact", "name": "CON-R1", "op": "delete"}])
    assert result["errors"] == [
        {"doctype": "Contact", "op": "delete", "error_class": "delete_refused"}
    ]
    assert b.writes() == []
    assert ("Contact", "CON-R1") in b.docs


@pytest.mark.parametrize(
    ("event_tags", "event_status"),
    [((), "Open"), ((rr.BASELINE_TAG,), "Open")],
    ids=["untagged", "baseline"],
)
def test_appointment_refused_when_linked_event_is_out_of_scope(
    event_tags: tuple[str, ...], event_status: str
) -> None:
    b = standard_backend()
    b.add("Event", "EVT-OUT", status=event_status, tags=event_tags)
    b.events["APMT-R1"] = "EVT-OUT"
    plan, _ = plan_default(b)
    assert {
        "doctype": "Appointment",
        "name": "APMT-R1",
        "reason": "linked_event_out_of_scope",
    } in plan["skipped"]
    assert not [a for a in plan["actions"] if a["name"] in ("APMT-R1", "EVT-OUT")]
    result = apply_default(b, plan["plan_hash"])
    assert result["result"]["status"] == "PASS"
    assert b.docs[("Appointment", "APMT-R1")]["status"] == "Open"
    assert b.docs[("Event", "EVT-OUT")]["status"] == event_status
    assert not [w for w in b.writes() if w[2] in ("APMT-R1", "EVT-OUT")]


def test_round_linked_event_without_synthetic_tag_is_in_scope() -> None:
    # The Event carries only the run tag, but its Appointment names this round's session: trusted
    # linkage is provenance, so the Appointment and its Event are both planned.
    b = standard_backend()
    b.add("Event", "EVT-AI", status="Open", tags=(RUN,))
    b.events["APMT-R1"] = "EVT-AI"
    plan, _ = plan_default(b)
    planned = {(a["doctype"], a["name"], a["op"]) for a in plan["actions"]}
    assert ("Appointment", "APMT-R1", "neutralise") in planned
    assert ("Event", "EVT-AI", "neutralise") in planned
    refused = {"doctype": "Appointment", "name": "APMT-R1", "reason": "linked_event_out_of_scope"}
    assert refused not in plan["skipped"]


def test_hard_appointment_refused_when_linked_event_is_out_of_scope() -> None:
    b = standard_backend()
    b.add("Event", "EVT-OUT", status="Open")
    b.events["APMT-R1"] = "EVT-OUT"
    pairs = rr.baseline_pairs(baseline_snapshot())
    plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=True,
        baseline_set=pairs,
        marker=FRESH_MARKER,
        site=SITE,
        now=NOW,
        call_keys=ROUND,
    )
    assert {
        "doctype": "Appointment",
        "name": "APMT-R1",
        "reason": "linked_event_out_of_scope",
    } in plan["skipped"]
    assert ("Appointment", "APMT-R1") not in {(a["doctype"], a["name"]) for a in plan["actions"]}
    apply_hard(b, plan["plan_hash"])
    assert ("Appointment", "APMT-R1") in b.docs
    assert ("Event", "EVT-OUT") in b.docs


def test_appointment_and_its_in_scope_event_are_both_planned() -> None:
    b = standard_backend()
    plan, _ = plan_default(b)
    planned = {(a["doctype"], a["name"], a["op"]) for a in plan["actions"]}
    assert ("Appointment", "APMT-R1", "neutralise") in planned
    assert ("Appointment", "APMT-R1", "close_assignments") in planned
    assert ("Event", "EVT-R1", "neutralise") in planned
    apply_default(b, plan["plan_hash"])
    assert b.docs[("Event", "EVT-R1")]["status"] == "Cancelled"


def test_linked_event_is_revalidated_at_apply() -> None:
    b = standard_backend()
    plan, _ = plan_default(b)
    b.docs[("Event", "EVT-R1")]["tags"].discard(RUN)  # out of scope after the dry run
    with pytest.raises(RoundResetRefused) as exc:
        apply_default(b, plan["plan_hash"])
    assert exc.value.code == "hash_mismatch"
    assert b.writes() == []


def test_other_round_session_outside_the_manifest_is_not_attributed() -> None:
    # The round's manifest lists only CALL_KEY. Another round's session, with its own tags and
    # its own Appointment, is not in the manifest, so nothing of it is attributed or tagged.
    b = standard_backend()
    b.add("AI Session", "AI-SESSION-R2", tags=(OTHER_RUN, SYN))
    b.add_session("AI-SESSION-R2", CALL_KEY_OTHER)
    b.add("Appointment", "APMT-R2", status="Open", tags=(SYN,))
    b.add_op("AOP-R2", "AI-SESSION-R2", "Appointment", "APMT-R2")
    plan = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=ROUND)
    assert plan["actions"] == []  # the round's own rows already carry the run tag
    assert "APMT-R2" not in {a["name"] for a in plan["actions"]}
    assert "AI-SESSION-R2" not in {e["name"] for e in plan["evidence"]}
    result = rr.tag_apply(
        b,
        run=RUN,
        site=SITE,
        baseline_set=BASE,
        calls=ROUND,
        confirm_hash=plan["plan_hash"],
        operator="ops",
    )
    assert result["status"] == "PASS"
    assert RUN not in b.docs[("Appointment", "APMT-R2")]["tags"]
    assert not [w for w in b.writes() if w[2] == "APMT-R2"]


def test_other_rounds_contact_is_not_tagged_even_on_the_run_day() -> None:
    b = standard_backend()
    b.add("Contact", "CON-R2", creation=ROUND_DAY_CREATED, tags=(OTHER_RUN, SYN))
    b.verified["AI-SESSION-R1"] = "CON-R2"  # the round's session, a Contact from another round
    plan = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=[CALL_KEY])
    assert ("Contact", "CON-R2") not in {(a["doctype"], a["name"]) for a in plan["actions"]}
    assert {"doctype": "Contact", "name": "CON-R2", "reason": "other_round_tag"} in plan["skipped"]


def test_unmarked_record_without_a_round_link_is_not_tagged() -> None:
    b = standard_backend()
    b.add("Appointment", "APMT-PLAIN", status="Open")  # untagged, linked to no session at all
    b.add("HD Ticket", "TKT-LOOSE", status="Open")  # untagged, linked to no session at all
    calls = [CALL_KEY]
    plan = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=calls)
    assert not {a["name"] for a in plan["actions"]} & {"APMT-PLAIN", "TKT-LOOSE"}
    result = rr.tag_apply(
        b,
        run=RUN,
        site=SITE,
        baseline_set=BASE,
        calls=calls,
        confirm_hash=plan["plan_hash"],
        operator="ops",
    )
    assert result["status"] == "PASS"
    assert RUN not in b.docs[("Appointment", "APMT-PLAIN")]["tags"]
    assert RUN not in b.docs[("HD Ticket", "TKT-LOOSE")]["tags"]


def test_untagged_record_linked_to_this_round_is_tagged() -> None:
    b = standard_backend()
    b.add("Appointment", "APMT-PLAIN", status="Open")
    b.add_op("AOP-PLAIN", "AI-SESSION-R1", "Appointment", "APMT-PLAIN")
    plan = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=[CALL_KEY])
    assert {"doctype": "Appointment", "name": "APMT-PLAIN", "op": "tag"} in plan["actions"]


def test_baseline_record_is_not_tagged_by_attribution() -> None:
    b = standard_backend()
    b.add_op("AOP-BASE", "AI-SESSION-R1", "Appointment", "APMT-BASE")
    plan = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=[CALL_KEY])
    assert {"doctype": "Appointment", "name": "APMT-BASE", "reason": "baseline_row"} in plan[
        "skipped"
    ]
    assert not [a for a in plan["actions"] if a["name"] == "APMT-BASE"]


def test_reset_skips_a_round_row_without_synthetic_provenance() -> None:
    b = standard_backend()
    b.add("HD Ticket", "TKT-PLAIN", status="Open", tags=(RUN,))
    plan, _ = plan_default(b)
    assert {"doctype": "HD Ticket", "name": "TKT-PLAIN", "reason": "creator_unknown"} in plan[
        "skipped"
    ]
    apply_default(b, plan["plan_hash"])
    assert b.docs[("HD Ticket", "TKT-PLAIN")]["status"] == "Open"


def test_ai_created_ticket_linked_to_round_session_is_tagged_and_reset() -> None:
    # The AI created this ticket during the round: no synthetic tag, but its ai_session names the
    # round's session (the trusted call-to-round evidence in standard_backend).
    b = standard_backend()
    b.add("HD Ticket", "TKT-AI", status="Open")
    b.link("HD Ticket", "TKT-AI", "AI-SESSION-R1")
    calls = [CALL_KEY]
    tag = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=calls)
    assert {"doctype": "HD Ticket", "name": "TKT-AI", "op": "tag"} in tag["actions"]
    tagged = rr.tag_apply(
        b,
        run=RUN,
        site=SITE,
        baseline_set=BASE,
        calls=calls,
        confirm_hash=tag["plan_hash"],
        operator="ops",
    )
    assert tagged["status"] == "PASS"
    assert RUN in b.docs[("HD Ticket", "TKT-AI")]["tags"]
    plan, _ = plan_default(b)
    assert {"doctype": "HD Ticket", "name": "TKT-AI", "op": "neutralise"} in plan["actions"]
    assert {"doctype": "HD Ticket", "name": "TKT-AI", "op": "tag_superseded"} in plan["actions"]
    result = apply_default(b, plan["plan_hash"])
    assert result["result"]["status"] == "PASS"
    assert b.docs[("HD Ticket", "TKT-AI")]["status"] == "Closed"
    assert rr.SUPERSEDED_TAG in b.docs[("HD Ticket", "TKT-AI")]["tags"]
    post = rr.take_snapshot(b, label="post", run=RUN, taken_at="2026-12-18T13:00:00Z")
    assert rr.compare(baseline_snapshot(), post, RUN) == {"status": "PASS", "reasons": []}


def test_reset_accepts_a_run_tagged_ticket_linked_to_this_round() -> None:
    # Reset alone (no attribution step in this plan): the run tag plus the trusted link is enough.
    b = standard_backend()
    b.add("HD Ticket", "TKT-LINKED", status="Open", tags=(RUN,))
    b.link("HD Ticket", "TKT-LINKED", "AI-SESSION-R1")
    plan, _ = plan_default(b)
    assert {"doctype": "HD Ticket", "name": "TKT-LINKED", "op": "neutralise"} in plan["actions"]
    assert not [s for s in plan["skipped"] if s["name"] == "TKT-LINKED"]


def test_unlinked_untagged_ticket_is_never_tagged_or_reset() -> None:
    b = standard_backend()
    b.add("HD Ticket", "TKT-LOOSE", status="Open")  # no synthetic tag, no link to any session
    calls = [CALL_KEY]
    tag = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=calls)
    assert "TKT-LOOSE" not in {a["name"] for a in tag["actions"]}
    rr.tag_apply(
        b,
        run=RUN,
        site=SITE,
        baseline_set=BASE,
        calls=calls,
        confirm_hash=tag["plan_hash"],
        operator="ops",
    )
    assert RUN not in b.docs[("HD Ticket", "TKT-LOOSE")]["tags"]
    # Even if it were run-tagged by hand, reset refuses it: a run tag alone is not provenance.
    b.docs[("HD Ticket", "TKT-LOOSE")]["tags"].add(RUN)
    plan, _ = plan_default(b)
    assert {"doctype": "HD Ticket", "name": "TKT-LOOSE", "reason": "creator_unknown"} in plan[
        "skipped"
    ]
    apply_default(b, plan["plan_hash"])
    assert b.docs[("HD Ticket", "TKT-LOOSE")]["status"] == "Open"


def test_ticket_linked_to_another_rounds_session_is_skipped() -> None:
    b = standard_backend()
    b.add("AI Session", "AI-SESSION-R2", tags=(OTHER_RUN, SYN))
    b.add_session("AI-SESSION-R2", CALL_KEY_OTHER)
    b.add("HD Ticket", "TKT-R2", status="Open")
    b.link("HD Ticket", "TKT-R2", "AI-SESSION-R2")
    calls = [CALL_KEY]
    tag = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=calls)
    assert "TKT-R2" not in {a["name"] for a in tag["actions"]}
    # Run-tagged by mistake: reset refuses it because its only link is to the other round.
    b.docs[("HD Ticket", "TKT-R2")]["tags"].add(RUN)
    plan, _ = plan_default(b)
    assert {"doctype": "HD Ticket", "name": "TKT-R2", "reason": "creator_not_round"} in plan[
        "skipped"
    ]
    apply_default(b, plan["plan_hash"])
    assert b.docs[("HD Ticket", "TKT-R2")]["status"] == "Open"


@pytest.mark.parametrize(
    "conf",
    [
        {rr.DEMO_RESET_SITES_KEY: [SITE]},
        {rr.DEMO_MARKER_KEY: "prod", rr.DEMO_RESET_SITES_KEY: [SITE]},
        {rr.DEMO_MARKER_KEY: rr.DEMO_MARKER_VALUE},
        {
            rr.DEMO_MARKER_KEY: rr.DEMO_MARKER_VALUE,
            rr.DEMO_RESET_SITES_KEY: ["other-site.test"],
        },
        {rr.DEMO_MARKER_KEY: rr.DEMO_MARKER_VALUE, rr.DEMO_RESET_SITES_KEY: SITE},
    ],
    ids=["no-marker", "wrong-marker", "no-allowlist", "not-listed", "allowlist-not-a-list"],
)
def test_every_entry_point_refuses_a_site_that_is_not_the_allowlisted_demo(
    conf: dict[str, Any],
) -> None:
    b = standard_backend()
    b.conf = conf
    calls = [CALL_KEY]
    with pytest.raises(RoundResetRefused) as exc:
        plan_default(b)
    code = exc.value.code
    assert code in {"demo_marker", "demo_site_not_allowed"}
    with pytest.raises(RoundResetRefused) as exc:
        rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=calls)
    assert exc.value.code == code
    with pytest.raises(RoundResetRefused) as exc:
        apply_default(b, "0" * 64)
    assert exc.value.code == code
    with pytest.raises(RoundResetRefused) as exc:
        rr.tag_apply(
            b,
            run=RUN,
            site=SITE,
            baseline_set=BASE,
            calls=calls,
            confirm_hash="0" * 64,
            operator="ops",
        )
    assert exc.value.code == code
    assert b.writes() == []
    assert b.commits == 0


def test_engine_refuses_a_backend_connected_to_another_site() -> None:
    b = standard_backend()
    b.site = "other-site.test"
    b.conf[rr.DEMO_RESET_SITES_KEY] = [SITE, "other-site.test"]
    with pytest.raises(RoundResetRefused) as exc:
        plan_default(b)
    assert exc.value.code == "site_mismatch"
    assert b.writes() == []


def test_site_name_must_be_a_plain_name() -> None:
    b = standard_backend()
    with pytest.raises(RoundResetRefused) as exc:
        rr.build_plan(
            b,
            run=RUN,
            hard=False,
            baseline_set=set(),
            marker=None,
            site="demo site; x",
            now=NOW,
            call_keys=ROUND,
        )
    assert exc.value.code == "site_name"
    assert b.writes() == []


def test_inner_entry_point_validates_the_site_before_opening_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = rr.main(["inner", "plan", "--site", "bad site", "--run", RUN])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == rr.EXIT_FAIL
    assert out == {"code": "site_name", "hint": "", "ok": False}


def test_confirmation_hash_is_bound_to_the_site() -> None:
    b = standard_backend()
    plan, _ = plan_default(b)
    assert plan["plan_hash"] == rr.plan_hash(RUN, SITE, "default", plan["actions"])
    other = rr.plan_hash(RUN, "other-site.test", "default", plan["actions"])
    assert plan["plan_hash"] != other
    with pytest.raises(RoundResetRefused) as exc:
        apply_default(b, other)
    assert exc.value.code == "hash_mismatch"
    assert b.writes() == []


@pytest.mark.parametrize(
    ("marker", "code"),
    [
        (None, "marker_missing"),
        ({"site": SITE, "taken_at": "2026-12-17T00:00:00Z"}, "marker_stale"),
        ({"site": "other-site.test", "taken_at": "2026-12-18T10:00:00Z"}, "marker_site"),
    ],
)
def test_both_apply_modes_need_a_fresh_site_marker(marker: Any, code: str) -> None:
    b = standard_backend()
    plan, _ = plan_default(b)
    with pytest.raises(RoundResetRefused) as exc:
        apply_default(b, plan["plan_hash"], marker=marker)
    assert exc.value.code == code
    hard_plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=True,
        baseline_set=set(),
        marker=FRESH_MARKER,
        site=SITE,
        now=NOW,
        call_keys=ROUND,
    )
    with pytest.raises(RoundResetRefused) as exc:
        apply_hard(b, hard_plan["plan_hash"], marker=marker)
    assert exc.value.code == code
    assert b.writes() == []
    assert b.commits == 0


# --- Round 2 review fixes (Sol, PR #99): one ownership resolver, manifest evidence, baseline ---


def test_row_with_both_run_tags_is_not_reset() -> None:  # finding 1
    b = standard_backend()
    b.add("HD Ticket", "TKT-BOTH", status="Open", tags=(RUN, OTHER_RUN, SYN))
    b.link("HD Ticket", "TKT-BOTH", "AI-SESSION-R1")  # even linked to this round: refused
    plan, _ = plan_default(b)
    skip = {"doctype": "HD Ticket", "name": "TKT-BOTH", "reason": "other_round_tag"}
    assert skip in plan["skipped"]
    assert "TKT-BOTH" not in {a["name"] for a in plan["actions"]}
    apply_default(b, plan["plan_hash"])
    assert b.docs[("HD Ticket", "TKT-BOTH")]["status"] == "Open"
    assert not [w for w in b.writes() if w[2] == "TKT-BOTH"]
    tag = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=ROUND)
    assert "TKT-BOTH" not in {a["name"] for a in tag["actions"]}


def test_event_with_both_run_tags_is_refused() -> None:  # finding 1
    b = standard_backend()
    b.add("Event", "EVT-BOTH", status="Open", tags=(RUN, OTHER_RUN, SYN))
    b.events["APMT-R1"] = "EVT-BOTH"
    plan, _ = plan_default(b)
    event_skip = {"doctype": "Event", "name": "EVT-BOTH", "reason": "other_round_tag"}
    appt_skip = {"doctype": "Appointment", "name": "APMT-R1", "reason": "other_round_tag"}
    assert event_skip in plan["skipped"]
    assert appt_skip in plan["skipped"]
    assert not [a for a in plan["actions"] if a["name"] in ("EVT-BOTH", "APMT-R1")]
    apply_default(b, plan["plan_hash"])
    assert b.docs[("Event", "EVT-BOTH")]["status"] == "Open"
    assert b.docs[("Appointment", "APMT-R1")]["status"] == "Open"
    assert not [w for w in b.writes() if w[2] in ("EVT-BOTH", "APMT-R1")]


def test_earlier_round_appointment_rescheduled_in_this_round_is_not_owned() -> None:  # finding 2
    # The appointment was booked by an earlier round's session (not in this manifest). This
    # round's session only rescheduled it: a later operation never grants ownership.
    b = standard_backend()
    b.add_session("AI-SESSION-EARLY", CALL_KEY_OTHER, creation=CREATED)
    b.add("Appointment", "APMT-OLD", status="Open")
    b.add_op("AOP-EARLY", "AI-SESSION-EARLY", "Appointment", "APMT-OLD", created=CREATED)
    b.add_op("AOP-MOVE", "AI-SESSION-R1", "Appointment", "APMT-OLD", kind="booking.reschedule")
    tag = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=ROUND)
    refused = {"doctype": "Appointment", "name": "APMT-OLD", "reason": "creator_not_round"}
    assert refused in tag["skipped"]
    assert "APMT-OLD" not in {a["name"] for a in tag["actions"]}
    b.docs[("Appointment", "APMT-OLD")]["tags"].add(RUN)  # run-tagged by hand: reset refuses it
    plan, _ = plan_default(b)
    assert refused in plan["skipped"]
    assert "APMT-OLD" not in {a["name"] for a in plan["actions"]}


def test_shared_external_ref_is_ambiguous() -> None:  # fail closed
    b = standard_backend()
    b.add("AI Session", "AI-SESSION-DUP", tags=(RUN, SYN))
    b.add_session("AI-SESSION-DUP", CALL_KEY)  # a second session with the same ref
    with pytest.raises(RoundResetRefused) as exc:
        plan_default(b)
    assert exc.value.code == "ambiguous_session"
    with pytest.raises(RoundResetRefused) as exc:
        rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=ROUND)
    assert exc.value.code == "ambiguous_session"
    with pytest.raises(RoundResetRefused) as exc:
        rr.tag_apply(
            b,
            run=RUN,
            site=SITE,
            baseline_set=BASE,
            calls=ROUND,
            confirm_hash="0" * 64,
            operator="ops",
        )
    assert exc.value.code == "ambiguous_session"
    assert b.writes() == []


def test_snapshot_listed_baseline_row_gets_no_tag_write(monkeypatch: pytest.MonkeyPatch) -> None:
    # finding 4: the row has no baseline marker, but the P-07 snapshot lists it.
    b = standard_backend()
    b.add("Appointment", "APMT-SNAP", status="Open")
    b.add_op("AOP-SNAP", "AI-SESSION-R1", "Appointment", "APMT-SNAP")
    snap = BASE | {("Appointment", "APMT-SNAP")}
    tag = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=snap, calls=ROUND)
    assert {"doctype": "Appointment", "name": "APMT-SNAP", "reason": "baseline_row"} in tag[
        "skipped"
    ]
    assert "APMT-SNAP" not in {a["name"] for a in tag["actions"]}
    result = rr.tag_apply(
        b,
        run=RUN,
        site=SITE,
        baseline_set=snap,
        calls=ROUND,
        confirm_hash=tag["plan_hash"],
        operator="ops",
    )
    assert result["status"] == "PASS"
    assert RUN not in b.docs[("Appointment", "APMT-SNAP")]["tags"]
    assert not [w for w in b.writes() if w[2] == "APMT-SNAP"]
    # A forged action for the same row is refused before the first write.
    forged = {**tag, "actions": [{"doctype": "Appointment", "name": "APMT-SNAP", "op": "tag"}]}
    monkeypatch.setattr(rr, "tag_plan", lambda *_a, **_k: forged)
    with pytest.raises(RoundResetRefused) as err:
        rr.tag_apply(
            b,
            run=RUN,
            site=SITE,
            baseline_set=snap,
            calls=ROUND,
            confirm_hash=tag["plan_hash"],
            operator="ops",
        )
    assert err.value.code == "baseline_row"
    assert b.writes() == []


def test_requested_call_missing_from_evidence_fails() -> None:  # finding 5
    b = standard_backend()
    missing = "acc-call-" + "2" * 26
    calls = [CALL_KEY, missing]
    tag = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=calls)
    assert tag["calls_without_session"] == 1
    assert {"index": 1, "reason": "call_evidence_missing"} in tag["skipped"]
    with pytest.raises(RoundResetRefused) as exc:
        rr.tag_apply(
            b,
            run=RUN,
            site=SITE,
            baseline_set=BASE,
            calls=calls,
            confirm_hash=tag["plan_hash"],
            operator="ops",
        )
    assert exc.value.code == "call_evidence_missing"
    assert b.writes() == []
    assert b.commits == 0
    plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=False,
        baseline_set=BASE,
        marker=None,
        site=SITE,
        now=NOW,
        call_keys=calls,
    )
    assert plan["calls_without_session"] == 1


def test_session_created_outside_the_round_window_is_not_the_rounds() -> None:
    b = standard_backend()
    old = "acc-call-" + "3" * 26
    b.add("AI Session", "AI-SESSION-OLD", tags=())
    b.add_session("AI-SESSION-OLD", old, creation=CREATED)  # an earlier day: not this round
    tag = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=BASE, calls=[old])
    assert tag["calls_without_session"] == 1
    assert tag["actions"] == []


def _manifest(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"run": RUN, "site": SITE, "call_keys": [CALL_KEY]}
    data.update(changes)
    return data


def test_manifest_for_wrong_site_or_run_is_refused() -> None:  # finding 6
    assert rr.validate_manifest(_manifest(), run=RUN, site=SITE) == [CALL_KEY]
    cases = (
        (_manifest(site="other-site.test"), "manifest_mismatch"),
        (_manifest(run=OTHER_RUN), "manifest_mismatch"),
        ({"run": RUN, "site": SITE}, "manifest_malformed"),
        (_manifest(extra=1), "manifest_malformed"),
        (_manifest(call_keys=[CALL_KEY, CALL_KEY]), "manifest_malformed"),
        (_manifest(call_keys=["acc-p1-c1-20261218"]), "manifest_malformed"),
    )
    for bad, code in cases:
        with pytest.raises(RoundResetRefused) as exc:
            rr.validate_manifest(bad, run=RUN, site=SITE)
        assert exc.value.code == code


def test_manifest_file_for_another_site_is_refused_at_load(tmp_path: Path) -> None:
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(_manifest(site="other-site.test")), encoding="utf-8")
    with pytest.raises(RoundResetRefused) as exc:
        rr.load_manifest(str(path), run=RUN, site=SITE)
    assert exc.value.code == "manifest_mismatch"
    path.write_text(json.dumps(_manifest()), encoding="utf-8")
    assert rr.load_manifest(str(path), run=RUN, site=SITE) == [CALL_KEY]


# --- Round 3 review fixes (Sol, PR #99): Event parent rule, reset refusal, ref format ---


def test_event_under_a_baseline_parent_is_untouched() -> None:  # finding 1
    b = standard_backend()
    b.add("Event", "EVT-PB", status="Open", tags=(RUN, SYN))
    b.events["APMT-BASE"] = "EVT-PB"  # the Event's only parent is a baseline row (marker)
    plan, _ = plan_default(b)
    assert {"doctype": "Event", "name": "EVT-PB", "reason": "parent_baseline"} in plan["skipped"]
    assert "EVT-PB" not in {a["name"] for a in plan["actions"]}
    apply_default(b, plan["plan_hash"])
    assert b.docs[("Event", "EVT-PB")]["status"] == "Open"
    assert not [w for w in b.writes() if w[2] == "EVT-PB"]


def test_event_under_a_snapshot_listed_parent_is_untouched() -> None:  # finding 1
    b = standard_backend()
    b.add("Appointment", "APMT-SNAP3", status="Open", tags=(SYN,))  # P-07 lists it, no marker
    b.add("Event", "EVT-SNAP3", status="Open", tags=(RUN, SYN))
    b.events["APMT-SNAP3"] = "EVT-SNAP3"
    b.add_op("AOP-SNAP3", "AI-SESSION-R1", "Appointment", "APMT-SNAP3")
    snap = BASE | {("Appointment", "APMT-SNAP3")}
    plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=False,
        baseline_set=snap,
        marker=None,
        site=SITE,
        now=NOW,
        call_keys=ROUND,
    )
    skip = {"doctype": "Event", "name": "EVT-SNAP3", "reason": "parent_baseline"}
    assert skip in plan["skipped"]
    assert not [a for a in plan["actions"] if a["name"] in ("EVT-SNAP3", "APMT-SNAP3")]
    tag = rr.tag_plan(b, run=RUN, site=SITE, baseline_set=snap, calls=ROUND)
    assert not [a for a in tag["actions"] if a["name"] in ("EVT-SNAP3", "APMT-SNAP3")]
    assert {"doctype": "Appointment", "name": "APMT-SNAP3", "reason": "baseline_row"} in tag[
        "skipped"
    ]


def test_synthetic_event_without_a_unique_parent_is_refused() -> None:  # finding 1
    b = standard_backend()
    b.add("Event", "EVT-NOPARENT", status="Open", tags=(RUN, SYN))  # no Appointment names it
    b.add("Appointment", "APMT-TWIN-A", status="Open", tags=(SYN,))
    b.add("Appointment", "APMT-TWIN-B", status="Open", tags=(SYN,))
    b.add("Event", "EVT-TWIN", status="Open", tags=(RUN, SYN))
    b.events["APMT-TWIN-A"] = "EVT-TWIN"
    b.events["APMT-TWIN-B"] = "EVT-TWIN"  # two parents
    plan, _ = plan_default(b)
    for name in ("EVT-NOPARENT", "EVT-TWIN"):
        ambiguous = {"doctype": "Event", "name": name, "reason": "event_parent_ambiguous"}
        assert ambiguous in plan["skipped"]
    assert not [a for a in plan["actions"] if a["name"] in ("EVT-NOPARENT", "EVT-TWIN")]
    apply_default(b, plan["plan_hash"])
    assert b.docs[("Event", "EVT-NOPARENT")]["status"] == "Open"
    assert b.docs[("Event", "EVT-TWIN")]["status"] == "Open"


def test_reset_apply_refuses_a_missing_call_before_any_action() -> None:  # finding 3
    b = standard_backend()
    missing = "acc-call-" + "4" * 26
    keys = [CALL_KEY, missing]  # one resolved call with real work, one missing call
    plan, _ = rr.build_plan(
        b,
        run=RUN,
        hard=False,
        baseline_set=BASE,
        marker=None,
        site=SITE,
        now=NOW,
        call_keys=keys,
    )
    assert plan["calls_without_session"] == 1  # the dry run reports the gap
    assert plan["actions"]
    with pytest.raises(RoundResetRefused) as exc:
        rr.apply_reset(
            b,
            run=RUN,
            hard=False,
            baseline_set=BASE,
            marker=FRESH_MARKER,
            site=SITE,
            now=NOW,
            confirm_hash=plan["plan_hash"],
            operator="round-operator",
            call_keys=keys,
        )
    assert exc.value.code == "call_evidence_missing"
    assert "acc-call-<26-character ULID>" in exc.value.hint
    assert b.writes() == []
    assert b.savepoints == []
    assert b.commits == 0


def test_bad_ref_refusal_names_the_expected_format() -> None:  # finding 2
    with pytest.raises(RoundResetRefused) as exc:
        rr.validate_call_keys(["acc-p1-c1-20261218-120000"])  # the retired room-name form
    assert exc.value.code == "manifest_malformed"
    assert "acc-call-<26-character ULID>" in exc.value.hint
    assert "S2-7" in exc.value.hint
    with pytest.raises(RoundResetRefused) as exc:
        rr.validate_call_keys([CALL_KEY, CALL_KEY])  # a duplicate is a shape error, no hint
    assert exc.value.code == "manifest_malformed"
    assert exc.value.hint == ""
