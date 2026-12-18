"""DSS history seed for Preview (S3-15, owner ruling O8).

The AI Staffing Suggestion report is native. On Preview it says "insufficient data" because there
is no AI Session history, and 32 calls cannot satisfy MIN_COMPARABLE_DAYS. This script adds only
synthetic history: a fixed set of 790 AI Session rows (782 completed, 8 unended) over the four
complete Monday-start weeks before --anchor-date.

- Preview only: the site config must set ai_call_center_environment = preview. Every subcommand
  checks it before it reads session data, dry run included. The check is the frappe-local site,
  not the argument.
- Dry run is the default. seed --apply needs --confirm-site and a fresh backup marker (at most
  6 hours old). A successful apply commits once; a failure rolls back.
- Tag and prefix: every seed row carries the tag acc-dss-history-seed and the external reference
  prefix acc-dss-seed-. Only AI Session and Tag Link rows are written. No call log, operation or
  action-log rows are created (events.md section 5).
- Subcommands: seed (create the rows); verify (read only: the native report equals the fixture
  arithmetic, and an optional KPI range does not overlap the seed window); remove (delete exactly
  the seed's own rows, and fail closed on anything else).
- Output holds codes, counts, check names and the window dates only. It never prints row names,
  refs, config values or marker contents.
- FrappeBackend has not been verified against a live site. The first Preview run verifies it.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import importlib
import json
import math
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

SCHEMA = "acc-dss-history-seed/1"
DOCTYPE = "AI Session"
SEED_TAG = "acc-dss-history-seed"  # the one Tag Link tag on every seed row
REF_PREFIX = "acc-dss-seed-"  # external_session_ref and correlation_id prefix
SEED_SERVICE_USER = "dss-history-seed@example.test"
SEED_CHANNEL = "voice"
PREVIEW_MARKER_KEY = "ai_call_center_environment"  # site config key; must equal the value below
PREVIEW_MARKER_VALUE = "preview"
HISTORY_WEEKS = 4  # mirrors ai_call_center.mis; test_mis pins the same table
MIN_COMPARABLE_DAYS = 2  # mirrors ai_call_center.mis; test_mis pins the same table
DEFAULT_SHIFT_MINUTES = 480  # mirrors ai_call_center.mis; test_mis pins the same table
DEFAULT_TARGET_UTILIZATION = 0.75  # mirrors ai_call_center.mis; test_mis pins the same table
KNOWN_FINAL_OUTCOMES = ("resolved_by_ai", "escalated", "unresolved", "abandoned")  # mirrors mis
ESCALATED = "escalated"
JAMAICA_OFFSET = dt.timedelta(hours=-5)  # America/Jamaica has no DST; no tz database needed
DAY_START_LOCAL = dt.time(8, 0)  # completed session i starts 08:00 + 5*i min local
STEP_MINUTES = 5
UNENDED_START_LOCAL = dt.time(18, 0)  # unended session j starts 18:00 + j min local
BACKUP_MAX_AGE_H = 6  # same as S3-6
SITE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,139}$")
REF_RE = re.compile(r"^acc-dss-seed-(\d{8})-(\d{4})$")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
DELETE_CHUNK = 200
EXIT_OK, EXIT_FAIL, EXIT_USAGE = 0, 1, 2
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
EXPECTED_ROW_COUNT = 790
EXPECTED_COMPLETED = 782
EXPECTED_PEAK_STAFF = 2
NUMERIC_KEYS = (
    "comparable_days",
    "days_with_data",
    "sample_sessions",
    "expected_interactions",
    "mean_handling_minutes",
    "human_fraction",
    "workload_minutes",
    "suggested_staff",
)


# --- fixture ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class DayPattern:
    weekday: int  # 0 = Monday .. 6 = Sunday
    weeks: tuple[int, ...]  # window weeks (0..3) that have data for this weekday
    sessions: int  # completed sessions per data day
    minutes: tuple[int, ...]  # handling-minute cycle: session i uses minutes[i % len]
    outcomes: tuple[str | None, ...]  # outcome cycle: session i uses outcomes[i % len]
    unended: int = 0  # extra sessions per data day with no ended_at


PATTERNS: tuple[DayPattern, ...] = (
    DayPattern(0, (0, 1, 2, 3), 36, (20,), ("escalated", "resolved_by_ai"), unended=2),
    DayPattern(
        1,
        (0, 1, 2, 3),
        40,
        (10, 20),
        ("resolved_by_ai", "escalated", "escalated", "escalated"),
    ),
    DayPattern(
        2,
        (0, 2),
        24,
        (30,),
        ("escalated", "escalated", "resolved_by_ai", "unresolved"),
    ),
    DayPattern(3, (1,), 30, (10,), ("escalated",)),
    DayPattern(
        4,
        (0, 1, 2, 3),
        90,
        (12,),
        (
            "escalated",
            "escalated",
            "escalated",
            "escalated",
            "resolved_by_ai",
            "resolved_by_ai",
            "resolved_by_ai",
            "abandoned",
            None,
        ),
    ),
    DayPattern(5, (0, 1, 2, 3), 10, (5,), (None,)),
    DayPattern(6, (), 0, (1,), (None,)),
)


@dataclass(frozen=True)
class SeedRow:
    ref: str  # f"{REF_PREFIX}{anchor:%Y%m%d}-{index:04d}", index 0.. in generation order
    started_at: dt.datetime  # naive UTC
    ended_at: dt.datetime | None
    outcome: str | None
    state: str  # "ended" when ended_at is set, else "anonymous"


def window_for(anchor: dt.date) -> tuple[dt.date, dt.date]:
    """Same as mis.history_window: end = anchor's Monday, start = end - 4 weeks, [start, end)."""
    end = anchor - dt.timedelta(days=anchor.weekday())
    return end - dt.timedelta(weeks=HISTORY_WEEKS), end


def local_to_utc_naive(day: dt.date, local: dt.time, plus_minutes: int) -> dt.datetime:
    """A Jamaica-local wall time plus minutes, as a naive UTC datetime (Jamaica is UTC-5)."""
    return dt.datetime.combine(day, local) + dt.timedelta(minutes=plus_minutes) - JAMAICA_OFFSET


def ref_for(anchor: dt.date, index: int) -> str:
    return f"{REF_PREFIX}{anchor:%Y%m%d}-{index:04d}"


def generate_rows(anchor: dt.date) -> list[SeedRow]:
    """The fixed seed rows for ``anchor``: pattern table order, then window week, then session."""
    start, _end = window_for(anchor)
    rows: list[SeedRow] = []
    for pattern in PATTERNS:
        for week in pattern.weeks:
            day = start + dt.timedelta(days=7 * week + pattern.weekday)
            for i in range(pattern.sessions):
                started = local_to_utc_naive(day, DAY_START_LOCAL, STEP_MINUTES * i)
                minutes = pattern.minutes[i % len(pattern.minutes)]
                outcome = pattern.outcomes[i % len(pattern.outcomes)]
                rows.append(
                    SeedRow(
                        ref=ref_for(anchor, len(rows)),
                        started_at=started,
                        ended_at=started + dt.timedelta(minutes=minutes),
                        outcome=outcome,
                        state="ended",
                    )
                )
            for j in range(pattern.unended):
                started = local_to_utc_naive(day, UNENDED_START_LOCAL, j)
                rows.append(
                    SeedRow(
                        ref=ref_for(anchor, len(rows)),
                        started_at=started,
                        ended_at=None,
                        outcome=None,
                        state="anonymous",
                    )
                )
    return rows


def _staff(
    expected: float,
    mean: float,
    fraction: float,
    shift_minutes: int,
    target_utilization: float,
) -> tuple[float, int]:
    """Document 13 formula, as mis.suggested_staff: (workload, ceil(workload / capacity))."""
    workload = expected * mean * fraction
    return workload, math.ceil(round(workload / (shift_minutes * target_utilization), 9))


def _expected_one(
    pattern: DayPattern, shift_minutes: int, target_utilization: float
) -> dict[str, Any]:
    days_with_data = len(pattern.weeks) if pattern.sessions > 0 else 0
    sample = len(pattern.weeks) * pattern.sessions
    row: dict[str, Any] = {
        "weekday": WEEKDAYS[pattern.weekday],
        "comparable_days": HISTORY_WEEKS,
        "days_with_data": days_with_data,
        "sample_sessions": sample,
        "expected_interactions": None,
        "mean_handling_minutes": None,
        "human_fraction": None,
        "workload_minutes": None,
        "suggested_staff": None,
        "note_kind": "",
    }
    if days_with_data < MIN_COMPARABLE_DAYS:
        row["note_kind"] = "insufficient_days"
        return row
    cycle = [pattern.outcomes[i % len(pattern.outcomes)] for i in range(pattern.sessions)]
    known = [o for o in cycle if o in KNOWN_FINAL_OUTCOMES]
    if not known:
        row["note_kind"] = "no_known_outcome"
        return row
    minutes = [pattern.minutes[i % len(pattern.minutes)] for i in range(pattern.sessions)]
    expected = sample / HISTORY_WEEKS
    mean = sum(minutes) / pattern.sessions
    fraction = sum(1 for o in known if o == ESCALATED) / len(known)
    workload, staff = _staff(expected, mean, fraction, shift_minutes, target_utilization)
    row.update(
        {
            "expected_interactions": round(expected, 2),
            "mean_handling_minutes": round(mean, 2),
            "human_fraction": round(fraction, 4),
            "workload_minutes": round(workload, 2),
            "suggested_staff": staff,
            "note_kind": "ok",
        }
    )
    return row


def expected_rows(
    patterns: Sequence[DayPattern] = PATTERNS,
    shift_minutes: int = DEFAULT_SHIFT_MINUTES,
    target_utilization: float = DEFAULT_TARGET_UTILIZATION,
) -> list[dict[str, Any]]:
    """The staffing table computed from the patterns alone (never from generated rows)."""
    return [_expected_one(p, shift_minutes, target_utilization) for p in patterns]


# Hand-checkable: capacity per person = 480 x 0.75 = 360 minutes.
EXPECTED_DEFAULT: tuple[tuple[Any, ...], ...] = (
    ("Monday", 4, 4, 144, 36.0, 20.0, 0.5, 360.0, 1, "ok"),  # 36*20*0.5 = 360 -> exactly 1
    ("Tuesday", 4, 4, 160, 40.0, 15.0, 0.75, 450.0, 2, "ok"),  # 450/360 = 1.25 -> 2
    ("Wednesday", 4, 2, 48, 12.0, 30.0, 0.5, 180.0, 1, "ok"),  # 48/4 = 12; 180/360 -> 1
    ("Thursday", 4, 1, 30, None, None, None, None, None, "insufficient_days"),
    ("Friday", 4, 4, 360, 90.0, 12.0, 0.5, 540.0, 2, "ok"),  # 40 of 80 known; 540/360 -> 2
    ("Saturday", 4, 4, 40, None, None, None, None, None, "no_known_outcome"),
    ("Sunday", 4, 0, 0, None, None, None, None, None, "insufficient_days"),
)


# --- offline replica of the bucketing (test aid; mirrors mis.staffing_rows) -------------------


def report_date(started_at_utc_naive: dt.datetime) -> dt.date:
    """Calendar date in America/Jamaica of a naive UTC datetime (mirrors mis.to_report_date)."""
    return (started_at_utc_naive + JAMAICA_OFFSET).date()


def staffing_from_rows(
    rows: Sequence[Mapping[str, Any]],
    window: tuple[dt.date, dt.date],
    shift_minutes: int = DEFAULT_SHIFT_MINUTES,
    target_utilization: float = DEFAULT_TARGET_UTILIZATION,
) -> list[dict[str, Any]]:
    """Same algorithm as mis.staffing_rows, over plain mappings. Output uses note_kind."""
    start, end = window
    days_by_weekday: dict[int, list[dt.date]] = {i: [] for i in range(7)}
    day = start
    while day < end:
        days_by_weekday[day.weekday()].append(day)
        day += dt.timedelta(days=1)

    by_day: dict[dt.date, list[Mapping[str, Any]]] = {}
    for row in rows:
        if row.get("started_at") is None or row.get("ended_at") is None:
            continue
        if row["ended_at"] <= row["started_at"]:
            continue
        by_day.setdefault(report_date(row["started_at"]), []).append(row)

    out: list[dict[str, Any]] = []
    for weekday in range(7):
        days = days_by_weekday[weekday]
        day_sessions = [s for d in days for s in by_day.get(d, [])]
        days_with_data = sum(1 for d in days if by_day.get(d))
        known = [s for s in day_sessions if s.get("outcome") in KNOWN_FINAL_OUTCOMES]
        result: dict[str, Any] = {
            "weekday": WEEKDAYS[weekday],
            "comparable_days": len(days),
            "days_with_data": days_with_data,
            "sample_sessions": len(day_sessions),
            "expected_interactions": None,
            "mean_handling_minutes": None,
            "human_fraction": None,
            "workload_minutes": None,
            "suggested_staff": None,
            "note_kind": "",
        }
        if days_with_data < MIN_COMPARABLE_DAYS:
            result["note_kind"] = "insufficient_days"
        elif not known:
            result["note_kind"] = "no_known_outcome"
        else:
            expected = len(day_sessions) / len(days)
            mean = sum(_minutes(s) for s in day_sessions) / len(day_sessions)
            fraction = sum(1 for s in known if s.get("outcome") == ESCALATED) / len(known)
            workload, staff = _staff(expected, mean, fraction, shift_minutes, target_utilization)
            result.update(
                {
                    "expected_interactions": round(expected, 2),
                    "mean_handling_minutes": round(mean, 2),
                    "human_fraction": round(fraction, 4),
                    "workload_minutes": round(workload, 2),
                    "suggested_staff": staff,
                    "note_kind": "ok",
                }
            )
        out.append(result)
    return out


def _minutes(row: Mapping[str, Any]) -> float:
    return float((row["ended_at"] - row["started_at"]).total_seconds()) / 60.0


# --- row comparison ---------------------------------------------------------------------------


def note_kind_of(note: str) -> str:
    """Map a mis note string onto the note_kind labels used by the fixture."""
    if note == "":
        return "ok"
    if "fewer than" in note:
        return "insufficient_days"
    if "known final outcome" in note:
        return "no_known_outcome"
    return "other"


def compare_rows(
    actual: Sequence[Mapping[str, Any]], expected: Sequence[Mapping[str, Any]]
) -> list[str]:
    """Sorted mismatch labels such as "Friday.human_fraction"; an empty list means equal."""
    if len(actual) != len(expected):
        return ["row_count"]
    mismatches: list[str] = []
    for got, want in zip(actual, expected, strict=True):
        label = str(want["weekday"])
        for key in NUMERIC_KEYS:
            if got.get(key) != want.get(key):
                mismatches.append(f"{label}.{key}")
        kind = got["note_kind"] if "note_kind" in got else note_kind_of(str(got.get("note", "")))
        if kind != want["note_kind"]:
            mismatches.append(f"{label}.note_kind")
    return sorted(mismatches)


# --- guards -----------------------------------------------------------------------------------


class SeedRefused(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check_site_arg(site: str) -> None:
    if not SITE_RE.fullmatch(site):
        raise SeedRefused("site_name")


def require_preview(backend: Backend, site: str) -> None:
    if backend.site_name() != site:
        raise SeedRefused("site_mismatch")
    if backend.site_config().get(PREVIEW_MARKER_KEY) != PREVIEW_MARKER_VALUE:
        raise SeedRefused("not_preview")


def check_confirm(site: str, confirm_site: str | None) -> None:
    if confirm_site != site:
        raise SeedRefused("confirm_site")


def check_marker(marker: object, site: str, now_utc: dt.datetime) -> str | None:
    """None when the backup marker is fresh for ``site``; otherwise the refusal code."""
    if marker is None:
        return "marker_missing"
    if not isinstance(marker, dict):
        return "marker_format"
    taken_text = marker.get("taken_at")
    if not isinstance(taken_text, str):
        return "marker_format"
    try:
        taken = dt.datetime.strptime(taken_text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
    except ValueError:
        return "marker_format"
    if marker.get("site") != site:
        return "marker_site"
    if taken > now_utc:
        return "marker_future"
    if now_utc - taken > dt.timedelta(hours=BACKUP_MAX_AGE_H):
        return "marker_stale"
    return None


def read_marker(path: str | None) -> object:
    """The parsed marker file (None when no path was given). Never echoes the file contents."""
    if path is None:
        return None
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SeedRefused("marker_missing") from None
    except OSError:
        raise SeedRefused("marker_format") from None
    try:
        data: object = json.loads(text)
    except ValueError:
        raise SeedRefused("marker_format") from None
    return data


def _parse_date(text: str, code: str) -> dt.date:
    if not DATE_RE.fullmatch(text):
        raise SeedRefused(code)
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise SeedRefused(code) from None


def parse_anchor(text: str) -> dt.date:
    return _parse_date(text, "anchor_format")


def check_window_past(window: tuple[dt.date, dt.date], today_local: dt.date) -> None:
    if window[1] > today_local:
        raise SeedRefused("window_not_past")


def kpi_overlap(window: tuple[dt.date, dt.date], kpi_from: dt.date, kpi_to: dt.date) -> bool:
    """True when the inclusive KPI range [kpi_from, kpi_to] touches the window [start, end)."""
    if kpi_from > kpi_to:
        raise SeedRefused("kpi_range")
    start, end = window
    return kpi_to >= start and kpi_from < end


def ref_anchor(ref: str | None) -> str | None:
    if ref is None:
        return None
    match = REF_RE.fullmatch(ref)
    return match.group(1) if match else None


def _utc_bounds(window: tuple[dt.date, dt.date]) -> tuple[dt.datetime, dt.datetime]:
    start, end = window
    midnight = dt.time(0, 0)
    return local_to_utc_naive(start, midnight, 0), local_to_utc_naive(end, midnight, 0)


# --- backend protocol -------------------------------------------------------------------------


class Backend(Protocol):
    def site_name(self) -> str: ...

    def site_config(self) -> Mapping[str, Any]: ...

    def seed_sessions(self) -> list[dict[str, Any]]:
        """Rows of DOCTYPE whose ref has REF_PREFIX or that carry SEED_TAG (with ``tagged``)."""
        ...

    def other_sessions_in(self, start_utc: dt.datetime, end_utc: dt.datetime) -> int: ...

    def insert_session(self, row: SeedRow) -> str: ...

    def tag_session(self, name: str) -> None: ...

    def delete_sessions(self, names: Sequence[str]) -> None: ...

    def report_rows(self, anchor: dt.date) -> list[dict[str, Any]]: ...

    def staffing_over(
        self, rows: Sequence[Mapping[str, Any]], window: tuple[dt.date, dt.date]
    ) -> list[dict[str, Any]]: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...


class InMemoryBackend:
    """Offline backend for the root tests. Writes are undone by rollback()."""

    def __init__(
        self,
        site: str,
        config: Mapping[str, Any],
        fail_insert_at: int | None = None,
    ) -> None:
        self.site = site
        self.config: dict[str, Any] = dict(config)
        self.sessions: dict[str, dict[str, Any]] = {}
        self.tags: dict[str, set[str]] = {}
        self.writes: list[tuple[str, str]] = []
        self.commits = 0
        self.rollbacks = 0
        self.fail_insert_at = fail_insert_at
        self._counter = 0
        self._inserts = 0
        self._snapshot: tuple[dict[str, dict[str, Any]], dict[str, set[str]]] | None = None

    def _touch(self) -> None:
        if self._snapshot is None:
            copied_tags = {name: set(tags) for name, tags in self.tags.items()}
            self._snapshot = (dict(self.sessions), copied_tags)

    def site_name(self) -> str:
        return self.site

    def site_config(self) -> Mapping[str, Any]:
        return dict(self.config)

    def seed_sessions(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name, row in self.sessions.items():
            ref = row.get("external_session_ref")
            tagged = SEED_TAG in self.tags.get(name, set())
            if not ((isinstance(ref, str) and ref.startswith(REF_PREFIX)) or tagged):
                continue
            out.append(
                {
                    "name": name,
                    "external_session_ref": ref,
                    "service_user": row.get("service_user"),
                    "started_at": row.get("started_at"),
                    "ended_at": row.get("ended_at"),
                    "outcome": row.get("outcome"),
                    "tagged": tagged,
                }
            )
        return out

    def other_sessions_in(self, start_utc: dt.datetime, end_utc: dt.datetime) -> int:
        count = 0
        for row in self.sessions.values():
            ref = row.get("external_session_ref")
            prefixed = isinstance(ref, str) and ref.startswith(REF_PREFIX)
            if start_utc <= row["started_at"] < end_utc and not prefixed:
                count += 1
        return count

    def insert_session(self, row: SeedRow) -> str:
        self._touch()
        self._inserts += 1
        if self.fail_insert_at is not None and self._inserts == self.fail_insert_at:
            raise RuntimeError("simulated insert failure")
        self._counter += 1
        name = f"mem-{self._counter:05d}"
        self.sessions[name] = {
            "external_session_ref": row.ref,
            "service_user": SEED_SERVICE_USER,
            "channel": SEED_CHANNEL,
            "state": row.state,
            "started_at": row.started_at,
            "ended_at": row.ended_at,
            "outcome": row.outcome,
        }
        self.writes.append((DOCTYPE, "insert"))
        return name

    def tag_session(self, name: str) -> None:
        self._touch()
        self.tags.setdefault(name, set()).add(SEED_TAG)
        self.writes.append(("Tag Link", "insert"))

    def delete_sessions(self, names: Sequence[str]) -> None:
        self._touch()
        for name in names:
            if self.sessions.pop(name, None) is not None:
                self.writes.append((DOCTYPE, "delete"))
            if self.tags.pop(name, None) is not None:
                self.writes.append(("Tag Link", "delete"))

    def add_session(
        self,
        name: str,
        ref: str | None,
        started_at: dt.datetime,
        ended_at: dt.datetime | None,
        outcome: str | None,
        tagged: bool = False,
        service_user: str | None = None,
    ) -> None:
        """Test helper: store a row directly, outside the transaction."""
        self.sessions[name] = {
            "external_session_ref": ref,
            "service_user": service_user,
            "started_at": started_at,
            "ended_at": ended_at,
            "outcome": outcome,
        }
        if tagged:
            self.tags.setdefault(name, set()).add(SEED_TAG)

    def _all_rows(self) -> list[dict[str, Any]]:
        return [
            {"started_at": r["started_at"], "ended_at": r["ended_at"], "outcome": r["outcome"]}
            for r in self.sessions.values()
        ]

    def report_rows(self, anchor: dt.date) -> list[dict[str, Any]]:
        return staffing_from_rows(self._all_rows(), window_for(anchor))

    def staffing_over(
        self, rows: Sequence[Mapping[str, Any]], window: tuple[dt.date, dt.date]
    ) -> list[dict[str, Any]]:
        return staffing_from_rows(rows, window)

    def commit(self) -> None:
        self._snapshot = None
        self.commits += 1

    def rollback(self) -> None:
        if self._snapshot is not None:
            self.sessions, self.tags = self._snapshot
            self._snapshot = None
        self.rollbacks += 1

    def close(self) -> None:
        return None


class FrappeBackend:  # pragma: no cover - needs a Frappe bench; exercised on Preview only
    def __init__(self, site: str) -> None:
        self.frappe: Any = importlib.import_module("frappe")
        self.frappe.init(site=site)
        self.frappe.connect()
        self.frappe.set_user("Administrator")
        self.frappe.flags.mute_emails = True
        if self.frappe.local.site != site:
            self.frappe.destroy()
            raise SeedRefused("site_mismatch")
        self.boundary: Any = importlib.import_module("ai_call_center.boundary")
        self.mis: Any = importlib.import_module("ai_call_center.mis")

    def site_name(self) -> str:
        return str(self.frappe.local.site)

    def site_config(self) -> Mapping[str, Any]:
        return dict(self.frappe.local.conf or {})

    def seed_sessions(self) -> list[dict[str, Any]]:
        fields = [
            "name",
            "external_session_ref",
            "service_user",
            "started_at",
            "ended_at",
            "outcome",
        ]
        found = self.frappe.get_all(
            DOCTYPE,
            filters={"external_session_ref": ["like", REF_PREFIX + "%"]},
            fields=fields,
            limit_page_length=0,
            ignore_permissions=True,
        )
        tagged_names = set(
            self.frappe.get_all(
                "Tag Link",
                filters={"document_type": DOCTYPE, "tag": SEED_TAG},
                pluck="document_name",
                limit_page_length=0,
                ignore_permissions=True,
            )
        )
        by_name: dict[str, dict[str, Any]] = {r["name"]: dict(r) for r in found}
        missing = sorted(tagged_names - set(by_name))
        if missing:
            extra = self.frappe.get_all(
                DOCTYPE,
                filters={"name": ["in", missing]},
                fields=fields,
                limit_page_length=0,
                ignore_permissions=True,
            )
            for r in extra:
                by_name[r["name"]] = dict(r)
        return [dict(row, tagged=row["name"] in tagged_names) for row in by_name.values()]

    def other_sessions_in(self, start_utc: dt.datetime, end_utc: dt.datetime) -> int:
        query = (
            "SELECT COUNT(*) FROM `tabAI Session` "
            "WHERE started_at >= %(s)s AND started_at < %(e)s "
            "AND (external_session_ref IS NULL OR external_session_ref NOT LIKE %(p)s)"
        )
        params = {"s": start_utc, "e": end_utc, "p": REF_PREFIX + "%"}
        rows = self.frappe.db.sql(query, params)
        return int(rows[0][0])

    def insert_session(self, row: SeedRow) -> str:
        with self.boundary.trusted_write():
            doc = self.frappe.get_doc(
                {
                    "doctype": DOCTYPE,
                    "service_user": SEED_SERVICE_USER,
                    "channel": SEED_CHANNEL,
                    "external_session_ref": row.ref,
                    "correlation_id": row.ref,
                    "state": row.state,
                }
            ).insert(ignore_permissions=True)
            self.frappe.db.set_value(
                DOCTYPE,
                doc.name,
                {"started_at": row.started_at, "ended_at": row.ended_at, "outcome": row.outcome},
                update_modified=False,
            )
        return str(doc.name)

    def tag_session(self, name: str) -> None:
        with self.boundary.trusted_write():
            tag_module = importlib.import_module("frappe.desk.doctype.tag.tag")
            tag_module.DocTags(DOCTYPE).add(name, SEED_TAG)

    def delete_sessions(self, names: Sequence[str]) -> None:
        ordered = list(names)
        with self.boundary.trusted_write():
            for begin in range(0, len(ordered), DELETE_CHUNK):
                chunk = ordered[begin : begin + DELETE_CHUNK]
                self.frappe.db.delete(
                    "Tag Link",
                    {"document_type": DOCTYPE, "document_name": ["in", chunk]},
                )
                self.frappe.db.delete(DOCTYPE, {"name": ["in", chunk]})

    def report_rows(self, anchor: dt.date) -> list[dict[str, Any]]:
        rows, _ctx = self.mis.staffing({"to_date": anchor.isoformat()})
        result: list[dict[str, Any]] = list(rows)
        return result

    def staffing_over(
        self, rows: Sequence[Mapping[str, Any]], window: tuple[dt.date, dt.date]
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = self.mis.staffing_rows(
            [dict(r) for r in rows], window, DEFAULT_SHIFT_MINUTES, DEFAULT_TARGET_UTILIZATION
        )
        return result

    def commit(self) -> None:
        self.frappe.db.commit()

    def rollback(self) -> None:
        self.frappe.db.rollback()

    def close(self) -> None:
        self.frappe.destroy()


# --- engine -----------------------------------------------------------------------------------


def _seed(backend: Backend, anchor: dt.date, today_local: dt.date, write: bool) -> dict[str, Any]:
    window = window_for(anchor)
    check_window_past(window, today_local)
    anchor_key = f"{anchor:%Y%m%d}"
    problems: set[str] = set()

    existing = backend.seed_sessions()
    for row in existing:
        ref_a = ref_anchor(row["external_session_ref"])
        if (ref_a is not None and ref_a != anchor_key) or (ref_a is None and row["tagged"]):
            problems.add("seed_present_other_anchor")
        if not row["tagged"] or row["service_user"] != SEED_SERVICE_USER or ref_a is None:
            problems.add("existing_row_not_seed")

    start_utc, end_utc = _utc_bounds(window)
    if backend.other_sessions_in(start_utc, end_utc) > 0:
        problems.add("window_not_empty")

    counts = {"create": 0, "existing": 0, "tagged_existing": 0}
    if not problems:
        existing_refs = {str(r["external_session_ref"]) for r in existing}
        for seed_row in generate_rows(anchor):
            if seed_row.ref in existing_refs:
                counts["existing"] += 1
                continue
            counts["create"] += 1
            if not write:
                continue
            try:
                name = backend.insert_session(seed_row)
                backend.tag_session(name)
            except Exception as exc:
                problems.add(f"insert_failed:{type(exc).__name__}")
                break

    if write and not problems:
        backend.commit()
    elif write:
        backend.rollback()

    start, end = window
    return {
        "schema": SCHEMA,
        "mode": "apply" if write else "plan",
        "ok": not problems,
        "window": [start.isoformat(), end.isoformat()],
        "counts": {**counts, "total_expected": EXPECTED_ROW_COUNT},
        "problems": sorted(problems),
        "expected_peak_staff": EXPECTED_PEAK_STAFF,
    }


def plan_seed(backend: Backend, anchor: dt.date, today_local: dt.date) -> dict[str, Any]:
    return _seed(backend, anchor, today_local, write=False)


def apply_seed(backend: Backend, anchor: dt.date, today_local: dt.date) -> dict[str, Any]:
    return _seed(backend, anchor, today_local, write=True)


def _remove(backend: Backend, write: bool) -> dict[str, Any]:
    rows = backend.seed_sessions()
    problems: set[str] = set()
    removable: list[str] = []
    for row in rows:
        ref = row["external_session_ref"]
        prefixed = isinstance(ref, str) and ref.startswith(REF_PREFIX)
        if row["tagged"]:
            is_seed = ref_anchor(ref) is not None and row["service_user"] == SEED_SERVICE_USER
            if is_seed:
                removable.append(str(row["name"]))
            else:
                problems.add("foreign_tagged")
        elif prefixed:
            problems.add("untagged_prefixed")

    removed = 0
    remaining = len(rows)
    if not problems and write:
        backend.delete_sessions(sorted(removable))
        backend.commit()
        removed = len(removable)
        remaining = len(backend.seed_sessions())
        if remaining:
            problems.add("residue")
    elif write:
        backend.rollback()

    return {
        "schema": SCHEMA,
        "mode": "apply" if write else "plan",
        "ok": not problems,
        "counts": {"removable": len(removable), "removed": removed, "remaining": remaining},
        "problems": sorted(problems),
    }


def plan_remove(backend: Backend) -> dict[str, Any]:
    return _remove(backend, write=False)


def apply_remove(backend: Backend) -> dict[str, Any]:
    return _remove(backend, write=True)


def verify(
    backend: Backend,
    anchor: dt.date,
    kpi_range: tuple[dt.date, dt.date] | None,
) -> dict[str, Any]:
    """Read only. Always ends with rollback(), and never commits."""
    window = window_for(anchor)
    anchor_key = f"{anchor:%Y%m%d}"
    try:
        rows = backend.seed_sessions()
        anchor_rows = [r for r in rows if ref_anchor(r["external_session_ref"]) == anchor_key]
        seed_expected = expected_rows()

        seed_staffing = backend.staffing_over(anchor_rows, window)
        report_staffing = backend.report_rows(anchor)
        seed_mismatch = compare_rows(seed_staffing, seed_expected)
        report_mismatch = compare_rows(report_staffing, seed_expected)

        start_utc, end_utc = _utc_bounds(window)
        other = backend.other_sessions_in(start_utc, end_utc)

        checks: dict[str, bool] = {
            "seed_row_count": len(anchor_rows) == EXPECTED_ROW_COUNT,
            "seed_rows_tagged": all(r["tagged"] for r in anchor_rows),
            "seed_rows_marked": all(
                REF_RE.fullmatch(str(r["external_session_ref"])) is not None
                and r["service_user"] == SEED_SERVICE_USER
                for r in anchor_rows
            ),
            "window_has_only_seed": other == 0,
            "seed_only_staffing": seed_mismatch == [],
            "report_staffing": report_mismatch == [],
        }
        if kpi_range is not None:
            checks["kpi_window_clear"] = not kpi_overlap(window, kpi_range[0], kpi_range[1])

        start, end = window
        return {
            "schema": SCHEMA,
            "mode": "verify",
            "ok": all(checks.values()),
            "window": [start.isoformat(), end.isoformat()],
            "checks": dict(sorted(checks.items())),
            "mismatches": sorted(set(seed_mismatch) | set(report_mismatch)),
            "counts": {"seed_rows": len(anchor_rows), "other_in_window": other},
        }
    finally:
        backend.rollback()


# --- CLI --------------------------------------------------------------------------------------


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="acc_dss_history_seed",
        description="S3-15 DSS history seed for Preview (synthetic AI Session rows).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed", help="create the seed rows (dry run unless --apply)")
    seed.add_argument("--site", required=True)
    seed.add_argument("--anchor-date", required=True)
    seed.add_argument("--apply", action="store_true")
    seed.add_argument("--confirm-site")
    seed.add_argument("--backup-marker")

    remove = sub.add_parser("remove", help="delete only the seed rows (dry run unless --apply)")
    remove.add_argument("--site", required=True)
    remove.add_argument("--apply", action="store_true")
    remove.add_argument("--confirm-site")
    remove.add_argument("--backup-marker")

    verify_cmd = sub.add_parser("verify", help="read-only checks of the seed and the report")
    verify_cmd.add_argument("--site", required=True)
    verify_cmd.add_argument("--anchor-date", required=True)
    verify_cmd.add_argument("--kpi-from")
    verify_cmd.add_argument("--kpi-to")
    return parser.parse_args(argv)


def _kpi_range(args: argparse.Namespace) -> tuple[dt.date, dt.date] | None:
    kpi_from: str | None = getattr(args, "kpi_from", None)
    kpi_to: str | None = getattr(args, "kpi_to", None)
    if kpi_from is None and kpi_to is None:
        return None
    if kpi_from is None or kpi_to is None:
        raise SeedRefused("kpi_range")
    return _parse_date(kpi_from, "kpi_range"), _parse_date(kpi_to, "kpi_range")


def main(
    argv: list[str] | None = None,
    backend_factory: Callable[[str], Backend] | None = None,
    clock: Callable[[], dt.datetime] = utc_now,
) -> int:
    backend: Backend | None = None
    try:
        args = parse_args(argv)
        site: str = args.site
        check_site_arg(site)
        apply = bool(getattr(args, "apply", False))
        now = clock()
        if apply:
            check_confirm(site, getattr(args, "confirm_site", None))
            refusal = check_marker(read_marker(getattr(args, "backup_marker", None)), site, now)
            if refusal is not None:
                raise SeedRefused(refusal)
        today_local = (now.replace(tzinfo=None) + JAMAICA_OFFSET).date()

        command: str = args.command
        anchor = parse_anchor(args.anchor_date) if command != "remove" else None
        kpi_range = _kpi_range(args) if command == "verify" else None

        factory: Callable[[str], Backend] = backend_factory or FrappeBackend
        backend = factory(site)
        require_preview(backend, site)

        report: dict[str, Any]
        if command == "seed":
            if anchor is None:  # pragma: no cover - parse_args requires --anchor-date
                raise SeedRefused("anchor_format")
            if apply:
                report = apply_seed(backend, anchor, today_local)
            else:
                report = plan_seed(backend, anchor, today_local)
        elif command == "remove":
            report = apply_remove(backend) if apply else plan_remove(backend)
        else:
            if anchor is None:  # pragma: no cover - parse_args requires --anchor-date
                raise SeedRefused("anchor_format")
            report = verify(backend, anchor, kpi_range)

        if command != "verify" and not apply:
            backend.rollback()
        print(json.dumps(report, sort_keys=True))
        return EXIT_OK if report["ok"] else EXIT_FAIL
    except SeedRefused as exc:
        print(json.dumps({"ok": False, "refused": exc.code}, sort_keys=True))
        return EXIT_USAGE
    except Exception as exc:
        if backend is not None:
            with contextlib.suppress(Exception):
                backend.rollback()
        print(json.dumps({"ok": False, "error": type(exc).__name__}, sort_keys=True))
        return EXIT_FAIL
    finally:
        if isinstance(backend, FrappeBackend | InMemoryBackend):
            backend.close()


if __name__ == "__main__":
    sys.exit(main())
