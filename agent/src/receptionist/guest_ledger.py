"""The durable reservation ledger for guest calls (S1-3, PACKET W3 and addendum A-1).

A campaign admission is reserved conservatively BEFORE a usable token is returned, and the
reservation is claimed (CLAIMED) in the same serialised transaction that lets the worker accept the
job. Every state change happens inside ``BEGIN IMMEDIATE`` on a fresh connection (WAL,
``synchronous=FULL``), so two processes or threads cannot both pass a cap check. Money is integer
micro-dollars; no float is stored or compared.

States: RESERVED (token may be used, nothing billed) -> CLAIMED (job accepted, billable) -> ENDED
(settled with measured minutes and cost). RESERVED past its claim deadline -> RELEASED (never
claimed, so provably unbilled). CLAIMED, or RESERVED inside its window, at worker start -> ORPHANED
(charged the full reservation, campaign halted until an operator settles it). Rows are never
deleted.

Command line (no secret is ever printed):

    python -m receptionist.guest_ledger admit --db PATH --run RUN \
        --scenario AH-01 --out FILE [--ttl-s N]
    python -m receptionist.guest_ledger status  --db PATH
    python -m receptionist.guest_ledger reconcile --db PATH
    python -m receptionist.guest_ledger reconcile --db PATH \
        --reservation ID --minutes M --cost-micros C
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from receptionist.guest_contract import (
    AGENT_NAME,
    AUDIO_MICROS_PER_MIN,
    CAMPAIGN_DEFAULT,
    CAMPAIGN_HARD_CAP_MICROS,
    CAMPAIGN_MAX_CALLS,
    CAMPAIGN_MAX_CALLS_PER_RUN,
    CAMPAIGN_MAX_MINUTES,
    CAMPAIGN_STOP_REPORT_MICROS,
    CLAIM_GRACE_S,
    CONTEXT_MICROS_PER_TOKEN,
    CONTEXT_TRIGGER_TOKENS,
    IDENTITY_PREFIX,
    MAX_TURNS_CAP,
    MAX_TURNS_PER_MINUTE,
    ROOM_PREFIX,
    SCENARIO_CAP_MINUTES,
    TEXT_OUT_MICROS_PER_TURN,
    TOKEN_TTL_S,
    WREN_RESERVE_MICROS,
)
from receptionist.ids import new_ulid

RESERVED: Final = "RESERVED"
CLAIMED: Final = "CLAIMED"
ENDED: Final = "ENDED"
RELEASED: Final = "RELEASED"
ORPHANED: Final = "ORPHANED"
ACTIVE_STATES: Final = (RESERVED, CLAIMED)
COUNTED_STATES: Final = (RESERVED, CLAIMED, ENDED, ORPHANED)

ADMISSION_TTL_S: Final = 3600

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS campaign (
    name TEXT PRIMARY KEY,
    hard_cap_micros INTEGER NOT NULL,
    stop_report_micros INTEGER NOT NULL,
    max_minutes INTEGER NOT NULL,
    max_calls INTEGER NOT NULL,
    max_calls_per_run INTEGER NOT NULL,
    halted INTEGER NOT NULL DEFAULT 0,
    halt_reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS admission (
    secret_hash TEXT PRIMARY KEY,
    campaign TEXT NOT NULL,
    run TEXT NOT NULL,
    scenario TEXT NOT NULL,
    expires_at REAL NOT NULL,
    consumed_at REAL
);
CREATE TABLE IF NOT EXISTS reservation (
    id TEXT PRIMARY KEY,
    campaign TEXT NOT NULL,
    run TEXT NOT NULL,
    scenario TEXT NOT NULL,
    state TEXT NOT NULL,
    room TEXT NOT NULL,
    identity TEXT NOT NULL,
    reserved_minutes INTEGER NOT NULL,
    reserved_cost_micros INTEGER NOT NULL,
    claim_deadline REAL NOT NULL,
    created_at REAL NOT NULL,
    job_id TEXT,
    claimed_at REAL,
    ended_at REAL,
    actual_minutes INTEGER,
    actual_cost_micros INTEGER
);
CREATE INDEX IF NOT EXISTS reservation_by_campaign ON reservation (campaign, state);
"""


class Refused(Exception):
    """A reservation, claim or admission was refused. The message is a reason code."""


@dataclass(frozen=True)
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


@dataclass(frozen=True)
class CallView:
    """What the call binder reads from a reservation (S1-4b). The repr names the state and the cap
    only: never the identity or the room."""

    room: str
    identity: str
    reserved_minutes: int
    created_at: float
    state: str

    def __repr__(self) -> str:  # never the identity or the room
        return f"CallView(state={self.state}, minutes={self.reserved_minutes})"


def secret_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def max_model_turns(minutes: int) -> int:
    """max_model_turns of call-token-api.md section 6: min(40, ceil(4 x minutes))."""
    return min(MAX_TURNS_CAP, MAX_TURNS_PER_MINUTE * minutes)


def scenario_cost_micros(minutes: int) -> int:
    """The conservative worst case reserved before any token exists (call-token-api.md section 6,
    addendum A-1): audio for the whole cap, re-billed context, text output and the Wren chat."""
    turns = max_model_turns(minutes)
    audio = minutes * AUDIO_MICROS_PER_MIN
    context = turns * CONTEXT_TRIGGER_TOKENS * CONTEXT_MICROS_PER_TOKEN
    text_out = turns * TEXT_OUT_MICROS_PER_TURN
    return audio + context + text_out + WREN_RESERVE_MICROS


def settled_charge(elapsed_s: float, reserved_cost_micros: int) -> tuple[int, int]:
    """Actual minutes (elapsed time rounded up, for the minutes cap) and the settled cost. Until the
    measured usage aggregate is wired in (call-token-api.md section 6, A-2), the cost is the full
    reserved amount: the worst case includes re-billed context and text output that elapsed time
    does not measure, so a shorter estimate would understate spend (contract section 6)."""
    minutes = math.ceil(max(0.0, elapsed_s) / 60)
    return minutes, reserved_cost_micros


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
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=10000")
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
        conn = self._connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    def now(self) -> float:
        return self._clock()

    # --- campaign and admissions (operator side) ---------------------------------------------

    @staticmethod
    def _ensure_campaign(conn: sqlite3.Connection, name: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO campaign (name, hard_cap_micros, stop_report_micros,"
            " max_minutes,"
            " max_calls, max_calls_per_run) VALUES (?, ?, ?, ?, ?, ?)",
            (
                name,
                CAMPAIGN_HARD_CAP_MICROS,
                CAMPAIGN_STOP_REPORT_MICROS,
                CAMPAIGN_MAX_MINUTES,
                CAMPAIGN_MAX_CALLS,
                CAMPAIGN_MAX_CALLS_PER_RUN,
            ),
        )

    def ensure_campaign(self, name: str) -> None:
        with self._tx() as conn:
            self._ensure_campaign(conn, name)

    def admit(
        self, *, campaign: str, run: str, scenario: str, out: Path, ttl_s: float = ADMISSION_TTL_S
    ) -> dict[str, Any]:
        """Create one admission and write its secret to ``out`` (new file, mode 600). The secret is
        returned to no caller and printed nowhere; only its hash is stored."""
        if scenario not in SCENARIO_CAP_MINUTES:
            raise ValueError("scenario is not in the campaign table")
        secret = secrets.token_urlsafe(32)
        now = self.now()
        with self._tx() as conn:
            self._ensure_campaign(conn, campaign)
            conn.execute(
                "INSERT INTO admission (secret_hash, campaign, run, scenario, expires_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (secret_hash(secret), campaign, run, scenario, now + ttl_s),
            )
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(out, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(secret + "\n")
        return {"admitted": scenario, "run": run, "expires_in_s": int(ttl_s)}

    # --- the reservation path (before a token exists) ----------------------------------------

    def reserve(
        self,
        admission_secret: str,
        *,
        campaign: str,
        max_concurrent: int,
        now: float,
        new_id: Callable[[], str] = new_ulid,
        new_identity_id: Callable[[], str] = new_ulid,
    ) -> Reservation:
        """Reserve one call. Every check and the insert share one transaction: a refusal rolls
        back everything, so a refused request reserves nothing and consumes no admission."""
        digest = secret_hash(admission_secret)
        with self._tx() as conn:
            camp = conn.execute("SELECT * FROM campaign WHERE name = ?", (campaign,)).fetchone()
            if camp is None or camp["halted"]:
                raise Refused("campaign_halted")
            if conn.execute(
                "SELECT 1 FROM reservation WHERE campaign = ? AND state = ? LIMIT 1",
                (campaign, ORPHANED),
            ).fetchone():
                raise Refused("orphan_pending")
            adm = conn.execute(
                "SELECT * FROM admission WHERE secret_hash = ?", (digest,)
            ).fetchone()
            if adm is None or not hmac.compare_digest(adm["secret_hash"], digest):
                raise Refused("admission")
            if adm["campaign"] != campaign:
                raise Refused("admission")
            if adm["consumed_at"] is not None:
                raise Refused("admission_used")
            if now >= adm["expires_at"]:
                raise Refused("admission")
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM reservation WHERE campaign = ? AND state IN (?, ?)",
                (campaign, *ACTIVE_STATES),
            ).fetchone()["n"]
            if active >= max_concurrent:
                raise Refused("concurrency")

            minutes = SCENARIO_CAP_MINUTES[adm["scenario"]]
            cost = scenario_cost_micros(minutes)
            calls = 0
            used_minutes = 0
            used_cost = 0
            for row in conn.execute(
                "SELECT run, state, reserved_minutes, reserved_cost_micros, actual_minutes,"
                " actual_cost_micros FROM reservation WHERE campaign = ? AND state != ?",
                (campaign, RELEASED),
            ):
                calls += 1
                if row["state"] == ENDED:
                    used_minutes += row["actual_minutes"]
                    used_cost += row["actual_cost_micros"]
                else:
                    used_minutes += row["reserved_minutes"]
                    used_cost += row["reserved_cost_micros"]
            run_calls = conn.execute(
                "SELECT COUNT(*) AS n FROM reservation WHERE campaign = ? AND run = ?"
                " AND state != ?",
                (campaign, adm["run"], RELEASED),
            ).fetchone()["n"]

            if calls + 1 > camp["max_calls"]:
                raise Refused("cap_calls")
            if run_calls + 1 > camp["max_calls_per_run"]:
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

            conn.execute(
                "UPDATE admission SET consumed_at = ? WHERE secret_hash = ?", (now, digest)
            )
            reservation_id = new_id()
            room = ROOM_PREFIX + reservation_id
            # a second, independent ULID (tokens.md section 1)
            identity = IDENTITY_PREFIX + new_identity_id()
            deadline = now + TOKEN_TTL_S + CLAIM_GRACE_S
            conn.execute(
                "INSERT INTO reservation (id, campaign, run, scenario, state, room, identity,"
                " reserved_minutes, reserved_cost_micros, claim_deadline, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    reservation_id,
                    campaign,
                    adm["run"],
                    adm["scenario"],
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
            run=adm["run"],
            scenario=adm["scenario"],
            room=room,
            identity=identity,
            reserved_minutes=minutes,
            reserved_cost_micros=cost,
            claim_deadline=deadline,
        )

    def release(self, reservation_id: str) -> bool:
        """A reservation whose token could not be minted: RESERVED -> RELEASED (never billed)."""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE reservation SET state = ? WHERE id = ? AND state = ?",
                (RELEASED, reservation_id, RESERVED),
            )
            return cur.rowcount == 1

    # --- the admission hook (job accepted by the worker) -------------------------------------

    def claim(
        self, reservation_id: str, *, room: str, agent_name: str, job_id: str, now: float
    ) -> bool:
        """RESERVED -> CLAIMED, in one transaction, only when the room and agent match, the claim
        deadline has not passed and the campaign has no orphan. The caller accepts the job only on
        ``True``; the claim is committed first, so a rejected job is never billed."""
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
                (row["campaign"], ORPHANED),
            ).fetchone():
                return False
            conn.execute(
                "UPDATE reservation SET state = ?, job_id = ?, claimed_at = ? WHERE id = ?",
                (CLAIMED, job_id, now, reservation_id),
            )
        return True

    def finalize(self, reservation_id: str, *, now: float) -> bool:
        """CLAIMED -> ENDED with the measured minutes and cost. Idempotent: an ENDED row stays as it
        is and reports ``True``. Returns ``False`` for any other state (nothing is changed)."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT state, claimed_at, reserved_cost_micros FROM reservation WHERE id = ?",
                (reservation_id,),
            ).fetchone()
            if row is None:
                return False
            if row["state"] == ENDED:
                return True
            if row["state"] != CLAIMED or row["claimed_at"] is None:
                return False
            minutes, cost = settled_charge(now - row["claimed_at"], row["reserved_cost_micros"])
            conn.execute(
                "UPDATE reservation SET state = ?, ended_at = ?, actual_minutes = ?,"
                " actual_cost_micros = ? WHERE id = ?",
                (ENDED, now, minutes, cost, reservation_id),
            )
        return True

    def reservation_minutes(self, reservation_id: str) -> int | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT reserved_minutes FROM reservation WHERE id = ?", (reservation_id,)
            ).fetchone()
        return None if row is None else int(row["reserved_minutes"])

    def call_view(self, reservation_id: str) -> CallView | None:
        """The reservation's room, guest identity, cap and mint time; ``None`` when unknown. Read
        only: nothing is written."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT room, identity, reserved_minutes, created_at, state FROM reservation"
                " WHERE id = ?",
                (reservation_id,),
            ).fetchone()
        if row is None:
            return None
        return CallView(
            room=str(row["room"]),
            identity=str(row["identity"]),
            reserved_minutes=int(row["reserved_minutes"]),
            created_at=float(row["created_at"]),
            state=str(row["state"]),
        )

    # --- reconciliation -----------------------------------------------------------------------

    def reconcile(self, *, now: float, startup: bool) -> dict[str, int]:
        """RESERVED past its claim deadline -> RELEASED (unbilled: the claim commits before
        accept and is refused after the deadline, in the same serialised transaction). At worker
        start every CLAIMED row, and every RESERVED row still inside its window (a token may have
        reached a room the worker can no longer see), is ORPHANED and its campaign is halted until
        an operator settles it (call-token-api.md section 6: fail closed)."""
        counts = {"released": 0, "orphaned": 0}
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE reservation SET state = ? WHERE state = ? AND claim_deadline < ?",
                (RELEASED, RESERVED, now),
            )
            counts["released"] = cur.rowcount
            if startup:
                orphans = conn.execute(
                    "SELECT DISTINCT campaign FROM reservation WHERE state IN (?, ?)",
                    (CLAIMED, RESERVED),
                ).fetchall()
                counts["orphaned"] = conn.execute(
                    "UPDATE reservation SET state = ? WHERE state IN (?, ?)",
                    (ORPHANED, CLAIMED, RESERVED),
                ).rowcount
                for row in orphans:
                    conn.execute(
                        "UPDATE campaign SET halted = 1, halt_reason = 'orphaned' WHERE name = ?",
                        (row["campaign"],),
                    )
        return counts

    def clear_orphan(
        self, reservation_id: str, *, minutes: int, cost_micros: int, now: float
    ) -> bool:
        """An operator settles an ORPHANED row with the figures from the provider's records. The
        campaign is unhalted only when no orphan is left."""
        if minutes < 0 or cost_micros < 0:
            raise ValueError("minutes and cost must not be negative")
        with self._tx() as conn:
            row = conn.execute(
                "SELECT campaign, state FROM reservation WHERE id = ?", (reservation_id,)
            ).fetchone()
            if row is None or row["state"] != ORPHANED:
                return False
            conn.execute(
                "UPDATE reservation SET state = ?, ended_at = ?, actual_minutes = ?,"
                " actual_cost_micros = ? WHERE id = ?",
                (ENDED, now, minutes, cost_micros, reservation_id),
            )
            left = conn.execute(
                "SELECT COUNT(*) AS n FROM reservation WHERE campaign = ? AND state = ?",
                (row["campaign"], ORPHANED),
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
                " COALESCE(SUM(CASE WHEN state = 'ENDED' THEN actual_minutes"
                " ELSE reserved_minutes END), 0) AS m,"
                " COALESCE(SUM(CASE WHEN state = 'ENDED' THEN actual_cost_micros"
                " ELSE reserved_cost_micros END), 0) AS c"
                " FROM reservation WHERE campaign = ? AND state != 'RELEASED'",
                (campaign,),
            ).fetchone()
        return {
            "campaign": campaign,
            "present": True,
            "halted": bool(camp["halted"]),
            "halt_reason": camp["halt_reason"],
            "states": counts,
            "minutes_committed_or_reserved": int(used["m"]),
            "cost_micros_committed_or_reserved": int(used["c"]),
            "hard_cap_micros": camp["hard_cap_micros"],
            "stop_report_micros": camp["stop_report_micros"],
        }


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="receptionist.guest_ledger")
    sub = parser.add_subparsers(dest="command", required=True)
    admit = sub.add_parser("admit")
    admit.add_argument("--db", required=True)
    admit.add_argument("--campaign", default=CAMPAIGN_DEFAULT)
    admit.add_argument("--run", required=True)
    admit.add_argument("--scenario", required=True)
    admit.add_argument("--out", required=True)
    admit.add_argument("--ttl-s", type=float, default=ADMISSION_TTL_S)
    status = sub.add_parser("status")
    status.add_argument("--db", required=True)
    status.add_argument("--campaign", default=CAMPAIGN_DEFAULT)
    recon = sub.add_parser("reconcile")
    recon.add_argument("--db", required=True)
    recon.add_argument("--reservation")
    recon.add_argument("--minutes", type=int)
    recon.add_argument("--cost-micros", type=int)
    args = parser.parse_args(argv)

    ledger = Ledger(args.db)
    ledger.init()
    if args.command == "admit":
        try:
            result = ledger.admit(
                campaign=args.campaign,
                run=args.run,
                scenario=args.scenario,
                out=Path(args.out),
                ttl_s=args.ttl_s,
            )
        except (ValueError, FileExistsError) as exc:
            print(f"refused: {type(exc).__name__}", file=sys.stderr)
            return 2
        print(json.dumps(result))
        return 0
    if args.command == "status":
        print(json.dumps(ledger.status(args.campaign), indent=2))
        return 0
    if args.reservation:
        if args.minutes is None or args.cost_micros is None:
            print("refused: --minutes and --cost-micros are required", file=sys.stderr)
            return 2
        done = ledger.clear_orphan(
            args.reservation, minutes=args.minutes, cost_micros=args.cost_micros, now=ledger.now()
        )
        print(json.dumps({"cleared": done}))
        return 0 if done else 1
    print(json.dumps(ledger.reconcile(now=ledger.now(), startup=False)))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
