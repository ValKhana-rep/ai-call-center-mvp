"""Record checks for the AH protocol calls (S2-8). READ-ONLY.

Two subcommands, reached through acc_voice_records.py (`ah-snapshot`, `ah-check`):

  ah-snapshot  Hub-side. One consistent, read-only database read (REPEATABLE READ, WITH
               CONSISTENT SNAPSHOT) of the metadata the AH checks use. It never selects
               transcript segments, chat context, ticket descriptions, comment bodies or raw
               user ids.
  ah-check     Reads the two snapshots (pre-run and post-hangup) and the expected-records
               contract, and reports PASS, FAIL, INCOMPLETE (session expiry) or
               NEVER_CONNECTED. It never reads transcript text: the claim-review packet is
               the input to the review step.

Exit codes: PASS 0, FAIL 1, usage 2, INCOMPLETE 5, NEVER_CONNECTED 6.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import acc_voice_records as avr

AH_SCHEMA = "acc-voice-ah-snapshot/1"
EXIT_INCOMPLETE = 5
EXIT_NEVER_CONNECTED = 6
EXPECTED_DEFAULT = (
    Path(__file__).resolve().parents[2]
    / "docs"
    / "receptionist"
    / "contracts"
    / "expected-records.json"
)
AH_ROW_CAP = 100_000
CALL_KEY_RE = re.compile(r"^acc-call-[0-9a-hjkmnp-tv-z]{26}$")
PRE_RUN_FILE = "ah-pre-run.json"
POST_HANGUP_FILE = "ah-post-hangup.json"
IDLE_MS_PER_MINUTE = 60000
MIN_CALL_MINUTES = 45
MAX_CALL_MINUTES = 90
NEVER_CONNECTED_TABLES = (
    "tickets",
    "appointments",
    "events",
    "leads",
    "contacts",
    "notifications",
    "todos",
    "email_queue",
)

# Datetime columns are read as site-clock text; every other column is read as text (CAST)
# or as a fixed hash.
_DATETIME_COLUMNS = frozenset(
    {
        "creation",
        "modified",
        "started_at",
        "ended_at",
        "expires_at",
        "last_activity_at",
        "scheduled_time",
        "starts_on",
        "ends_on",
    }
)
_HAS_CONTACT = ("has_contact", "CAST(IF(IFNULL(`contact`, '') = '', 0, 1) AS CHAR)")
_REQUEST_SUBJECT = (
    "request_subject",
    "CASE WHEN `subject` IN ('Room stay request', 'Dining request') THEN `subject` ELSE NULL END",
)
_HAS_RECORDING = (
    "has_recording",
    "CAST(IF(IFNULL(`recording_url`, '') = '', 0, 1) AS CHAR)",
)
_RECEIVER_SHA = ("receiver_sha", "SHA2(IFNULL(`receiver`, ''), 256)")
_FOR_USER_SHA = ("for_user_sha", "SHA2(IFNULL(`for_user`, ''), 256)")
_ALLOCATED_SHA = ("allocated_to_sha", "SHA2(IFNULL(`allocated_to`, ''), 256)")
_IS_POINTER = (
    "is_pointer",
    "CAST(IF(`content` LIKE 'Call transcript stored with restricted access: "
    "AI Call Transcript %', 1, 0) AS CHAR)",
)
_LINK_NAME = (
    "link_name",
    "CASE WHEN `link_doctype` = 'HD Ticket' THEN `link_name` ELSE NULL END",
)
_SUBJECT_KIND = (
    "subject_kind",
    "CASE WHEN `subject` LIKE 'Caller waiting on ticket %' THEN 'waiting' "
    "WHEN `subject` LIKE 'Missed call on ticket %' THEN 'unanswered' ELSE 'other' END",
)


def _plain(column: str) -> tuple[str, str]:
    if column in _DATETIME_COLUMNS:
        return (column, f"DATE_FORMAT(`{column}`, '%Y-%m-%d %H:%i:%s.%f')")
    return (column, f"CAST(`{column}` AS CHAR)")


def _cols(*columns: str, extra: tuple[tuple[str, str], ...] = ()) -> tuple[tuple[str, str], ...]:
    return tuple(_plain(c) for c in columns) + extra


# (key, doctype, ((alias, sql_expression), ...), where_clause). Every expression is a constant.
AH_TABLES: tuple[tuple[str, str, tuple[tuple[str, str], ...], str], ...] = (
    (
        "sessions",
        "AI Session",
        _cols(
            "name",
            "creation",
            "modified",
            "external_session_ref",
            "state",
            "started_at",
            "ended_at",
            "expires_at",
            "last_activity_at",
            "outcome",
        ),
        "",
    ),
    (
        "operations",
        "AI Operation",
        _cols("name", "creation", "session_id", "target_doctype", "target_name"),
        "",
    ),
    ("op_events", "AI Operation Event", _cols("name", "creation", "parent", "event_type"), ""),
    (
        "lifecycle",
        "AI Action Log",
        _cols("name", "creation", "correlation_id", "reason", "details"),
        " WHERE `action` = 'call.lifecycle'",
    ),
    (
        "tickets",
        "HD Ticket",
        _cols(
            "name",
            "creation",
            "modified",
            "agent_group",
            "priority",
            "ticket_type",
            "status",
            "ai_handoff_type",
            "ai_handoff_status",
            "acc_call_live",
            extra=(_HAS_CONTACT, _REQUEST_SUBJECT),
        ),
        "",
    ),
    (
        "appointments",
        "Appointment",
        _cols(
            "name",
            "creation",
            "modified",
            "status",
            "scheduled_time",
            "calendar_event",
            "ai_service_code",
        ),
        "",
    ),
    ("events", "Event", _cols("name", "creation", "modified", "starts_on", "ends_on"), ""),
    ("leads", "CRM Lead", _cols("name", "creation"), ""),
    ("contacts", "Contact", _cols("name", "creation", "modified"), ""),
    (
        "tp_logs",
        "TP Call Log",
        _cols(
            "name",
            "creation",
            "modified",
            "status",
            "type",
            "duration",
            "start_time",
            "end_time",
            extra=(_RECEIVER_SHA, _HAS_RECORDING),
        ),
        "",
    ),
    (
        "crm_logs",
        "CRM Call Log",
        _cols(
            "name",
            "creation",
            "modified",
            "status",
            "type",
            "duration",
            "reference_doctype",
            "reference_docname",
            extra=(_RECEIVER_SHA, _HAS_RECORDING),
        ),
        "",
    ),
    (
        "log_links",
        "Dynamic Link",
        _cols("name", "parent", "parenttype", "link_doctype", extra=(_LINK_NAME,)),
        " WHERE `parenttype` IN ('TP Call Log', 'CRM Call Log')",
    ),
    (
        "transcripts",
        "AI Call Transcript",
        _cols(
            "name",
            "creation",
            "call_key",
            "ai_session",
            "ticket",
            "tp_call_log",
            "crm_call_log",
            "segment_count",
            "staff_segments",
            "truncated",
        ),
        "",
    ),
    (
        "pointers",
        "Comment",
        _cols("name", "creation", "reference_doctype", "reference_name", extra=(_IS_POINTER,)),
        " WHERE `reference_doctype` IN ('TP Call Log', 'CRM Call Log') AND `comment_type` = 'Info'",
    ),
    (
        "notifications",
        "Notification Log",
        _cols(
            "name",
            "creation",
            "modified",
            "type",
            "document_type",
            "document_name",
            "email_header",
            extra=(_FOR_USER_SHA, _SUBJECT_KIND),
        ),
        " WHERE `type` IN ('Alert', 'Assignment')",
    ),
    (
        "todos",
        "ToDo",
        _cols(
            "name",
            "creation",
            "modified",
            "status",
            "reference_name",
            extra=(_ALLOCATED_SHA,),
        ),
        " WHERE `reference_type` = 'HD Ticket'",
    ),
    ("email_queue", "Email Queue", _cols("name", "creation"), ""),
)
AH_KEYS: tuple[str, ...] = tuple(key for key, _, _, _ in AH_TABLES)
AH_ALIASES: dict[str, frozenset[str]] = {
    key: frozenset(alias for alias, _ in cols) for key, _, cols, _ in AH_TABLES
}
ENGINE_TABLES: tuple[str, ...] = tuple(sorted({f"tab{doctype}" for _, doctype, _, _ in AH_TABLES}))


def _sql_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _row_sql(key: str, doctype: str, cols: tuple[tuple[str, str], ...], where: str) -> str:
    pairs = ", ".join(f"'{alias}', {expr}" for alias, expr in cols)
    # S608 below: every part is a constant of this module; no argument or input reaches it.
    return (
        f"SELECT JSON_OBJECT('t', 'row', 'key', '{key}', {pairs}) "  # noqa: S608
        f"FROM `tab{doctype}`{where} ORDER BY `name` LIMIT {AH_ROW_CAP};"
    )


def _ah_sql() -> str:
    """The whole read, built from constants only."""
    statements: list[str] = [
        # REPEATABLE READ is required: WITH CONSISTENT SNAPSHOT is ignored at lower levels.
        "SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;",
        "SET SESSION TRANSACTION READ ONLY;",
        avr._sql_clock("started_at"),
        "START TRANSACTION WITH CONSISTENT SNAPSHOT;",
        avr._sql_clock("taken_at"),
        # A table that is not InnoDB is outside the consistent snapshot.
        "SELECT JSON_OBJECT('t', 'engine', 'table', TABLE_NAME, "  # noqa: S608
        "'engine_name', ENGINE) FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = DATABASE() "
        f"AND TABLE_NAME IN ({_sql_list(ENGINE_TABLES)}) LIMIT 100;",
    ]
    for key, doctype, cols, where in AH_TABLES:
        statements.append(
            f"SELECT JSON_OBJECT('t', 'count', 'key', '{key}', 'n', COUNT(*)) "  # noqa: S608
            f"FROM `tab{doctype}`{where};"
        )
        statements.append(_row_sql(key, doctype, cols, where))
    statements += ["COMMIT;", "SELECT JSON_OBJECT('t', 'end');"]
    return "\n".join(statements) + "\n"


AH_SQL = _ah_sql()


def _count_value(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("count is not a non-negative integer")
    return value


def parse_ah_output(text: str) -> dict[str, Any]:
    """The output of AH_SQL (one JSON object per line) as snapshot content.

    Refuses anything partial or unexpected: no end marker, a missing or duplicate server
    clock, a table that is missing or is not InnoDB, a count missing for any key, a row whose
    keys are not exactly its aliases, rows that disagree with their count, or a duplicate name.
    """
    items: list[dict[str, Any]] = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        item = json.loads(line)
        if not isinstance(item, dict):
            raise ValueError("unexpected output line")
        items.append(item)
    if not items or items[-1].get("t") != "end":
        raise ValueError("output is incomplete (no end marker)")
    started: list[object] = []
    taken: list[object] = []
    engines: dict[str, object] = {}
    counts: dict[str, int] = {}
    rows: dict[str, list[dict[str, Any]]] = {key: [] for key in AH_KEYS}
    for item in items[:-1]:
        kind = item.pop("t", None)
        if kind == "started_at":
            started.append(item.get("utc"))
        elif kind == "taken_at":
            taken.append(item.get("utc"))
        elif kind == "engine":
            engines[str(item.get("table"))] = item.get("engine_name")
        elif kind == "count":
            key = str(item.get("key"))
            if key not in AH_ALIASES or key in counts:
                raise ValueError("unexpected count row")
            counts[key] = _count_value(item.get("n"))
        elif kind == "row":
            key = str(item.pop("key", None))
            if key not in AH_ALIASES or set(item) != AH_ALIASES[key]:
                raise ValueError("unexpected record row")
            name = item.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("record row without a name")
            rows[key].append(item)
        else:
            raise ValueError("unexpected output line")
    if len(started) != 1 or not isinstance(started[0], str):
        raise ValueError("server start time missing")
    if len(taken) != 1 or not isinstance(taken[0], str):
        raise ValueError("server time missing")
    started_at = f"{started[0]}+00:00"
    taken_at = f"{taken[0]}+00:00"
    if avr.utc_text_to_ms(started_at) > avr.utc_text_to_ms(taken_at):
        raise ValueError("server times out of order")
    if engines != dict.fromkeys(ENGINE_TABLES, "InnoDB"):
        raise ValueError("a table is missing or is not InnoDB")
    for key in AH_KEYS:
        if counts.get(key) != len(rows[key]):
            raise ValueError("a listing disagrees with its count (missing or over the row cap)")
        if len({r["name"] for r in rows[key]}) != len(rows[key]):
            raise ValueError("duplicate record name")
    return {"started_at": started_at, "taken_at": taken_at, "tables": rows}


def cmd_ah_snapshot(args: argparse.Namespace) -> int:
    """Hub-side, read-only: the AH record snapshot in one consistent database read.

    Runs the same `bench mariadb` call as hub-snapshot with AH_SQL on stdin. Output and stderr
    are never printed (error class only), and no file is written on failure."""
    if not avr._NAME_RE.match(args.run_id or "") or not avr._NAME_RE.match(args.label or ""):
        print("ah-snapshot: FAIL (run id and label: 1-140 letters, digits, dot, underscore, -)")
        return avr.EXIT_FAIL
    targets = [args.site, *([args.container] if args.container is not None else [])]
    if not all(avr._TARGET_RE.match(t) for t in targets):
        print("ah-snapshot: FAIL (site or container name)")
        return avr.EXIT_FAIL
    try:
        stdout = avr.run_bench_mariadb(
            site=args.site,
            container=args.container,
            bench=args.bench,
            bench_dir=args.bench_dir,
            sql=AH_SQL,
        )
        content = parse_ah_output(stdout)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
        print(f"ah-snapshot {args.label}: FAIL ({type(exc).__name__})")
        return avr.EXIT_FAIL
    data = {
        "schema": AH_SCHEMA,
        "label": args.label,
        "run_id": args.run_id,
        "site": args.site,
        **content,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"ah-snapshot {args.label}: written")
    return avr.EXIT_PASS


# ---- evaluation ----------------------------------------------------------------------------


def user_sha(user: str) -> str:
    """The hash that stands for a site user in every snapshot and result (never the user)."""
    return hashlib.sha256(user.encode()).hexdigest()


def load_expected(path: Path) -> dict[str, Any]:
    """The expected-records contract. Unreadable or malformed is a ValueError."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("expected-records.json is unreadable") from exc
    if not isinstance(data, dict) or "scenarios" not in data or "never_connected" not in data:
        raise ValueError("expected-records.json has no scenarios")
    return data


def _scenario_record(expected: Mapping[str, Any], scenario: str) -> dict[str, Any]:
    for sc in expected["scenarios"]:
        if sc["id"] == scenario:
            record: dict[str, Any] = sc
            return record
    raise ValueError(f"no expected scenario {scenario}")


def ah_snapshot_problem(snap: object, label: str, run_id: str) -> str | None:
    """A fixed reason when a file is not a usable AH snapshot with this label and run."""
    if not isinstance(snap, dict):
        return "snapshot is not an object"
    if snap.get("schema") != AH_SCHEMA:
        return "snapshot is not an AH snapshot"
    if snap.get("label") != label:
        return "snapshot has the wrong label"
    if snap.get("run_id") != run_id:
        return "snapshot is bound to another run"
    if not isinstance(snap.get("started_at"), str) or not isinstance(snap.get("taken_at"), str):
        return "snapshot lacks the server clock"
    tables = snap.get("tables")
    if not isinstance(tables, dict):
        return "snapshot lacks its tables"
    for key in AH_KEYS:
        if not isinstance(tables.get(key), list):
            return "snapshot lacks a table"
    return None


def _rows(snap: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    tables: Mapping[str, Any] = snap["tables"]
    listed: list[dict[str, Any]] = tables[key]
    return listed


def new_rows(pre: Mapping[str, Any], post: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """Rows of `key` in the post-hangup snapshot that the pre-run snapshot does not hold."""
    before = {str(r["name"]) for r in _rows(pre, key)}
    return [r for r in _rows(post, key) if str(r["name"]) not in before]


def changed_rows(pre: Mapping[str, Any], post: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """Rows present in both snapshots whose `modified` changed."""
    before = {str(r["name"]): r for r in _rows(pre, key)}
    out: list[dict[str, Any]] = []
    for r in _rows(post, key):
        old = before.get(str(r["name"]))
        if old is not None and old.get("modified") != r.get("modified"):
            out.append(r)
    return out


def lifecycle_for(post: Mapping[str, Any], call_key: str) -> tuple[list[dict[str, Any]], bool]:
    """The call's lifecycle rows (correlation id `<call_key>:...`) with details parsed, and
    whether any details text could not be parsed."""
    out: list[dict[str, Any]] = []
    bad = False
    for r in _rows(post, "lifecycle"):
        cid = r.get("correlation_id")
        if not isinstance(cid, str) or not cid.startswith(call_key + ":"):
            continue
        parsed: Any = r.get("details")
        if isinstance(parsed, str):
            try:
                parsed = json.loads(parsed)
            except ValueError:
                bad = True
                parsed = None
        out.append({**r, "details": parsed})
    return out, bad


def _data(row: Mapping[str, Any]) -> dict[str, Any]:
    details = row.get("details")
    data = details.get("data") if isinstance(details, dict) else None
    return data if isinstance(data, dict) else {}


def _num(value: object) -> float:
    try:
        return float(str(value))
    except ValueError:
        return float("nan")


def _site_ms(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return avr.site_text_to_utc_ms(value)
    except ValueError:
        return None


def _minutes(ev: Mapping[str, Any]) -> float:
    try:
        start = datetime.fromisoformat(str(ev["starts_on"]))
        end = datetime.fromisoformat(str(ev["ends_on"]))
    except ValueError:
        return float("nan")
    return (end - start).total_seconds() / 60


def _call_ticket_names(post: Mapping[str, Any], session_name: str, call_key: str) -> set[str]:
    names: set[str] = set()
    for op in _rows(post, "operations"):
        if (
            str(op.get("session_id")) == session_name
            and str(op.get("target_doctype")) == "HD Ticket"
        ):
            names.add(str(op.get("target_name")))
    for tr in _rows(post, "transcripts"):
        if str(tr.get("call_key")) == call_key and tr.get("ticket"):
            names.add(str(tr["ticket"]))
    tp_name = f"AI-CALL-{session_name}"
    for ln in _rows(post, "log_links"):
        is_ticket = str(ln.get("link_doctype")) == "HD Ticket"
        if str(ln.get("parent")) == tp_name and is_ticket and ln.get("link_name"):
            names.add(str(ln["link_name"]))
    return names


def _has_link(post: Mapping[str, Any], parent: str, link_doctype: str) -> bool:
    return any(
        str(ln.get("parent")) == parent and str(ln.get("link_doctype")) == link_doctype
        for ln in _rows(post, "log_links")
    )


def _ticket_links(post: Mapping[str, Any], parent: str) -> int:
    return sum(
        1
        for ln in _rows(post, "log_links")
        if str(ln.get("parent")) == parent and str(ln.get("link_doctype")) == "HD Ticket"
    )


class _Rules:
    """The rule results of one check, in order (rule text, ok, and an optional detail)."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, name: str, ok: bool, detail: str | None = None) -> bool:
        item: dict[str, Any] = {"rule": name, "ok": bool(ok)}
        if detail is not None:
            item["detail"] = detail
        self.items.append(item)
        return bool(ok)

    def failed(self) -> bool:
        return any(not item["ok"] for item in self.items)


def _packet_records(
    pre: Mapping[str, Any],
    post: Mapping[str, Any],
    session_name: str | None,
    call_key: str,
) -> dict[str, Any]:
    """The record facts of the claim-review packet (section 7.4). Only the counts and names the
    checks already read, never transcript text."""
    empty: dict[str, Any] = {"tickets": [], "appointments": [], "lifecycle": {}, "tp_status": None}
    if session_name is None:
        return empty
    names = _call_ticket_names(post, session_name, call_key)
    tickets = [
        {
            "name": str(t["name"]),
            "ticket_type": t.get("ticket_type"),
            "priority": t.get("priority"),
            "request_subject": t.get("request_subject"),
            "ai_handoff_type": t.get("ai_handoff_type"),
            "ai_handoff_status": t.get("ai_handoff_status"),
        }
        for t in new_rows(pre, post, "tickets")
        if str(t["name"]) in names
    ]
    events = {str(e["name"]): e for e in _rows(post, "events")}
    appointments: list[dict[str, Any]] = []
    for a in new_rows(pre, post, "appointments") + changed_rows(pre, post, "appointments"):
        ev = events.get(str(a.get("calendar_event")))
        appointments.append(
            {
                "name": str(a["name"]),
                "scheduled_time": a.get("scheduled_time"),
                "ai_service_code": a.get("ai_service_code"),
                "duration_minutes": _minutes(ev) if ev is not None else None,
            }
        )
    life, _bad = lifecycle_for(post, call_key)
    counts = Counter(str(r.get("reason")) for r in life)
    tp = {str(r["name"]): r for r in _rows(post, "tp_logs")}.get(f"AI-CALL-{session_name}")
    return {
        "tickets": tickets,
        "appointments": appointments,
        "lifecycle": dict(sorted(counts.items())),
        "tp_status": tp.get("status") if tp is not None else None,
    }


def _claim_packet(
    scenario: str,
    call_key: str,
    expected: Mapping[str, Any],
    records: dict[str, Any],
) -> dict[str, Any]:
    sc = _scenario_record(expected, scenario)
    rules: Mapping[str, str] = expected.get("claim_rules", {})
    return {
        "scenario": scenario,
        "call_key": call_key,
        "claims": [{"id": c, "rule": rules.get(c, "")} for c in sc["claims"]],
        "records": records,
        "verdict": "pending_review",
    }


def _result(
    scenario: str,
    call_key: str,
    status: str,
    rules: _Rules,
    claim: dict[str, Any],
    **extra: Any,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "scenario": scenario,
        "call_key": call_key,
        "status": status,
        "results": rules.items,
        "claim_review": claim,
    }
    out.update(extra)
    return out


def _fail(
    scenario: str,
    call_key: str,
    rules: _Rules,
    expected: Mapping[str, Any],
    records: dict[str, Any] | None = None,
) -> dict[str, Any]:
    claim = _claim_packet(scenario, call_key, expected, records or {})
    return _result(scenario, call_key, "FAIL", rules, claim)


def evaluate_ah_check(
    scenario: str,
    call_key: str,
    pre: Mapping[str, Any],
    post: Mapping[str, Any],
    expected: Mapping[str, Any],
    *,
    staff_sha: str,
    runtime_sha: str,
    recipients: int,
    idle_minutes: int,
    run_id: str | None = None,
) -> dict[str, Any]:
    """The check of one AH call (section 7.3). `run_id` defaults to the post-hangup run."""
    sc = _scenario_record(expected, scenario)
    rules = _Rules()
    bound = run_id if run_id is not None else str(post.get("run_id"))
    pre_problem = ah_snapshot_problem(pre, "pre-run", bound)
    post_problem = ah_snapshot_problem(post, "post-hangup", bound)
    usable = pre_problem is None and post_problem is None and pre.get("site") == post.get("site")
    if usable:
        usable = avr.utc_text_to_ms(pre["taken_at"]) < avr.utc_text_to_ms(post["started_at"])
    detail = pre_problem or post_problem
    if detail is None and not usable:
        detail = "pre-run snapshot was taken after the post-hangup window opened"
    rules.add("snapshots usable and bound to this run", usable, detail)
    if not usable:
        return _fail(scenario, call_key, rules, expected)

    life, life_bad = lifecycle_for(post, call_key)
    reasons = Counter(str(r.get("reason")) for r in life)
    sessions = [s for s in _rows(post, "sessions") if s.get("external_session_ref") == call_key]
    session_name = str(sessions[0]["name"]) if len(sessions) == 1 else None
    tp_name = f"AI-CALL-{session_name}" if session_name else ""
    crm_name = f"AI-CRM-CALL-{session_name}" if session_name else ""
    tp_rows = [r for r in _rows(post, "tp_logs") if str(r["name"]) == tp_name]
    crm_rows = [r for r in _rows(post, "crm_logs") if str(r["name"]) == crm_name]
    connected = reasons["call.connected"] > 0 or bool(tp_rows)

    if not connected:
        return _never_connected(
            scenario,
            call_key,
            pre,
            post,
            expected,
            rules,
            sessions,
            session_name,
            reasons,
            tp_rows,
            crm_rows,
        )

    if len(sessions) != 1 or session_name is None:
        rules.add("AI Session: exactly one for the call key", False, f"{len(sessions)} sessions")
        return _fail(scenario, call_key, rules, expected)
    session = sessions[0]
    if session_name in {str(s["name"]) for s in _rows(pre, "sessions")}:
        rules.add("call started after the pre-run snapshot", False)
        return _fail(scenario, call_key, rules, expected)

    ended = bool(session.get("ended_at"))
    taken_ms = avr.utc_text_to_ms(post["taken_at"])
    expires_ms = _site_ms(session.get("expires_at"))
    activity_ms = _site_ms(session.get("last_activity_at"))
    if expires_ms is None or activity_ms is None:
        rules.add("session times are readable", False)
        return _fail(scenario, call_key, rules, expected)
    idle_ms = idle_minutes * IDLE_MS_PER_MINUTE
    expired = not ended and (expires_ms <= taken_ms or activity_ms + idle_ms <= taken_ms)
    tp = tp_rows[0] if tp_rows else None
    records = _packet_records(pre, post, session_name, call_key)
    transcripts = [t for t in _rows(post, "transcripts") if str(t.get("call_key")) == call_key]
    names = _call_ticket_names(post, session_name, call_key)
    call_tickets = [t for t in new_rows(pre, post, "tickets") if str(t["name"]) in names]
    life_names = tuple(str(n) for n in expected["frappe_recorded_events"])

    if expired:
        missing: list[str] = []
        if tp is None or str(tp.get("status")) == "In Progress":
            missing.append("call_log_end")
        if not transcripts:
            missing.append("transcript")
        if reasons["call.ended"] == 0:
            missing.append("call.ended")
        if any(str(t.get("acc_call_live")) == "1" for t in call_tickets):
            missing.append("acc_call_live_clear")
        if missing:
            _full_rules(
                rules,
                pre,
                post,
                sc,
                call_key,
                session,
                staff_sha,
                runtime_sha,
                recipients,
                life,
                life_bad,
                life_names,
            )
            return _result(
                scenario,
                call_key,
                "INCOMPLETE",
                rules,
                _claim_packet(scenario, call_key, expected, records),
                incomplete_reason="session_expired",
                missing_writes=missing,
            )

    in_progress = tp is not None and str(tp.get("status")) == "In Progress"
    if in_progress or reasons["call.ended"] == 0 or not ended:
        rules.add(
            "finalization complete at post-hangup snapshot "
            "(re-take it after the 10-minute finalize window)",
            False,
        )
        return _fail(scenario, call_key, rules, expected, records)

    _full_rules(
        rules,
        pre,
        post,
        sc,
        call_key,
        session,
        staff_sha,
        runtime_sha,
        recipients,
        life,
        life_bad,
        life_names,
    )
    status = "FAIL" if rules.failed() else "PASS"
    claim = _claim_packet(scenario, call_key, expected, records)
    return _result(scenario, call_key, status, rules, claim)


def _never_connected(
    scenario: str,
    call_key: str,
    pre: Mapping[str, Any],
    post: Mapping[str, Any],
    expected: Mapping[str, Any],
    rules: _Rules,
    sessions: list[dict[str, Any]],
    session_name: str | None,
    reasons: Counter[str],
    tp_rows: list[dict[str, Any]],
    crm_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """A call that never connected (section 7.3, rule 4): none of the connected records, and only
    the session and lifecycle rows the contract names for a call that never started."""
    nc = expected["never_connected"]
    transcripts = [t for t in _rows(post, "transcripts") if str(t.get("call_key")) == call_key]
    rules.add("no TP or CRM call log for the session", not tp_rows and not crm_rows)
    rules.add("no transcript for the call key", not transcripts)
    for key in NEVER_CONNECTED_TABLES:
        rules.add(f"no new {key} row", not new_rows(pre, post, key))
    rules.add(
        "no changed contact or appointment",
        not changed_rows(pre, post, "contacts") and not changed_rows(pre, post, "appointments"),
    )
    want_name = "session_started" if session_name is not None else "session_not_started"
    want: dict[str, int] = nc["lifecycle_events"][want_name]
    got = {k: v for k, v in reasons.items() if v}
    rules.add("lifecycle names of a call that never connected", got == want, f"expected {want}")
    if len(sessions) > 1:
        rules.add("AI Session: exactly one for the call key", False, "more than one session")
    status = "FAIL" if rules.failed() else "NEVER_CONNECTED"
    records = _packet_records(pre, post, session_name, call_key)
    claim = _claim_packet(scenario, call_key, expected, records)
    return _result(scenario, call_key, status, rules, claim)


def _full_rules(
    rules: _Rules,
    pre: Mapping[str, Any],
    post: Mapping[str, Any],
    sc: Mapping[str, Any],
    call_key: str,
    session: Mapping[str, Any],
    staff_sha: str,
    runtime_sha: str,
    recipients: int,
    life: list[dict[str, Any]],
    life_bad: bool,
    life_names: tuple[str, ...],
) -> None:
    """The full rule set of a connected call (section 7.3, rule 7). Appends to `rules`."""
    s = str(session["name"])
    rec: Mapping[str, Any] = sc["records"]
    tp_name = f"AI-CALL-{s}"
    crm_name = f"AI-CRM-CALL-{s}"
    ended = str(session.get("ended_at") or "")
    call_key_sessions = [
        x for x in _rows(post, "sessions") if x.get("external_session_ref") == call_key
    ]
    rules.add("AI Session: one for the call, ended", len(call_key_sessions) == 1 and bool(ended))

    _ticket_rules(rules, pre, post, rec, call_key, s)
    names = _call_ticket_names(post, s, call_key)
    call_tickets = [t for t in new_rows(pre, post, "tickets") if str(t["name"]) in names]

    _appointment_rules(rules, pre, post, rec, sc)

    rules.add("CRM Lead: none new", not new_rows(pre, post, "leads"))
    contact_moved = bool(new_rows(pre, post, "contacts") or changed_rows(pre, post, "contacts"))
    rules.add("Contact: none new or changed", not contact_moved)
    rules.add("Email Queue: none new", not new_rows(pre, post, "email_queue"))

    tp = _log_rule(
        rules, pre, post, "TP Call Log", rec["TP Call Log"], tp_name, staff_sha, runtime_sha
    )
    crm = _log_rule(
        rules, pre, post, "CRM Call Log", rec["CRM Call Log"], crm_name, staff_sha, runtime_sha
    )
    _transcript_rules(rules, post, rec, call_key, s, tp, crm, tp_name, crm_name, ended)

    _notification_rules(rules, pre, post, rec, sc, call_key, names, staff_sha, recipients)
    _todo_rules(rules, pre, post, rec, names, staff_sha)

    op_names = {str(o["name"]) for o in _rows(post, "operations") if str(o.get("session_id")) == s}
    got_ops = sorted(
        str(e.get("event_type"))
        for e in _rows(post, "op_events")
        if str(e.get("parent")) in op_names
    )
    rules.add("operation events match the scenario", got_ops == sorted(sc["operation_events"]))

    _lifecycle_rules(rules, sc, life, life_bad, life_names, call_key, post, call_tickets, staff_sha)


def _ticket_rules(
    rules: _Rules,
    pre: Mapping[str, Any],
    post: Mapping[str, Any],
    rec: Mapping[str, Any],
    call_key: str,
    session_name: str,
) -> None:
    names = _call_ticket_names(post, session_name, call_key)
    new_tickets = new_rows(pre, post, "tickets")
    call_tickets = [t for t in new_tickets if str(t["name"]) in names]
    stray = [t for t in new_tickets if str(t["name"]) not in names]
    spec: Mapping[str, Any] = rec["HD Ticket"]
    rules.add("HD Ticket: new count", len(call_tickets) == int(spec["count"]))
    rules.add("HD Ticket: no stray new ticket", not stray)
    bad: set[str] = set()
    for t in call_tickets:
        fields = (
            ("team", t.get("agent_group")),
            ("priority", t.get("priority")),
            ("ticket_type", t.get("ticket_type")),
            ("status", t.get("status")),
            ("ai_handoff_type", t.get("ai_handoff_type")),
            ("ai_handoff_status", t.get("ai_handoff_status")),
        )
        for key, actual in fields:
            if key not in spec:
                continue
            if key == "team":
                same = actual == spec[key]
            else:
                same = str(actual or "") == str(spec[key] or "")
            if not same:
                bad.add(key)
        has_contact = str(t.get("has_contact")) == "1"
        if "contact_link" in spec and has_contact != bool(spec["contact_link"]):
            bad.add("contact_link")
        block = spec.get("request_block")
        if block == "room_stay" and t.get("request_subject") != "Room stay request":
            bad.add("request_block")
        if block == "dining" and t.get("request_subject") != "Dining request":
            bad.add("request_block")
    rules.add("HD Ticket: fields match the scenario", not bad, ",".join(sorted(bad)) or None)
    rules.add(
        "HD Ticket: acc_call_live cleared",
        all(str(t.get("acc_call_live")) == "0" for t in call_tickets),
    )


def _appointment_rules(
    rules: _Rules,
    pre: Mapping[str, Any],
    post: Mapping[str, Any],
    rec: Mapping[str, Any],
    sc: Mapping[str, Any],
) -> None:
    spec: Mapping[str, Any] = rec["Appointment"]
    before = {str(r["name"]): r for r in _rows(pre, "appointments")}
    new_ap = new_rows(pre, post, "appointments")
    changed = changed_rows(pre, post, "appointments")
    moved_ap = [
        a
        for a in changed
        if before[str(a["name"])].get("scheduled_time") != a.get("scheduled_time")
    ]
    cancelled = [
        a
        for a in changed
        if a.get("status") == "Cancelled" and before[str(a["name"])].get("status") != "Cancelled"
    ]
    rules.add("Appointment: new count", len(new_ap) == int(spec["new"]))
    rules.add("Appointment: modified count", len(moved_ap) == int(spec["modified"]))
    rules.add("Appointment: cancelled count", len(cancelled) == int(spec["cancelled"]))
    if "status" in spec:
        rules.add(
            "Appointment: new row is Open with a service code",
            all(
                a.get("status") == spec["status"] and bool(a.get("ai_service_code")) for a in new_ap
            ),
        )
    if spec.get("ai_service_code") == "unchanged":
        rules.add(
            "Appointment: service code unchanged",
            all(
                before[str(a["name"])].get("ai_service_code") == a.get("ai_service_code")
                for a in moved_ap
            ),
        )
    ev_spec: Mapping[str, Any] = rec["Event"]
    before_ev = {str(r["name"]): r for r in _rows(pre, "events")}
    moved_ev = [
        e
        for e in changed_rows(pre, post, "events")
        if before_ev[str(e["name"])].get("starts_on") != e.get("starts_on")
    ]
    rules.add("Event: new count", len(new_rows(pre, post, "events")) == int(ev_spec["new"]))
    rules.add("Event: moved count", len(moved_ev) == int(ev_spec["moved"]))
    if "duration" not in ev_spec:
        return
    appts = new_ap + moved_ap
    if not appts:
        rules.add("Event: treatment duration and start match the appointment", False)
        return
    events = {str(e["name"]): e for e in _rows(post, "events")}
    ev = events.get(str(appts[0].get("calendar_event")))
    if ev is None:
        rules.add("Event: treatment duration and start match the appointment", False)
        return
    minutes = _minutes(ev)
    ok = MIN_CALL_MINUTES <= minutes <= MAX_CALL_MINUTES
    ok = ok and ev.get("starts_on") == appts[0].get("scheduled_time")
    if sc["fixture"].get("seeded_appointment"):
        old = before_ev.get(str(appts[0].get("calendar_event")))
        ok = ok and old is not None and _minutes(old) == minutes
    rules.add(
        "Event: treatment duration and start match the appointment",
        ok,
        f"{minutes:.0f} minutes",
    )


def _log_rule(
    rules: _Rules,
    pre: Mapping[str, Any],
    post: Mapping[str, Any],
    label: str,
    spec: Mapping[str, Any],
    log_name: str,
    staff_sha: str,
    runtime_sha: str,
) -> dict[str, Any] | None:
    """Checks one call log (TP or CRM). Returns the new row named for the session, if any."""
    doctype_key = "tp_logs" if label == "TP Call Log" else "crm_logs"
    new = new_rows(pre, post, doctype_key)
    row = next((r for r in new if str(r["name"]) == log_name), None)
    count_ok = len(new) == int(spec["count"]) and row is not None
    rules.add(f"{label}: one new row named {log_name}", count_ok)
    if row is None:
        return None
    rules.add(f"{label}: status", str(row.get("status")) == spec["status"])
    if label == "CRM Call Log":
        rules.add(f"{label}: type", str(row.get("type")) == spec["type"])
    want_sha = staff_sha if spec["receiver"] == "staff" else runtime_sha
    rules.add(f"{label}: receiver", row.get("receiver_sha") == want_sha)
    if label == "TP Call Log":
        rules.add(
            f"{label}: contact link",
            _has_link(post, log_name, "Contact") == bool(spec["contact_link"]),
        )
        rules.add(
            f"{label}: ticket links",
            _ticket_links(post, log_name) == int(spec["ticket_links"]),
        )
        rules.add(f"{label}: duration", _num(row.get("duration")) > 0)
    else:
        rules.add(
            f"{label}: contact link",
            _has_link(post, log_name, "Contact") == bool(spec["contact_link"]),
        )
        rules.add(
            f"{label}: reference",
            bool(row.get("reference_doctype")) == (spec["reference"] is not None),
        )
    rules.add(f"{label}: no recording", str(row.get("has_recording")) == "0")
    return row


def _transcript_rules(
    rules: _Rules,
    post: Mapping[str, Any],
    rec: Mapping[str, Any],
    call_key: str,
    session_name: str,
    tp: dict[str, Any] | None,
    crm: dict[str, Any] | None,
    tp_name: str,
    crm_name: str,
    ended: str,
) -> None:
    spec: Mapping[str, Any] = rec["AI Call Transcript"]
    trs = [t for t in _rows(post, "transcripts") if str(t.get("call_key")) == call_key]
    rules.add("AI Call Transcript: count", len(trs) == int(spec["count"]))
    if not trs:
        return
    tr = trs[0]
    rules.add(
        "AI Call Transcript: staff segments",
        _num(tr.get("staff_segments")) == float(spec["staff_segments"]),
    )
    rules.add(
        "AI Call Transcript: linked to the call",
        tr.get("tp_call_log") == tp_name
        and tr.get("crm_call_log") == crm_name
        and tr.get("ai_session") == session_name,
    )
    pointers = _rows(post, "pointers")
    for name in (tp_name, crm_name):
        count = sum(
            1
            for p in pointers
            if str(p.get("reference_name")) == name and str(p.get("is_pointer")) == "1"
        )
        rules.add(f"AI Call Transcript: one pointer comment on {name}", count == 1)
    stored_before = (
        str(tr.get("creation")) <= ended
        and tp is not None
        and str(tp.get("modified")) <= ended
        and crm is not None
        and str(crm.get("modified")) <= ended
    )
    rules.add("AI Call Transcript: stored before the session ended", stored_before)


def _notification_rules(
    rules: _Rules,
    pre: Mapping[str, Any],
    post: Mapping[str, Any],
    rec: Mapping[str, Any],
    sc: Mapping[str, Any],
    call_key: str,
    names: set[str],
    staff_sha: str,
    recipients: int,
) -> None:
    alert_spec: Mapping[str, Any] = rec["Notification Log (Alert)"]
    prefix = f"acc-call:{call_key}:"
    alerts = [
        n
        for n in _rows(post, "notifications")
        if str(n.get("type")) == "Alert" and str(n.get("email_header")).startswith(prefix)
    ]
    want = recipients if alert_spec["count"] == "recipients" else int(alert_spec["count"])
    rules.add("Notification Log (Alert): count", len(alerts) == want)
    if "subject" in alert_spec:
        rules.add(
            "Notification Log (Alert): subject kind",
            all(a.get("subject_kind") == alert_spec["subject"] for a in alerts),
        )
    if sc["staff_actions"]:
        rules.add(
            "Notification Log (Alert): staff recipient",
            any(a.get("for_user_sha") == staff_sha for a in alerts),
        )
    assign_spec: Mapping[str, Any] = rec["Notification Log (Assignment)"]
    assigns = [
        n
        for n in new_rows(pre, post, "notifications")
        if str(n.get("type")) == "Assignment"
        and n.get("document_type") == "HD Ticket"
        and str(n.get("document_name")) in names
    ]
    rules.add("Notification Log (Assignment): count", len(assigns) == int(assign_spec["count"]))


def _todo_rules(
    rules: _Rules,
    pre: Mapping[str, Any],
    post: Mapping[str, Any],
    rec: Mapping[str, Any],
    names: set[str],
    staff_sha: str,
) -> None:
    spec: Mapping[str, Any] = rec["ToDo (HD Ticket)"]
    todos = [t for t in new_rows(pre, post, "todos") if str(t.get("reference_name")) in names]
    rules.add("ToDo (HD Ticket): count", len(todos) == int(spec["count"]))
    if "status" in spec:
        rules.add(
            "ToDo (HD Ticket): status",
            all(str(t.get("status")) == spec["status"] for t in todos),
        )
    if spec.get("allocated_to") == "round_robin_front_desk":
        rules.add(
            "ToDo (HD Ticket): allocated to the Front Desk user",
            all(
                t.get("allocated_to_sha") == staff_sha and t.get("status") == "Open" for t in todos
            ),
        )


def _call_key_of(row: Mapping[str, Any]) -> object:
    details = row.get("details")
    return details.get("call_key") if isinstance(details, dict) else None


def _lifecycle_rules(
    rules: _Rules,
    sc: Mapping[str, Any],
    life: list[dict[str, Any]],
    life_bad: bool,
    life_names: tuple[str, ...],
    call_key: str,
    post: Mapping[str, Any],
    call_tickets: list[dict[str, Any]],
    staff_sha: str,
) -> None:
    wanted: Mapping[str, int] = sc["lifecycle_events"]
    counts = Counter(str(r.get("reason")) for r in life)
    rules.add(
        "lifecycle counts match the scenario",
        all(counts[name] == int(wanted.get(name, 0)) for name in life_names),
    )
    cids = [str(r.get("correlation_id")) for r in life]
    rules.add("lifecycle correlation ids are unique", len(set(cids)) == len(cids))
    rules.add(
        "lifecycle details carry the call key",
        not life_bad and all(_call_key_of(r) == call_key for r in life),
    )
    if sc["staff_actions"]:
        ended_rows = [r for r in life if r.get("reason") == "call.ended"]
        trs = [t for t in _rows(post, "transcripts") if str(t.get("call_key")) == call_key]
        staff_ms_ok = bool(ended_rows) and _num(_data(ended_rows[0]).get("staff_ms", 0)) > 0
        segments_ok = bool(trs) and _num(trs[0].get("staff_segments")) >= 1
        rules.add("staff segment duration recorded", staff_ms_ok and segments_ok)
    escalations = [r for r in life if r.get("reason") == "escalation.requested"]
    joined_ns = {str(_data(r).get("n")) for r in life if r.get("reason") == "staff.joined"}
    esc_ns = {str(_data(r).get("n")) for r in escalations}
    joined = len(esc_ns & joined_ns)
    unanswered = len(escalations) - joined
    callbacks = [
        t
        for t in call_tickets
        if str(t.get("status")) == "Open"
        and str(t.get("ai_handoff_type")) == "callback"
        and str(t.get("ai_handoff_status")) == "requested"
    ]
    mis: Mapping[str, Any] = sc["mis"]
    rules.add(
        "MIS split matches the scenario",
        joined == int(mis["escalated_joined"])
        and unanswered == int(mis["escalated_unanswered"])
        and len(callbacks) == int(mis["callbacks_pending"]),
    )


def _verdict_for(result: dict[str, Any]) -> int:
    status = result["status"]
    if status == "PASS":
        return avr.EXIT_PASS
    if status == "INCOMPLETE":
        return EXIT_INCOMPLETE
    if status == "NEVER_CONNECTED":
        return EXIT_NEVER_CONNECTED
    return avr.EXIT_FAIL


def _read_snapshot(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """A snapshot file as an object, or the fixed reason it could not be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "snapshot file is missing"
    except (OSError, ValueError):
        return None, "snapshot file is unreadable or not JSON"
    if not isinstance(data, dict):
        return None, "snapshot file is not an object"
    return data, None


def cmd_ah_check(args: argparse.Namespace) -> int:
    """Checks one AH call against the two Hub snapshots in <run-dir>/record-snapshots/."""
    if not CALL_KEY_RE.match(args.call_key or "") or args.recipients < 1:
        print("ah-check: usage (call key shape or recipients)")
        return avr.EXIT_USAGE
    if not re.match(r"^AH-0[1-8]$", args.scenario or ""):
        print("ah-check: usage (scenario AH-01 .. AH-08)")
        return avr.EXIT_USAGE
    try:
        expected = load_expected(Path(args.expected) if args.expected else EXPECTED_DEFAULT)
    except ValueError:
        print("ah-check: usage (expected-records contract)")
        return avr.EXIT_USAGE
    run_dir = Path(args.run_dir)
    snap_dir = run_dir / "record-snapshots"
    pre, pre_problem = _read_snapshot(snap_dir / PRE_RUN_FILE)
    post, post_problem = _read_snapshot(snap_dir / POST_HANGUP_FILE)
    staff_sha = user_sha(args.staff_user)
    runtime_sha = user_sha(args.runtime_user)
    if pre is None or post is None:
        reason = pre_problem or post_problem or "snapshot file is unreadable"
        rules = _Rules()
        rules.add("snapshot files readable and well formed", False, reason)
        result = _result(
            args.scenario,
            args.call_key,
            "FAIL",
            rules,
            _claim_packet(args.scenario, args.call_key, expected, {}),
        )
    else:
        result = evaluate_ah_check(
            args.scenario,
            args.call_key,
            pre,
            post,
            expected,
            staff_sha=staff_sha,
            runtime_sha=runtime_sha,
            recipients=args.recipients,
            idle_minutes=args.idle_minutes,
            run_id=args.run_id,
        )
    run_dir.mkdir(parents=True, exist_ok=True)
    claim = result.pop("claim_review")
    (run_dir / "records-ah-check.json").write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (run_dir / "claim-review.json").write_text(
        json.dumps({**claim, "scenario": args.scenario}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    for item in result["results"]:
        print(f"{'ok' if item['ok'] else 'FAIL'}: {item['rule']}")
    print(f"{args.scenario} ah-check: {result['status']}")
    return _verdict_for(result)
