"""Booking configuration for the Gate A drivers: REST read-back, with a ``bench`` fallback on 403.

The read-only identity may not read ``Appointment Booking Settings``, ``Holiday List`` or ``System
Settings`` over REST (HTTP 403), and no permission or role is added for the drivers. On a 403 the
same values are read inside the validated backend container with ``bench execute``
(:func:`acc_docker.bench_read`). The fallback reads all the values the caller needs, so one run has
one source. Only the fields listed here are kept. Any other REST failure, a refused ``docker`` step
or output in an unexpected shape raises :class:`SettingsUnavailable`, which a driver records as
INDETERMINATE (``PARTIAL``), never ``PASS``.

``bench execute`` (Frappe 16.56.0, ``frappe/commands/utils.py``) prints
``json.dumps(result).strip('"')`` and nothing for a falsy result: a document arrives as one JSON
object, a string field arrives without its quotes.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from acc_client import AcceptanceClient, ReadRefused
from acc_config import Credential, Settings
from acc_docker import DockerRefused, Runner, backend_target, bench_read
from acc_flow import row

SOURCE_REST = "rest"
SOURCE_BENCH = "bench-execute"
SOURCE_NONE = "unavailable"

BOOKING_SETTINGS = "Appointment Booking Settings"
NUMBER_FIELDS = (
    "enable_scheduling",
    "appointment_duration",
    "number_of_agents",
    "advance_booking_days",
)
SLOT_ROW_FIELDS = ("day_of_week", "from_time", "to_time")
HOLIDAY_FIELDS = ("holiday_date", "is_half_day")
_TIME_ZONE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)*$")


class SettingsUnavailable(RuntimeError):
    """The booking configuration could not be read. The message never carries read output."""


@dataclass(frozen=True)
class BookingConfig:
    """``holidays`` is ``None`` when no usable Holiday List was read."""

    source: str
    settings: dict[str, Any]
    holidays: list[Any] | None = None
    time_zone: str = ""


def read_booking_config(
    client: AcceptanceClient,
    readback: Credential,
    settings: Settings,
    runner: Runner | None,
    *,
    calendar: bool = False,
) -> BookingConfig:
    """Read the booking settings; ``calendar`` adds the Holiday List and the site time zone."""
    try:
        return _read_rest(client, readback, calendar)
    except ReadRefused as exc:
        if exc.http_status != 403:
            raise SettingsUnavailable(f"REST read failed with http={exc.http_status}") from exc
    except SettingsUnavailable:
        raise
    except (RuntimeError, ValueError) as exc:
        raise SettingsUnavailable(f"REST read failed ({type(exc).__name__})") from exc
    if runner is None:
        raise SettingsUnavailable("REST answered 403 and no docker fallback is configured")
    try:
        return _read_bench(runner, settings, calendar)
    except (DockerRefused, SettingsUnavailable) as exc:
        raise SettingsUnavailable(
            f"REST answered 403 and the docker fallback failed: {exc}"
        ) from exc


def _read_rest(client: AcceptanceClient, readback: Credential, calendar: bool) -> BookingConfig:
    doc = client.get_message(
        "frappe.client.get",
        {"doctype": BOOKING_SETTINGS, "name": BOOKING_SETTINGS},
        readback,
    )
    if not isinstance(doc, dict) or not doc:
        raise SettingsUnavailable(f"could not read {BOOKING_SETTINGS}")
    if not calendar:
        return BookingConfig(SOURCE_REST, doc)
    system = row(client, readback, "System Settings", "System Settings", ("time_zone",))
    time_zone = str(system.get("time_zone") or "") if system else ""
    holidays: list[Any] | None = None
    name = str(doc.get("holiday_list") or "")
    if name:
        listing = client.get_message(
            "frappe.client.get", {"doctype": "Holiday List", "name": name}, readback
        )
        found = listing.get("holidays") if isinstance(listing, dict) else None
        holidays = found if isinstance(found, list) else None
    return BookingConfig(SOURCE_REST, doc, holidays, time_zone)


def _read_bench(runner: Runner, settings: Settings, calendar: bool) -> BookingConfig:
    container_id, site = backend_target(runner, settings)

    def get_doc(doctype: str, name: str) -> dict[str, Any]:
        out = bench_read(
            runner, container_id, site, "frappe.client.get", {"doctype": doctype, "name": name}
        )
        try:
            doc = json.loads(out)
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or doc.get("doctype") != doctype or doc.get("name") != name:
            raise SettingsUnavailable(f"bench output for {doctype} has an unexpected shape")
        return doc

    config = _booking_fields(get_doc(BOOKING_SETTINGS, BOOKING_SETTINGS))
    if not calendar:
        return BookingConfig(SOURCE_BENCH, config)

    time_zone = bench_read(
        runner,
        container_id,
        site,
        "frappe.client.get_single_value",
        {"doctype": "System Settings", "field": "time_zone"},
    ).strip()
    if not _TIME_ZONE_RE.fullmatch(time_zone):
        raise SettingsUnavailable("bench output for System Settings time_zone is not a time zone")

    holidays: list[Any] | None = None
    name = config["holiday_list"]
    if name:
        listed = get_doc("Holiday List", name).get("holidays")
        if not isinstance(listed, list) or not all(_is_holiday_row(h) for h in listed):
            raise SettingsUnavailable("bench output for Holiday List has no usable holidays")
        holidays = [{key: h.get(key) for key in HOLIDAY_FIELDS} for h in listed]
    return BookingConfig(SOURCE_BENCH, config, holidays, time_zone)


def _is_holiday_row(value: object) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("holiday_date"), str)
        and value.get("is_half_day") in (None, 0, 1)
    )


def _booking_fields(doc: dict[str, Any]) -> dict[str, Any]:
    """Keep exactly the fields the drivers use, refusing a missing or mistyped one."""
    wanted = (*NUMBER_FIELDS, "holiday_list", "availability_of_slots")
    rows = doc.get("availability_of_slots")
    name = doc.get("holiday_list")
    if (
        any(key not in doc for key in wanted)
        or not all(doc[key] is None or type(doc[key]) is int for key in NUMBER_FIELDS)
        or not (name is None or (isinstance(name, str) and len(name) <= 140 and name.isprintable()))
        or not isinstance(rows, list)
        or not all(isinstance(r, dict) for r in rows)
    ):
        raise SettingsUnavailable(f"bench output for {BOOKING_SETTINGS} has an unexpected shape")
    kept: dict[str, Any] = {key: doc[key] for key in NUMBER_FIELDS}
    kept["holiday_list"] = name or ""
    kept["availability_of_slots"] = [{key: r.get(key) for key in SLOT_ROW_FIELDS} for r in rows]
    return kept
