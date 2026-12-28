"""Validate DAV's lossless subset, then delegate conversion to Core interchange."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from icalendar import Calendar, Event
from icalendar.parser import Contentlines
from schedule_core.contracts import EventCreateRequest
from schedule_core.interchange import convert_calendar
from schedule_core.resource_contracts import CreateEvent, EventInput

REQUIRED = {"DTSTAMP", "DTSTART", "UID", "SUMMARY"}
OPTIONAL = {
    "SEQUENCE",
    "DTEND",
    "LOCATION",
    "DESCRIPTION",
    "X-SCHEDULE-DESCRIPTION",
    "X-SCHEDULE-CALENDAR",
    "X-SCHEDULE-TIMEZONE",
    "X-SCHEDULE-INSTANCE",
    "X-SCHEDULE-KIND",
    "RRULE",
    "EXDATE",
    "RECURRENCE-ID",
    "X-SCHEDULE-DERIVED-RRULE",
}


@dataclass(frozen=True)
class Definition:
    uid: str
    event: EventInput
    skipped: frozenset[datetime]
    moves: dict[datetime, EventCreateRequest]


def parse(body: bytes, previous: bytes) -> Calendar:
    # Only echo server-generated zone blocks. Strip before parsing to prevent
    # registration of client-defined timezones in icalendar's process cache.
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", body.decode("utf-8")):
        raise ValueError("Invalid control character")
    if b"BEGIN:VTIMEZONE" in body and previous:
        for zone in Calendar.from_ical(previous).walk("VTIMEZONE"):
            body = body.replace(b"\r\n" + zone.to_ical(), b"\r\n", 1)
    lines = Contentlines.from_ical(body)
    for line in lines:
        if not line:
            continue
        key, params, value = line.parts()
        if key in ("BEGIN", "END") and value not in ("VCALENDAR", "VEVENT"):
            raise ValueError("Unsupported component")
        if key in ("BEGIN", "END") and params:
            raise ValueError("Unexpected component delimiter")
        if key not in REQUIRED | OPTIONAL | {"VERSION", "PRODID", "BEGIN", "END"} or not value:
            raise ValueError("Unsupported content line")
        if "TZID" in params:
            ZoneInfo(params["TZID"])
    cal = Calendar.from_ical(body)
    if (
        cal.name != "VCALENDAR"
        or set(cal) != {"VERSION", "PRODID"}
        or str(cal["VERSION"]) != "2.0"
        or cal.errors
        or any(isinstance(v, list) or v.params for v in cal.values())
    ):
        raise ValueError("Invalid calendar")
    if not 1 <= len(cal.subcomponents) <= 53:
        raise ValueError("Expected one bounded series")
    # Reject parser recovery, discarded parameters and lossy normalization.
    if Counter(lines) != Counter(Contentlines.from_ical(cal.to_ical())):
        raise ValueError("Noncanonical or lossy input")
    return cal


def check_time(value: datetime) -> None:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or not 2 <= value.year <= 9897
        or value.utcoffset() != value.replace(fold=1).utcoffset()
    ):
        raise ValueError("Floating, ambiguous or nonexistent timestamp")


def validate(c: Event, calendar: str, instance: str | None) -> None:
    if (
        c.name != "VEVENT"
        or c.errors
        or c.subcomponents
        or not c.keys() >= REQUIRED
        or c.keys() - REQUIRED - OPTIONAL
    ):
        raise ValueError("Unsupported event")
    for key, value in c.items():
        if isinstance(value, list) and key != "EXDATE":
            raise ValueError("Duplicate property")
        for prop in value if isinstance(value, list) else [value]:
            if prop.params and (
                key not in ("DTSTART", "DTEND", "EXDATE", "RECURRENCE-ID")
                or (set(prop.params) != {"TZID"} and prop.params != {"VALUE": "DATE"})
            ):
                raise ValueError("Unsupported parameters")
    if (
        c.get("X-SCHEDULE-CALENDAR", calendar) != calendar
        or c.get("X-SCHEDULE-INSTANCE", instance) != instance
    ):
        raise ValueError("Inconsistent identity")
    c["X-SCHEDULE-CALENDAR"] = calendar
    validate_dates(c)
    validate_kind(c)


def validate_dates(c: Event) -> None:
    stamp = c.decoded("DTSTAMP")
    check_time(stamp)
    if str(stamp.tzinfo) != "UTC":
        raise ValueError("Expected UTC DTSTAMP")
    start = c.decoded("DTSTART")
    end = c.decoded("DTEND", None)
    if not isinstance(start, date) or (end is not None and not isinstance(end, date)):
        raise ValueError("Expected DATE or DATE-TIME")
    if end is not None and isinstance(start, datetime) != isinstance(end, datetime):
        raise ValueError("Mismatched date types")
    if any(not 2 <= value.year <= 9897 for value in (start, end) if value is not None):
        raise ValueError("Unsupported date range")
    if isinstance(start, datetime):
        check_time(start)
        if end is not None:
            check_time(end)
            if str(start.tzinfo) != str(end.tzinfo):
                raise ValueError("Mixed time zones")
        if c.get("X-SCHEDULE-TIMEZONE", str(start.tzinfo)) != str(start.tzinfo):
            raise ValueError("Inconsistent zone")
    validate_exceptions(c)


def validate_exceptions(c: Event) -> None:
    if "RECURRENCE-ID" in c:
        check_time(c.decoded("RECURRENCE-ID"))
        if "RRULE" in c or "EXDATE" in c:
            raise ValueError("Nested recurrence")
    if "EXDATE" in c:
        values = c["EXDATE"]
        for group in values if isinstance(values, list) else [values]:
            for entry in group.dts:
                check_time(entry.dt)


def validate_kind(c: Event) -> None:
    start = c.decoded("DTSTART")
    end = c.decoded("DTEND", None)
    kind = c.get("X-SCHEDULE-KIND")
    if isinstance(start, datetime) and end is not None:
        if kind or "X-SCHEDULE-DERIVED-RRULE" in c:
            raise ValueError("Timed kind change")
        if "RRULE" in c and not re.fullmatch(
            rb"FREQ=(DAILY|WEEKLY);COUNT=([1-9]|[1-4][0-9]|5[0-2])", c["RRULE"].to_ical()
        ):
            raise ValueError("Expected bounded recurrence")
    elif kind == "anniversary":
        if isinstance(start, datetime) or end is not None:
            raise ValueError("Invalid anniversary")
        if "RRULE" in c and c["RRULE"].to_ical() != b"FREQ=YEARLY":
            raise ValueError("Unsupported anniversary rule")
        if c.get("X-SCHEDULE-DERIVED-RRULE", "TRUE") != "TRUE":
            raise ValueError("Invalid derived rule")
        c["X-SCHEDULE-DERIVED-RRULE"] = "TRUE"
    elif (
        kind not in (None, "point" if isinstance(start, datetime) else "all_day")
        or "RRULE" in c
        or "X-SCHEDULE-DERIVED-RRULE" in c
    ):
        raise ValueError("Unsupported item")


def decode(
    body: bytes,
    calendar: str,
    timezone: str,
    *,
    instance: str | None,
    description: str | None,
    previous: bytes,
) -> Definition:
    cal = parse(body, previous)
    for c in cal.subcomponents:
        validate(c, calendar, instance)
    [master] = [c for c in cal.subcomponents if "RECURRENCE-ID" not in c]
    uid = str(master["UID"])
    if not re.fullmatch(r"[A-Za-z0-9_@.+:-]{1,255}", uid):
        raise ValueError("Unsupported UID")
    # DURATION is deliberately outside the accepted property set.
    [(_, _, _, record, excluded, modified)] = convert_calendar(
        cal, timezone, [None] * len(cal.subcomponents)
    )
    if isinstance(record, Exception):
        raise ValueError("Invalid definition") from record  # noqa: TRY004 - interchange carries conversion errors as values
    if isinstance(record, EventCreateRequest):
        if "X-SCHEDULE-DESCRIPTION" not in master:
            record.description = description
        event = CreateEvent(
            event={"kind": "timed", **record.model_dump(exclude={"uid", "sequence", "dtstamp"})}
        ).event
    else:
        if "X-SCHEDULE-DESCRIPTION" in master or excluded or modified:
            raise ValueError("Unsupported item metadata")
        event = CreateEvent(
            event=record.model_dump(
                exclude={"state", "deadline"}
                if record.kind == "all_day"
                else {"state", "deadline", "end"}
            )
        ).event
    skips = frozenset(excluded)
    # Moves inherit the series revision. Compare editable values, not server stamps.
    moves = {
        m.original_start: m.event.model_copy(update={"uid": None, "sequence": 0, "dtstamp": None})
        for m in modified
    }
    if (
        len(skips) != len(excluded)
        or len(skips) + len(moves) > 52
        or skips.intersection(moves)
        or ((moves or skips) and not event.rrule)
    ):
        raise ValueError("Ambiguous or orphan exceptions")
    for move in moves.values():
        if move.description is None:
            move.description = record.description
        if move.description != record.description:
            raise ValueError("Description belongs to master")
    return Definition(uid, event, skips, moves)
