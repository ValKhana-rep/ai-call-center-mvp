"""The durable reservation ledger for guest calls (S1-3, PACKET W3; S1-3a contract alignment).

A campaign admission (a verified HS256 JWT, see guest_admission.py) is consumed and reserved
conservatively BEFORE a usable token is returned. The jti is inserted in the same ``BEGIN
IMMEDIATE`` transaction as the reservation, so a replay can never reserve twice, and a refused
request consumes nothing. Every state change happens inside ``BEGIN IMMEDIATE`` on a fresh
connection (WAL, ``synchronous=FULL``), so two processes or threads cannot both pass a cap check.
Money is integer micro-dollars; no float is stored or compared.

States (the stored values are the contract names of call-token-api.md section 6):
RESERVED (a token may be used, nothing billed) -> DISPATCHED (the worker accepted the job,
billable) -> ACTIVE (the call connected) -> SETTLED (settled once, with the measured usage
aggregate, or with the full reservation when usage cannot be measured). RESERVED past its claim
deadline, or whose mint failed -> EXPIRED (never dispatched, so provably unbilled). RESERVED,
DISPATCHED or ACTIVE at worker start -> AMBIGUOUS (charged the full reservation until an operator
settles it; the campaign is halted meanwhile). Rows are never deleted.

Command line (no secret is ever printed):

    python -m receptionist.guest_ledger admit --key-file PATH --run RUN --round N \
        --scenario S --kind K --max-call-s N --out FILE [--lifetime-s N]
    python -m receptionist.guest_ledger status --db PATH [--campaign NAME]
    python -m receptionist.guest_ledger reconcile --db PATH
    python -m receptionist.guest_ledger reconcile --db PATH \
        --reservation ID --minutes M --cost-micros C
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from receptionist.guest_admission import (
    AdmissionClaims,
    AdmissionInvalid,
    admission_key_bytes,
    sign_admission,
    verify_admission,
)
from receptionist.guest_contract import (
    ADMISSION_AUDIENCE,
    ADMISSION_ISSUER,
    ADMISSION_MAX_CALL_S_MAX,
    ADMISSION_MAX_CALL_S_MIN,
    ADMISSION_MAX_LIFETIME_S,
    AGENT_NAME,
    AUDIO_IN_MICROS_PER_TOKEN,
    AUDIO_MICROS_PER_MIN,
    AUDIO_OUT_MICROS_PER_TOKEN,
    CAMPAIGN_DEFAULT,
    CAMPAIGN_HARD_CAP_MICROS,
    CAMPAIGN_MAX_CALLS,
    CAMPAIGN_MAX_CALLS_PER_RUN,
    CAMPAIGN_MAX_MINUTES,
    CAMPAIGN_MAX_RERUNS,
    CAMPAIGN_STOP_REPORT_MICROS,
    CLAIM_GRACE_S,
    CONTEXT_MICROS_PER_TOKEN,
    CONTEXT_TRIGGER_TOKENS,
    IDENTITY_PREFIX,
    KIND_PROTOCOL,
    KIND_RERUN,
    MAX_TURNS_CAP,
    MAX_TURNS_PER_MINUTE,
    ROOM_PREFIX,
    TEXT_OUT_HALF_MICROS_PER_TOKEN,
    TEXT_OUT_MICROS_PER_TURN,
    TOKEN_TTL_S,
    WREN_RESERVE_MICROS,
)
from receptionist.ids import new_ulid

logger = logging.getLogger("receptionist.guest.ledger")

SCHEMA_VERSION: Final = 2

# Stored state values: the contract names (call-token-api.md section 6). Upper-case aliases only.
RESERVED: Final = "reserved"
DISPATCHED: Final = "dispatched"
ACTIVE: Final = "active"
SETTLED: Final = "settled"
EXPIRED: Final = "expired"
AMBIGUOUS: Final = "ambiguous"
# States that hold a concurrency slot and count as a call against the caps.
ACTIVE_STATES: Final = (RESERVED, DISPATCHED, ACTIVE)
# States that are booked at their reserved figures or their settled figures (all but EXPIRED).
COUNTED_STATES: Final = (RESERVED, DISPATCHED, ACTIVE, SETTLED, AMBIGUOUS)
_COUNT_DIGITS: Final = re.compile(r"[0-9]{1,12}")
_USAGE_KEYS: Final = (
    "llm_in",
    "llm_in_audio",
    "llm_in_text",
    "llm_out",
    "llm_out_audio",
    "llm_out_text",
    "llm_out_reasoning",
)

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS campaign (
    name TEXT PRIMARY KEY,
    hard_cap_micros INTEGER NOT NULL,
    stop_report_micros INTEGER NOT NULL,
    max_minutes INTEGER NOT NULL,
    max_calls INTEGER NOT NULL,
    max_calls_per_run INTEGER NOT NULL,
    max_reruns INTEGER NOT NULL,
    halted INTEGER NOT NULL DEFAULT 0,
    halt_reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS admission_jti (
    jti TEXT PRIMARY KEY,
    campaign TEXT NOT NULL,
    reservation_id TEXT NOT NULL,
    consumed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reservation (
    id TEXT PRIMARY KEY,
    campaign TEXT NOT NULL,
    run TEXT NOT NULL,
    scenario TEXT NOT NULL,
    kind TEXT NOT NULL,
    round INTEGER NOT NULL,
    jti TEXT NOT NULL,
    max_call_s INTEGER NOT NULL,
    state TEXT NOT NULL,
    room TEXT NOT NULL,
    identity TEXT NOT NULL,
    reserved_minutes INTEGER NOT NULL,
    reserved_cost_micros INTEGER NOT NULL,
    claim_deadline REAL NOT NULL,
    created_at REAL NOT NULL,
    job_id TEXT,
    claimed_at REAL,
    active_at REAL,
    ended_at REAL,
    actual_minutes INTEGER,
    actual_cost_micros INTEGER,
    settle_basis TEXT
);
CREATE INDEX IF NOT EXISTS reservation_by_campaign ON reservation (campaign, state);
"""


class Refused(Exception):
    """A reservation, claim or settlement was refused. The message is a reason code."""


class LedgerSchemaError(RuntimeError):
    """The ledger file is not in the schema this code reads. It is never reused silently."""


@dataclass(frozen=True, repr=False)
class Reservation:
    id: str
    campaign: str
    run: str
    scenario: str
    room: str
    identity: str
    reserved_minutes: int
    reserved_cost_micros: int
    claim_deadline: float
    kind: str
    round: int
    max_call_s: int

    def __repr__(self) -> str:
        return (
            f"Reservation(kind={self.kind!r}, round={self.round}, "
            f"minutes={self.reserved_minutes})"
        )


@dataclass(frozen=True, repr=False)
class CallView:
    """The reservation fields a call needs, read only (same shape as the S1-4b wiring)."""

    room: str
    identity: str
    reserved_minutes: int
    created_at: float
    state: str
    kind: str
    max_call_s: int

    def __repr__(self) -> str:
        return (
            f"CallView(state={self.state!r}, minutes={self.reserved_minutes}, "
            f"kind={self.kind!r})"
        )


@dataclass(frozen=True, repr=False)
class MeasuredUsage:
    """One call's aggregate over all model sessions (A-2): token counts only, no text."""

    input_tokens: int
    output_audio_tokens: int
    output_text_tokens: int  # text + reasoning
    output_other_tokens: int  # llm_out minus the classified parts, priced at the audio rate
    model_sessions: int

    def __repr__(self) -> str:
        return f"MeasuredUsage(sessions={self.model_sessions})"

    @classmethod
    def from_fields(cls, fields: Mapping[str, str], model_sessions: int) -> MeasuredUsage | None:
        """From the keys of ``CallUsage.fields()``. Any missing, ``unavailable``, signed or
        decimal value makes the usage unmeasurable (``None``): the call then settles on the full
        reservation (fail closed)."""
        if model_sessions < 1:
            return None
        values: dict[str, int] = {}
        for key in _USAGE_KEYS:
            raw = fields.get(key)
            if not isinstance(raw, str) or _COUNT_DIGITS.fullmatch(raw) is None:
                return None
            values[key] = int(raw)
        return cls(
            input_tokens=max(values["llm_in"], values["llm_in_audio"] + values["llm_in_text"]),
            output_audio_tokens=values["llm_out_audio"],
            output_text_tokens=values["llm_out_text"] + values["llm_out_reasoning"],
            output_other_tokens=max(
                0,
                values["llm_out"]
                - values["llm_out_audio"]
                - values["llm_out_text"]
                - values["llm_out_reasoning"],
            ),
            model_sessions=model_sessions,
        )


def max_model_turns(max_call_s: int) -> int:
    """max_model_turns of call-token-api.md section 6: min(40, ceil(4 x max_call_s / 60))."""
    return min(MAX_TURNS_CAP, -(-MAX_TURNS_PER_MINUTE * max_call_s // 60))


def reservation_cost_micros(max_call_s: int) -> int:
    """The conservative worst case reserved before any token exists (call-token-api.md section 6,
    addendum A-1): audio for the whole call, re-billed context, text output and the Wren chat."""
    turns = max_model_turns(max_call_s)
    audio = -(-max_call_s * AUDIO_MICROS_PER_MIN // 60)
    context = turns * CONTEXT_TRIGGER_TOKENS * CONTEXT_MICROS_PER_TOKEN
    text_out = turns * TEXT_OUT_MICROS_PER_TURN
    return audio + context + text_out + WREN_RESERVE_MICROS


def measured_cost_micros(usage: MeasuredUsage) -> int:
    """The settled cost of a measured call (A-2). Every input is priced at the audio input rate
    (contract section 6); the Wren chat term is counted as spent because the worker cannot measure
    it."""
    return (
        AUDIO_IN_MICROS_PER_TOKEN * usage.input_tokens
        + AUDIO_OUT_MICROS_PER_TOKEN * (usage.output_audio_tokens + usage.output_other_tokens)
        + -(-TEXT_OUT_HALF_MICROS_PER_TOKEN * usage.output_text_tokens // 2)
        + WREN_RESERVE_MICROS
    )


def elapsed_minutes(elapsed_s: float) -> int:
    """Elapsed time rounded up to whole minutes, for the minutes cap."""
    return math.ceil(max(0.0, elapsed_s) / 60)


def _ceil_minutes(max_call_s: int) -> int:
    return -(-max_call_s // 60)


_WAL_RETRY_SECONDS: Final = 5.0


def _switch_to_wal(execute: Callable[[str], object]) -> None:
    """``PRAGMA journal_mode=WAL`` with a bounded retry. Two fresh initialisers can race the
    switch, and SQLite may return SQLITE_BUSY without invoking the busy handler during the
    transition. Only lock and busy errors are retried, for up to ``_WAL_RETRY_SECONDS``."""
    deadline = time.monotonic() + _WAL_RETRY_SECONDS
    delay = 0.01
    while True:
        try:
            execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            transient = "locked" in message or "busy" in message
            if not transient or time.monotonic() >= deadline:
                raise
        time.sleep(delay)
        delay = min(delay * 2, 0.2)


def _has_user_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite%' LIMIT 1"
    ).fetchone()
    return row is not None


def _split_statements(script: str) -> list[str]:
    """The single statements of a DDL script. ``executescript`` cannot run inside an explicit
    transaction (it commits first), so each statement is executed on the open connection."""
    statements: list[str] = []
    pending = ""
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            if pending.strip():
                statements.append(pending.strip())
            pending = ""
    if pending.strip():
        raise RuntimeError("the schema script ends in the middle of a statement")
    return statements


class Ledger:
    """One SQLite file. Each operation opens its own connection; writes are serialised."""

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self._path = str(path)
        self._clock = clock

    def __repr__(self) -> str:
        return "Ledger()"  # never the path or any row

    # --- connection and transactions -------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")  # before the journal-mode switch
        _switch_to_wal(conn.execute)
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    def init(self) -> None:
        """Create the S1-3a schema (version 2) in ONE ``BEGIN IMMEDIATE`` transaction: the schema
        detection, the DDL and the ``user_version`` stamp commit together or not at all. A crash
        leaves the file as it was (an empty file is simply initialised again), never a half-built
        v2 ledger. Concurrent initialisers serialise on the write lock; the second one finds
        version 2 and does nothing. A file of another schema is refused, never reused: before
        S1-3a there is no live ledger, so there is no migration."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version != SCHEMA_VERSION:
                    # only a file with no user tables at version 0 is new; anything else is not ours
                    if version != 0 or _has_user_tables(conn):
                        raise LedgerSchemaError("the guest ledger is not the S1-3a schema")
                    for statement in _split_statements(SCHEMA):
                        conn.execute(statement)
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    def now(self) -> float:
        return self._clock()

    # --- campaign (operator side) ---------------------------------------------------------

    @staticmethod
    def _ensure_campaign(conn: sqlite3.Connection, name: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO campaign (name, hard_cap_micros, stop_report_micros,"
            " max_minutes, max_calls, max_calls_per_run, max_reruns)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                name,
                CAMPAIGN_HARD_CAP_MICROS,
                CAMPAIGN_STOP_REPORT_MICROS,
                CAMPAIGN_MAX_MINUTES,
                CAMPAIGN_MAX_CALLS,
                CAMPAIGN_MAX_CALLS_PER_RUN,
                CAMPAIGN_MAX_RERUNS,
            ),
        )

    def ensure_campaign(self, name: str) -> None:
        with self._tx() as conn:
            self._ensure_campaign(conn, name)

    # --- the reservation path (before a token exists) -------------------------------------

    def reserve(
        self,
        claims: AdmissionClaims,
        *,
        campaign: str,
        max_concurrent: int,
        now: float,
        new_id: Callable[[], str] = new_ulid,
        new_identity_id: Callable[[], str] = new_ulid,
    ) -> Reservation:
        """Reserve one call for verified admission claims. Every check, the jti insert and the
        reservation insert share one transaction: a refusal or a failed insert rolls back
        everything, so the jti stays unconsumed and nothing is reserved."""
        max_call_s = claims.max_call_s
        minutes = _ceil_minutes(max_call_s)
        cost = reservation_cost_micros(max_call_s)
        with self._tx() as conn:
            camp = conn.execute("SELECT * FROM campaign WHERE name = ?", (campaign,)).fetchone()
            if camp is None or camp["halted"]:
                raise Refused("campaign_halted")
            if conn.execute(
                "SELECT 1 FROM reservation WHERE campaign = ? AND state = ? LIMIT 1",
                (campaign, AMBIGUOUS),
            ).fetchone():
                raise Refused("ambiguous_pending")
            if conn.execute("SELECT 1 FROM admission_jti WHERE jti = ?", (claims.jti,)).fetchone():
                raise Refused("admission_used")
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM reservation WHERE campaign = ? AND state IN (?, ?, ?)",
                (campaign, *ACTIVE_STATES),
            ).fetchone()["n"]
            if active >= max_concurrent:
                raise Refused("concurrency")

            calls = 0
            reruns = 0
            nonreruns = 0
            run_protocol = 0
            used_minutes = 0
            used_cost = 0
            for row in conn.execute(
                "SELECT run, kind, state, reserved_minutes, reserved_cost_micros,"
                " actual_minutes, actual_cost_micros FROM reservation"
                " WHERE campaign = ? AND state != ?",
                (campaign, EXPIRED),
            ):
                calls += 1
                if row["kind"] == KIND_RERUN:
                    reruns += 1
                else:
                    nonreruns += 1
                if row["kind"] == KIND_PROTOCOL and row["run"] == claims.run:
                    run_protocol += 1
                if row["state"] == SETTLED:
                    used_minutes += row["actual_minutes"]
                    used_cost += row["actual_cost_micros"]
                else:
                    used_minutes += row["reserved_minutes"]
                    used_cost += row["reserved_cost_micros"]

            if calls + 1 > camp["max_calls"]:
                raise Refused("cap_calls")
            if claims.kind == KIND_RERUN and reruns + 1 > camp["max_reruns"]:
                raise Refused("cap_reruns")
            # protocol and canary calls share the calls that are not re-runs (32 of 34)
            if claims.kind != KIND_RERUN and nonreruns + 1 > camp["max_calls"] - camp["max_reruns"]:
                raise Refused("cap_calls")
            # the per-run cap counts protocol calls only (the harness roundSubCap)
            if claims.kind == KIND_PROTOCOL and run_protocol + 1 > camp["max_calls_per_run"]:
                raise Refused("cap_calls_per_run")
            if used_minutes + minutes > camp["max_minutes"]:
                raise Refused("cap_minutes")
            # Stop-and-report and the hard cap: the lower of the two governs admissions. A line
            # already reached by settled spend stops admissions ("cap_stop", the wire budget_stop);
            # a reservation the remaining dollars cannot cover is "cap_cost" (budget_exhausted).
            stop_micros = min(camp["stop_report_micros"], camp["hard_cap_micros"])
            if used_cost >= stop_micros:
                raise Refused("cap_stop")
            if used_cost + cost > stop_micros:
                raise Refused("cap_cost")

            reservation_id = new_id()
            room = ROOM_PREFIX + reservation_id
            # a second, independent ULID (tokens.md section 1)
            identity = IDENTITY_PREFIX + new_identity_id()
            deadline = now + TOKEN_TTL_S + CLAIM_GRACE_S
            try:
                conn.execute(
                    "INSERT INTO admission_jti (jti, campaign, reservation_id, consumed_at)"
                    " VALUES (?, ?, ?, ?)",
                    (claims.jti, campaign, reservation_id, now),
                )
            except sqlite3.IntegrityError:
                raise Refused("admission_used") from None
            conn.execute(
                "INSERT INTO reservation (id, campaign, run, scenario, kind, round, jti,"
                " max_call_s, state, room, identity, reserved_minutes, reserved_cost_micros,"
                " claim_deadline, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    reservation_id,
                    campaign,
                    claims.run,
                    claims.scenario,
                    claims.kind,
                    claims.round,
                    claims.jti,
                    max_call_s,
                    RESERVED,
                    room,
                    identity,
                    minutes,
                    cost,
                    deadline,
                    now,
                ),
            )
        return Reservation(
            id=reservation_id,
            campaign=campaign,
            run=claims.run,
            scenario=claims.scenario,
            room=room,
            identity=identity,
            reserved_minutes=minutes,
            reserved_cost_micros=cost,
            claim_deadline=deadline,
            kind=claims.kind,
            round=claims.round,
            max_call_s=max_call_s,
        )

    def release(self, reservation_id: str) -> bool:
        """A reservation whose token could not be minted: RESERVED -> EXPIRED (never billed). The
        jti stays consumed: the admission was used, and the harness re-mints with a new jti."""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE reservation SET state = ? WHERE id = ? AND state = ?",
                (EXPIRED, reservation_id, RESERVED),
            )
            return cur.rowcount == 1

    # --- the admission hook (job accepted by the worker) ----------------------------------

    def claim(
        self, reservation_id: str, *, room: str, agent_name: str, job_id: str, now: float
    ) -> bool:
        """RESERVED -> DISPATCHED, in one transaction, only when the room and agent match, the
        claim deadline has not passed and the campaign has no ambiguous row. The caller accepts the
        job only on ``True``; the claim is committed first, so a rejected job is never billed."""
        if agent_name != AGENT_NAME:
            return False
        with self._tx() as conn:
            row = conn.execute(
                "SELECT campaign, state, room, claim_deadline FROM reservation WHERE id = ?",
                (reservation_id,),
            ).fetchone()
            if row is None or row["state"] != RESERVED or row["room"] != room:
                return False
            if now > row["claim_deadline"]:
                return False
            if conn.execute(
                "SELECT 1 FROM reservation WHERE campaign = ? AND state = ? LIMIT 1",
                (row["campaign"], AMBIGUOUS),
            ).fetchone():
                return False
            conn.execute(
                "UPDATE reservation SET state = ?, job_id = ?, claimed_at = ? WHERE id = ?",
                (DISPATCHED, job_id, now, reservation_id),
            )
        return True

    def mark_active(self, reservation_id: str, *, now: float) -> bool:
        """DISPATCHED -> ACTIVE when the call connects. Idempotent: an ACTIVE row returns ``True``
        unchanged. Any other state returns ``False`` and changes nothing."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT state FROM reservation WHERE id = ?", (reservation_id,)
            ).fetchone()
            if row is None:
                return False
            if row["state"] == ACTIVE:
                return True
            if row["state"] != DISPATCHED:
                return False
            conn.execute(
                "UPDATE reservation SET state = ?, active_at = ? WHERE id = ?",
                (ACTIVE, now, reservation_id),
            )
        return True

    def settle(self, reservation_id: str, usage: MeasuredUsage | None, *, now: float) -> bool:
        """DISPATCHED or ACTIVE -> SETTLED, once. With measured usage the cost is the measured
        cost, even above the reservation (so the campaign caps see real spend). Without it the
        full reservation is the cost (fail closed). The first settle wins: a SETTLED row stays as
        it is and reports ``True``. Any other state returns ``False`` and changes nothing."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT state, claimed_at, reserved_cost_micros FROM reservation WHERE id = ?",
                (reservation_id,),
            ).fetchone()
            if row is None:
                return False
            if row["state"] == SETTLED:
                return True
            if row["state"] not in (DISPATCHED, ACTIVE) or row["claimed_at"] is None:
                return False
            minutes = elapsed_minutes(now - row["claimed_at"])
            if usage is not None:
                cost = measured_cost_micros(usage)
                basis = "measured"
                sessions = usage.model_sessions
            else:
                cost = row["reserved_cost_micros"]
                basis = "reserved"
                sessions = 0
            if cost > row["reserved_cost_micros"]:
                logger.warning("ledger.over_reservation")
            conn.execute(
                "UPDATE reservation SET state = ?, ended_at = ?, actual_minutes = ?,"
                " actual_cost_micros = ?, settle_basis = ? WHERE id = ?",
                (SETTLED, now, minutes, cost, basis, reservation_id),
            )
        logger.info(
            "ledger.settle basis=%s model_sessions=%d cost_micros=%d", basis, sessions, cost
        )
        return True

    def reservation_max_call_s(self, reservation_id: str) -> int | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT max_call_s FROM reservation WHERE id = ?", (reservation_id,)
            ).fetchone()
        return None if row is None else int(row["max_call_s"])

    def call_view(self, reservation_id: str) -> CallView | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT room, identity, reserved_minutes, created_at, state, kind, max_call_s"
                " FROM reservation WHERE id = ?",
                (reservation_id,),
            ).fetchone()
        if row is None:
            return None
        return CallView(
            room=row["room"],
            identity=row["identity"],
            reserved_minutes=int(row["reserved_minutes"]),
            created_at=float(row["created_at"]),
            state=row["state"],
            kind=row["kind"],
            max_call_s=int(row["max_call_s"]),
        )

    # --- reconciliation -----------------------------------------------------------------------

    def reconcile(self, *, now: float, startup: bool) -> dict[str, int]:
        """RESERVED past its claim deadline -> EXPIRED (unbilled: the claim commits before accept
        and is refused after the deadline, in the same serialised transaction). At worker start
        every RESERVED, DISPATCHED and ACTIVE row is AMBIGUOUS and its campaign is halted until an
        operator settles it (call-token-api.md section 6: fail closed). A reservation still inside
        its window may have reached a room the worker can no longer see."""
        counts = {"expired": 0, "ambiguous": 0}
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE reservation SET state = ? WHERE state = ? AND claim_deadline < ?",
                (EXPIRED, RESERVED, now),
            )
            counts["expired"] = cur.rowcount
            if startup:
                campaigns = conn.execute(
                    "SELECT DISTINCT campaign FROM reservation WHERE state IN (?, ?, ?)",
                    ACTIVE_STATES,
                ).fetchall()
                counts["ambiguous"] = conn.execute(
                    "UPDATE reservation SET state = ? WHERE state IN (?, ?, ?)",
                    (AMBIGUOUS, *ACTIVE_STATES),
                ).rowcount
                for row in campaigns:
                    conn.execute(
                        "UPDATE campaign SET halted = 1, halt_reason = 'ambiguous' WHERE name = ?",
                        (row["campaign"],),
                    )
        return counts

    def settle_ambiguous(
        self, reservation_id: str, *, minutes: int, cost_micros: int, now: float
    ) -> bool:
        """An operator settles an AMBIGUOUS row with the figures from the provider's records (basis
        ``operator``). The campaign is unhalted only when no ambiguous row is left."""
        if minutes < 0 or cost_micros < 0:
            raise ValueError("minutes and cost must not be negative")
        with self._tx() as conn:
            row = conn.execute(
                "SELECT campaign, state FROM reservation WHERE id = ?", (reservation_id,)
            ).fetchone()
            if row is None or row["state"] != AMBIGUOUS:
                return False
            conn.execute(
                "UPDATE reservation SET state = ?, ended_at = ?, actual_minutes = ?,"
                " actual_cost_micros = ?, settle_basis = 'operator' WHERE id = ?",
                (SETTLED, now, minutes, cost_micros, reservation_id),
            )
            left = conn.execute(
                "SELECT COUNT(*) AS n FROM reservation WHERE campaign = ? AND state = ?",
                (row["campaign"], AMBIGUOUS),
            ).fetchone()["n"]
            if left == 0:
                conn.execute(
                    "UPDATE campaign SET halted = 0, halt_reason = '' WHERE name = ?",
                    (row["campaign"],),
                )
        return True

    # --- status (no identifiers that grant anything, no secrets) -----------------------------

    def status(self, campaign: str) -> dict[str, Any]:
        with self._tx() as conn:
            camp = conn.execute("SELECT * FROM campaign WHERE name = ?", (campaign,)).fetchone()
            if camp is None:
                return {"campaign": campaign, "present": False}
            counts = {
                row["state"]: row["n"]
                for row in conn.execute(
                    "SELECT state, COUNT(*) AS n FROM reservation WHERE campaign = ?"
                    " GROUP BY state",
                    (campaign,),
                )
            }
            used = conn.execute(
                "SELECT"
                " COALESCE(SUM(CASE WHEN state = ? THEN actual_minutes"
                " ELSE reserved_minutes END), 0) AS m,"
                " COALESCE(SUM(CASE WHEN state = ? THEN actual_cost_micros"
                " ELSE reserved_cost_micros END), 0) AS c"
                " FROM reservation WHERE campaign = ? AND state != ?",
                (SETTLED, SETTLED, campaign, EXPIRED),
            ).fetchone()
            reruns = conn.execute(
                "SELECT COUNT(*) AS n FROM reservation WHERE campaign = ? AND kind = ?"
                " AND state != ?",
                (campaign, KIND_RERUN, EXPIRED),
            ).fetchone()["n"]
        return {
            "campaign": campaign,
            "present": True,
            "halted": bool(camp["halted"]),
            "halt_reason": camp["halt_reason"],
            "states": counts,
            "reruns_used": int(reruns),
            "minutes_committed_or_reserved": int(used["m"]),
            "cost_micros_committed_or_reserved": int(used["c"]),
            "hard_cap_micros": camp["hard_cap_micros"],
            "stop_report_micros": camp["stop_report_micros"],
        }


def _admit(args: argparse.Namespace) -> int:
    """Mint one campaign admission JWT into a new mode-600 file. Prints no token, jti or key."""
    try:
        key = admission_key_bytes(Path(args.key_file).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        print("refused: key", file=sys.stderr)
        return 2
    if not 1 <= args.lifetime_s <= ADMISSION_MAX_LIFETIME_S:
        print("refused: lifetime", file=sys.stderr)
        return 2
    iat = int(time.time())
    claims: dict[str, object] = {
        "iss": ADMISSION_ISSUER,
        "aud": ADMISSION_AUDIENCE,
        "iat": iat,
        "nbf": iat,
        "exp": iat + args.lifetime_s,
        "jti": secrets.token_urlsafe(16),
        "run": args.run,
        "round": args.round,
        "scenario": args.scenario,
        "kind": args.kind,
        "max_call_s": args.max_call_s,
    }
    token = sign_admission(claims, key)
    try:
        verify_admission(token, key, now=iat, campaign=CAMPAIGN_DEFAULT)
    except AdmissionInvalid as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    try:
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        print("refused: out", file=sys.stderr)
        return 2
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    print(
        json.dumps(
            {
                "admitted": args.scenario,
                "kind": args.kind,
                "round": args.round,
                "expires_in_s": args.lifetime_s,
            }
        )
    )
    return 0


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="receptionist.guest_ledger")
    sub = parser.add_subparsers(dest="command", required=True)
    admit = sub.add_parser("admit")
    admit.add_argument("--key-file", required=True)
    admit.add_argument("--run", required=True)
    admit.add_argument("--round", type=int, required=True)
    admit.add_argument("--scenario", required=True)
    admit.add_argument("--kind", required=True)
    admit.add_argument("--max-call-s", type=int, required=True)
    admit.add_argument("--out", required=True)
    admit.add_argument("--lifetime-s", type=int, default=ADMISSION_MAX_LIFETIME_S)
    status = sub.add_parser("status")
    status.add_argument("--db", required=True)
    status.add_argument("--campaign", default=CAMPAIGN_DEFAULT)
    recon = sub.add_parser("reconcile")
    recon.add_argument("--db", required=True)
    recon.add_argument("--reservation")
    recon.add_argument("--minutes", type=int)
    recon.add_argument("--cost-micros", type=int)
    args = parser.parse_args(argv)

    if args.command == "admit":
        if not ADMISSION_MAX_CALL_S_MIN <= args.max_call_s <= ADMISSION_MAX_CALL_S_MAX:
            print("refused: max_call_s", file=sys.stderr)
            return 2
        return _admit(args)

    ledger = Ledger(args.db)
    ledger.init()
    if args.command == "status":
        print(json.dumps(ledger.status(args.campaign), indent=2))
        return 0
    if args.reservation:
        if args.minutes is None or args.cost_micros is None:
            print("refused: --minutes and --cost-micros are required", file=sys.stderr)
            return 2
        done = ledger.settle_ambiguous(
            args.reservation, minutes=args.minutes, cost_micros=args.cost_micros, now=ledger.now()
        )
        print(json.dumps({"cleared": done}))
        return 0 if done else 1
    print(json.dumps(ledger.reconcile(now=ledger.now(), startup=False)))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
