"""Booking configuration for the Gate A drivers: REST read-back, with a ``bench`` fallback on 403.

The read-only identity may not read ``Appointment Booking Settings``, ``Holiday List`` or ``System
Settings`` over REST (HTTP 403), and no permission or role is added for the drivers. On a 403 the
same values are read inside the validated backend container with ``bench execute``
(:func:`acc_docker.bench_read`). The fallback reads all the values the caller needs, so one run has
one source. Before it uses any ``bench`` data it runs the demo-site assertion there and binds that
site to the one the HTTP ingress serves, by reading only: the ``name`` and ``creation`` of the
newest AI Sessions, over HTTP (read-only identity) and through ``bench``, must be equal and not
empty. The binding writes nothing to either site.
Only the fields listed here are kept, and both sources pass the same field validation. Any other
REST failure, a refused ``docker`` step, an unproven site or data in an unexpected shape raises
:class:`SettingsUnavailable`, which a driver records as INDETERMINATE (``PARTIAL``), never
``PASS``.

``bench execute`` (Frappe 16.56.0, ``frappe/commands/utils.py``) prints
``json.dumps(result).strip('"')`` and nothing for a falsy result: a document arrives as one JSON
object, a string field arrives without its quotes. Only the last non-empty line of stdout is read.
"""

from __future__ import annotations

import datetime
import json
import re
from dataclasses import dataclass
from typing import Any

from acc_client import AcceptanceClient, ReadRefused
from acc_config import ConfigError, Credential, Settings
from acc_docker import (
    BENCH_LIST_METHOD,
    BINDING_LIST_KWARGS,
    DockerRefused,
    Runner,
    bench_read,
    require_demo_site,
)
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
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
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
        return _read_bench(client, readback, runner, settings, calendar)
    except (ConfigError, DockerRefused, SettingsUnavailable) as exc:
        raise SettingsUnavailable(
            f"REST answered 403 and the docker fallback failed: {exc}"
        ) from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise SettingsUnavailable(
            f"REST answered 403 and the docker fallback failed ({type(exc).__name__})"
        ) from exc


def _read_rest(client: AcceptanceClient, readback: Credential, calendar: bool) -> BookingConfig:
    doc = client.get_message(
        "frappe.client.get",
        {"doctype": BOOKING_SETTINGS, "name": BOOKING_SETTINGS},
        readback,
    )
    if not isinstance(doc, dict) or not doc:
        raise SettingsUnavailable(f"could not read {BOOKING_SETTINGS}")
    config = _booking_fields(doc)
    if not calendar:
        return BookingConfig(SOURCE_REST, config)
    system = row(client, readback, "System Settings", "System Settings", ("time_zone",))
    time_zone = str(system.get("time_zone") or "") if system else ""
    holidays: list[Any] | None = None
    name = config["holiday_list"]
    if name:
        listing = client.get_message(
            "frappe.client.get", {"doctype": "Holiday List", "name": name}, readback
        )
        holidays = _holiday_rows(listing)
    return BookingConfig(SOURCE_REST, config, holidays, time_zone)


def _last_line(out: str) -> str:
    """The payload line of ``bench execute`` stdout; warnings may be printed before it."""
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _identities(listing: object) -> list[tuple[str, str]]:
    """The ``(name, creation)`` pairs of a session listing; empty if it cannot identify a site."""
    if not isinstance(listing, list):
        return []
    pairs = [
        (r["name"], r["creation"])
        for r in listing
        if isinstance(r, dict)
        and all(isinstance(r.get(key), str) and r[key] for key in ("name", "creation"))
    ]
    return pairs if len(pairs) == len(listing) else []


def _require_same_site(
    client: AcceptanceClient,
    readback: Credential,
    runner: Runner,
    container_id: str,
    site: str,
) -> None:
    """Require ``bench --site ACC_SITE`` and the HTTP ingress to list the same newest AI Sessions.

    Read-only on both sides: nothing is written to a site before it is shown to be the right one.
    A session started between the two reads makes them differ, which also refuses.
    """
    refused = "the HTTP site could not be shown to be ACC_SITE"
    try:
        served = _identities(
            client.get_document_list(
                str(BINDING_LIST_KWARGS["doctype"]),
                {
                    "fields": list(BINDING_LIST_KWARGS["fields"]),
                    "order_by": BINDING_LIST_KWARGS["order_by"],
                    "limit": BINDING_LIST_KWARGS["limit_page_length"],
                },
                readback,
            )
        )
    except (RuntimeError, ValueError) as exc:
        raise SettingsUnavailable(f"{refused}: no AI Session listing over HTTP") from exc
    if not served:
        raise SettingsUnavailable(f"{refused}: HTTP lists no usable AI Session to compare")
    out = bench_read(runner, container_id, site, BENCH_LIST_METHOD, BINDING_LIST_KWARGS)
    try:
        local = _identities(json.loads(_last_line(out)))
    except ValueError:
        local = []
    if served != local:
        raise SettingsUnavailable(f"{refused}: bench lists different AI Sessions")


def _read_bench(
    client: AcceptanceClient,
    readback: Credential,
    runner: Runner,
    settings: Settings,
    calendar: bool,
) -> BookingConfig:
    container_id, site = require_demo_site(runner, settings)

    def get_doc(doctype: str, name: str) -> dict[str, Any]:
        out = bench_read(
            runner, container_id, site, "frappe.client.get", {"doctype": doctype, "name": name}
        )
        try:
            doc = json.loads(_last_line(out))
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or doc.get("doctype") != doctype or doc.get("name") != name:
            raise SettingsUnavailable(f"bench output for {doctype} has an unexpected shape")
        return doc

    _require_same_site(client, readback, runner, container_id, site)
    config = _booking_fields(get_doc(BOOKING_SETTINGS, BOOKING_SETTINGS))
    if not calendar:
        return BookingConfig(SOURCE_BENCH, config)

    time_zone = _last_line(
        bench_read(
            runner,
            container_id,
            site,
            "frappe.client.get_single_value",
            {"doctype": "System Settings", "field": "time_zone"},
        )
    )
    if not _TIME_ZONE_RE.fullmatch(time_zone):
        raise SettingsUnavailable("bench output for System Settings time_zone is not a time zone")

    holidays: list[Any] | None = None
    name = config["holiday_list"]
    if name:
        holidays = _holiday_rows(get_doc("Holiday List", name))
    return BookingConfig(SOURCE_BENCH, config, holidays, time_zone)


def _holiday_rows(listing: object) -> list[Any]:
    """The Holiday List rows, refusing the whole list if any row cannot be compared to a date."""
    listed = listing.get("holidays") if isinstance(listing, dict) else None
    if not isinstance(listed, list) or not all(_is_holiday_row(h) for h in listed):
        raise SettingsUnavailable("Holiday List has no usable holidays")
    return [{key: h[key] for key in HOLIDAY_FIELDS} for h in listed]


def _is_holiday_row(value: object) -> bool:
    if not isinstance(value, dict) or any(key not in value for key in HOLIDAY_FIELDS):
        return False
    day = value["holiday_date"]
    if not (isinstance(day, str) and _ISO_DATE_RE.fullmatch(day)):
        return False
    try:
        datetime.date.fromisoformat(day)
    except ValueError:
        return False
    half = value["is_half_day"]
    return half is None or (type(half) is int and half in (0, 1))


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
        raise SettingsUnavailable(f"{BOOKING_SETTINGS} has an unexpected shape")
    kept: dict[str, Any] = {key: doc[key] for key in NUMBER_FIELDS}
    kept["holiday_list"] = name or ""
    kept["availability_of_slots"] = [{key: r.get(key) for key in SLOT_ROW_FIELDS} for r in rows]
    return kept
