"""Validate DAV's lossless subset, then delegate conversion to Core interchange."""

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from icalendar import Calendar, Event, vDuration
from icalendar.parser import Contentline, Contentlines
from schedule_core.contracts import EventCreateRequest
from schedule_core.event_properties import FIELDS
from schedule_core.ics_duration import component_durations, duration_end
from schedule_core.interchange import convert_calendar
from schedule_core.resource_contracts import CreateEvent, EventInput

REQUIRED = {"DTSTAMP", "DTSTART", "UID", "SUMMARY"}
DEVICE_FIELDS = {*FIELDS, "ATTENDEE", "ORGANIZER", "DURATION", "RDATE"}
ALARM_FIELDS = {"ACTION", "TRIGGER", "DESCRIPTION", "REPEAT", "DURATION"}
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
    initial_sequence: int = field(default=0, compare=False)


ZONE_FIELDS = {
    "COMMENT",
    "DTSTART",
    "TZNAME",
    "TZOFFSETFROM",
    "TZOFFSETTO",
    "RRULE",
    "RDATE",
    "LAST-MODIFIED",
    "TZURL",
    "X-LIC-LOCATION",
}


# Only server-defined diagnostics and known iCalendar names may enter the journal.
LOG_FIELDS = (
    REQUIRED
    | OPTIONAL
    | ZONE_FIELDS
    | ALARM_FIELDS
    | {
        "ORGANIZER",
        "ATTENDEE",
        "DURATION",
        "STATUS",
        "TRANSP",
        "CLASS",
        "VALARM",
        "PRIORITY",
        "CREATED",
        "TZID",
        "URL",
        "CATEGORIES",
        "COLOR",
        "ATTACH",
        "GEO",
        "X-MICROSOFT-CDO-BUSYSTATUS",
        "X-APPLE-STRUCTURED-LOCATION",
        "X-WR-CALNAME",
        "X-WR-TIMEZONE",
        "CALSCALE",
        "METHOD",
        "PRODID",
        "VERSION",
        "VTIMEZONE",
    }
)


class InvalidCalendarError(ValueError):
    """A fixed validation reason, never an external exception message."""

    def __init__(self, reason: str, field: str = "-") -> None:
        super().__init__(reason)
        self.field = field if field in LOG_FIELDS or field == "-" else "other"


def read_zone(lines) -> str:
    """Read the IANA identifier, never register client rules in the global tz cache."""
    zone = observance = None
    for line in lines:
        key, params, value = line.parts()
        if line == "END:VTIMEZONE" and zone and not observance:
            return zone
        if key == "TZID" and not params and not zone and not observance:
            zone = ZoneInfo(value).key
        elif line in {"BEGIN:STANDARD", "BEGIN:DAYLIGHT"} and not observance:
            observance = value
        elif observance and line == f"END:{observance}":
            observance = None
        elif key not in ZONE_FIELDS:
            raise InvalidCalendarError("Unsupported zone field", key)
    raise InvalidCalendarError("Unclosed timezone")


OWNER_PARAMS = {
    "CN": {"Schedule Agent"},
    "CUTYPE": {"INDIVIDUAL"},
    "PARTSTAT": {"ACCEPTED"},
    "ROLE": {"CHAIR", "REQ-PARTICIPANT"},
    "RSVP": {"FALSE", "TRUE"},
}


def check_owner(key: str, params, value: str, owner: set[str]) -> None:
    """Only the local Android account label is metadata, never a real guest."""
    if key in owner or not re.fullmatch(r"(?i:mailto:)?Schedule(?:%20| )Agent", value):
        raise InvalidCalendarError("Not a unique local account label", key)
    for name, item in params.items():
        if key == "ORGANIZER" and name != "CN":
            raise InvalidCalendarError("Unsupported organizer parameters", key)
        if key == "ATTENDEE" and name == "CN" and isinstance(item, str):
            continue  # Local account display name, not the address.
        if not isinstance(item, str) or item not in OWNER_PARAMS.get(name, ()):
            raise InvalidCalendarError("Unsupported owner parameters", key)
    owner.add(key)


def field_inventory(body: bytes | None) -> str:
    """Bounded set of known wire names, not values, custom keys or parameters."""
    names = set()
    for line in (body or b"").splitlines():
        if not line or line.startswith((b" ", b"\t")):
            continue
        key = re.split(rb"[;:]", line, maxsplit=1)[0].decode("ascii", "replace").upper()
        if key not in {"BEGIN", "END"}:
            names.add(key if key in LOG_FIELDS else "other")
    return ",".join(sorted(names))


def participant_line(key: str, params, value: str, owner: set[str]) -> str | None:
    if "@" in value:
        if key == "ORGANIZER":
            if owner:
                raise InvalidCalendarError("Mixed organizers", key)
            owner.add("mailbox")
        # DAVx⁵ uses CN= for an unnamed guest. Core validates the mailbox,
        # response parameters and uniqueness. Never infer a private contact.
        if params.get("CN") == "":
            del params["CN"]
        return str(Contentline.from_parts(key, params, value))
    if "mailbox" in owner:
        raise InvalidCalendarError("Mixed organizers", key)
    check_owner(key, params, value, owner)
    return None


def alarm_lines(lines: Iterator[Contentline]) -> Iterator[str]:
    yield "BEGIN:VALARM"
    for line in lines:
        if line == "END:VALARM":
            yield str(line)
            return
        key, _, _ = line.parts()
        if key not in ALARM_FIELDS:
            raise InvalidCalendarError("Unsupported alarm field", key)
        yield str(line)
    raise InvalidCalendarError("Unclosed alarm", "VALARM")


def consume_metadata(line: Contentline, metadata: set[str]) -> None:
    key, params, value = line.parts()
    if params or key in metadata:
        raise InvalidCalendarError("Invalid metadata", key)
    if key == "LAST-MODIFIED":
        datetime.strptime(value, "%Y%m%dT%H%M%S%z")
    metadata.add(key)


def device_calendar(body: bytes) -> bytes:
    """Normalize generated timestamps and local account rows, never guest data."""
    lines = iter(Contentlines.from_ical(body))
    result = []
    metadata = set()
    zones = set()
    used = set()
    event = False
    owner: set[str] = set()
    for line in filter(None, lines):
        key, params, value = line.parts()
        if line == "BEGIN:VALARM" and event:
            result.extend(alarm_lines(lines))
            continue
        if line == "BEGIN:VTIMEZONE" and not event:
            name = read_zone(lines)
            if name in zones:
                raise InvalidCalendarError("Duplicate timezone")
            zones.add(name)
            continue
        if line in {"BEGIN:VEVENT", "END:VEVENT"}:
            if owner == {"ATTENDEE"}:
                raise InvalidCalendarError("No matching local organizer", "ATTENDEE")
            owner.clear()
            metadata.discard("LAST-MODIFIED")
            event = key == "BEGIN"
        if event and key in {"ORGANIZER", "ATTENDEE"}:
            if guest := participant_line(key, params, value, owner):
                result.append(guest)
            continue
        if "TZID" in params:
            used.add(params["TZID"])
        if (event and key == "LAST-MODIFIED") or (not event and line == "CALSCALE:GREGORIAN"):
            consume_metadata(line, metadata)
            continue
        result.append(str(line))
    if not zones <= used:
        raise InvalidCalendarError("Unused zone")
    return ("\r\n".join(result) + "\r\n").encode()


def validate_lines(lines: Contentlines, *, device: bool) -> None:
    allowed = REQUIRED | OPTIONAL | {"VERSION", "PRODID", "BEGIN", "END"}
    components = {"VCALENDAR", "VEVENT"}
    if device:
        allowed.update(DEVICE_FIELDS, ALARM_FIELDS)
        components.add("VALARM")
    for line in lines:
        if not line:
            continue
        key, params, value = line.parts()
        if key in ("BEGIN", "END") and value not in components:
            raise InvalidCalendarError("Unsupported component", value)
        if key in ("BEGIN", "END") and params:
            raise InvalidCalendarError("Unexpected component delimiter")
        if key not in allowed or not value:
            raise InvalidCalendarError("Unsupported content line", key)
        if "TZID" in params:
            ZoneInfo(params["TZID"])


def comparable(line: Contentline) -> str:
    if line.startswith(("TRIGGER:", "TRIGGER;")):
        prefix, value = line.rsplit(":", 1)
        if re.fullmatch(r"[+-]?PT(?=\d)(?:\d+H)?(?:\d+M)?(?:\d+S)?", value):
            delta = vDuration.from_ical(value)
            # Never silently turn an elapsed day into a nominal one across DST.
            if abs(delta.total_seconds()) < 86400:
                return prefix + ":" + vDuration(delta).to_ical().decode()
    if line.startswith("DURATION:"):
        # Core receives the original lexical form (PT24H and P1D differ at DST).
        value = line.parts()[2]
        return "DURATION:" + vDuration(vDuration.from_ical(value)).to_ical().decode()
    if line.startswith("RRULE:"):
        return "RRULE:" + ";".join(sorted(line.parts()[2].split(";")))
    return str(line)


def parse(body: bytes, previous: bytes, *, device: bool = False) -> Calendar:
    # Only echo server-generated zone blocks. Strip before parsing to prevent
    # registration of client-defined timezones in icalendar's process cache.
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", body.decode("utf-8")):
        raise InvalidCalendarError("Invalid control character")
    if b"BEGIN:VTIMEZONE" in body and previous:
        for zone in Calendar.from_ical(previous).walk("VTIMEZONE"):
            body = body.replace(b"\r\n" + zone.to_ical(), b"\r\n", 1)
    lines = Contentlines.from_ical(body)
    validate_lines(lines, device=device)
    cal = Calendar.from_ical(body)
    if (
        cal.name != "VCALENDAR"
        or set(cal) != {"VERSION", "PRODID"}
        or str(cal["VERSION"]) != "2.0"
        or cal.errors
        or any(isinstance(v, list) or v.params for v in cal.values())
    ):
        raise InvalidCalendarError("Invalid calendar")
    if not 1 <= len(cal.subcomponents) <= 53:
        raise InvalidCalendarError("Expected one bounded series")
    # Reject parser recovery, discarded parameters and lossy normalization.
    original = Counter(comparable(line) if device else line for line in lines)
    encoded = Counter(
        comparable(line) if device else line for line in Contentlines.from_ical(cal.to_ical())
    )
    if original != encoded:
        changed = next(iter((original - encoded) or (encoded - original)))
        field = Contentline(changed).parts()[0] if changed else "-"
        raise InvalidCalendarError("Noncanonical or lossy input", field)
    return cal


def check_time(value: datetime) -> None:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or not 2 <= value.year <= 9897
        or value.utcoffset() != value.replace(fold=1).utcoffset()
    ):
        raise InvalidCalendarError("Floating, ambiguous or nonexistent timestamp")


def validate(c: Event, calendar: str, instance: str | None, *, device: bool) -> None:
    cancelled = c.get("STATUS") == "CANCELLED" and "RECURRENCE-ID" in c
    required = REQUIRED - {"SUMMARY"} if cancelled else REQUIRED
    if (
        c.name != "VEVENT"
        or c.errors
        or (c.subcomponents and (not device or cancelled))
        or not c.keys() >= required
        or c.keys() - REQUIRED - OPTIONAL - DEVICE_FIELDS
    ):
        raise InvalidCalendarError("Unsupported event")
    for key, value in c.items():
        if key in {"ATTENDEE", "ORGANIZER"}:
            continue
        if isinstance(value, list) and key not in {"EXDATE", "RDATE"}:
            raise InvalidCalendarError("Duplicate property", key)
        for prop in value if isinstance(value, list) else [value]:
            if prop.params and (
                key not in ("DTSTART", "DTEND", "EXDATE", "RDATE", "RECURRENCE-ID")
                or (set(prop.params) != {"TZID"} and prop.params != {"VALUE": "DATE"})
            ):
                raise InvalidCalendarError("Unsupported parameters", key)
    if (
        c.get("X-SCHEDULE-CALENDAR", calendar) != calendar
        or c.get("X-SCHEDULE-INSTANCE", instance) != instance
    ):
        raise InvalidCalendarError("Inconsistent identity")
    c["X-SCHEDULE-CALENDAR"] = calendar
    validate_dates(c)
    validate_kind(c, device=device)


def validate_dates(c: Event) -> None:
    stamp = c.decoded("DTSTAMP")
    check_time(stamp)
    if str(stamp.tzinfo) != "UTC":
        raise InvalidCalendarError("Expected UTC DTSTAMP")
    start = c.decoded("DTSTART")
    end = c.decoded("DTEND", None)
    if not isinstance(start, date) or (end is not None and not isinstance(end, date)):
        raise InvalidCalendarError("Expected DATE or DATE-TIME")
    if end is not None and isinstance(start, datetime) != isinstance(end, datetime):
        raise InvalidCalendarError("Mismatched date types")
    if any(not 2 <= value.year <= 9897 for value in (start, end) if value is not None):
        raise InvalidCalendarError("Unsupported date range")
    if isinstance(start, datetime):
        check_time(start)
        if end is not None:
            check_time(end)
            if str(start.tzinfo) != str(end.tzinfo):
                raise InvalidCalendarError("Mixed time zones")
        if c.get("X-SCHEDULE-TIMEZONE", str(start.tzinfo)) != str(start.tzinfo):
            raise InvalidCalendarError("Inconsistent zone")
    validate_exceptions(c)


def validate_exceptions(c: Event) -> None:
    if "RECURRENCE-ID" in c:
        check_time(c.decoded("RECURRENCE-ID"))
        if "RRULE" in c or "EXDATE" in c or "RDATE" in c:
            raise InvalidCalendarError("Nested recurrence")
    for key in {"EXDATE", "RDATE"} & c.keys():
        values = c[key]
        for group in values if isinstance(values, list) else [values]:
            for entry in group.dts:
                if type(c.decoded("DTSTART")) is date and type(entry.dt) is date:
                    continue
                check_time(entry.dt)


def validate_kind(c: Event, *, device: bool) -> None:
    start = c.decoded("DTSTART")
    end = c.decoded("DTEND", None)
    kind = c.get("X-SCHEDULE-KIND")
    if device and "RRULE" in c and kind != "anniversary":
        validate_rule(c)
    if isinstance(start, datetime) and end is not None:
        if kind or "X-SCHEDULE-DERIVED-RRULE" in c:
            raise InvalidCalendarError("Timed kind change")
        if (
            not device
            and "RRULE" in c
            and not re.fullmatch(
                rb"FREQ=(DAILY|WEEKLY);COUNT=([1-9]|[1-4][0-9]|5[0-2])", c["RRULE"].to_ical()
            )
        ):
            raise InvalidCalendarError("Expected bounded recurrence")
    elif kind == "anniversary":
        if isinstance(start, datetime) or end is not None:
            raise InvalidCalendarError("Invalid anniversary")
        if "RRULE" in c and c["RRULE"].to_ical() != b"FREQ=YEARLY":
            raise InvalidCalendarError("Unsupported anniversary rule")
        if c.get("X-SCHEDULE-DERIVED-RRULE", "TRUE") != "TRUE":
            raise InvalidCalendarError("Invalid derived rule")
        c["X-SCHEDULE-DERIVED-RRULE"] = "TRUE"
    elif (
        kind not in (None, "point" if isinstance(start, datetime) else "all_day")
        or ("RRULE" in c and not device)
        or "X-SCHEDULE-DERIVED-RRULE" in c
    ):
        raise InvalidCalendarError("Unsupported item")


def validate_rule(component: Event) -> None:
    rule = component["RRULE"]
    allowed = {
        "FREQ",
        "INTERVAL",
        "COUNT",
        "UNTIL",
        "BYDAY",
        "BYMONTHDAY",
        "BYMONTH",
        "BYSETPOS",
        "WKST",
    }
    if (
        isinstance(rule, list)
        or set(rule) - allowed
        or len(rule.get("FREQ", [])) != 1
        or rule["FREQ"][0] not in {"DAILY", "WEEKLY", "MONTHLY", "YEARLY"}
        or ("COUNT" in rule and "UNTIL" in rule)
        or any(len(rule.get(key, [])) > 1 for key in ("COUNT", "INTERVAL", "WKST", "UNTIL"))
        or not 1 <= rule.get("COUNT", [1])[0] <= 10000
        or not 1 <= rule.get("INTERVAL", [1])[0] <= 9999
    ):
        raise InvalidCalendarError("Unsupported recurrence rule", "RRULE")
    frequency = rule["FREQ"][0]
    if (
        any(not 1 <= value <= 12 for value in rule.get("BYMONTH", []))
        or any(not 1 <= abs(value) <= 31 for value in rule.get("BYMONTHDAY", []))
        or (frequency == "WEEKLY" and "BYMONTHDAY" in rule)
        or any(not 1 <= abs(value) <= 366 for value in rule.get("BYSETPOS", []))
        or ("BYSETPOS" in rule and not {"BYMONTH", "BYDAY", "BYMONTHDAY"} & rule.keys())
    ):
        raise InvalidCalendarError("Invalid recurrence filter", "RRULE")
    for day in rule.get("BYDAY", []):
        ordinal = str(day)[:-2]
        if ordinal and (frequency not in {"MONTHLY", "YEARLY"} or not 1 <= abs(int(ordinal)) <= 53):
            raise InvalidCalendarError("Invalid ordinal weekday", "RRULE")
    if "UNTIL" in rule:
        until = rule["UNTIL"][0]
        start = component.decoded("DTSTART")
        if (
            type(until) is not type(start)
            or (isinstance(until, datetime) and str(until.tzinfo) != "UTC")
            or until < start
        ):
            raise InvalidCalendarError("Invalid recurrence end", "RRULE")


def normalize_duration(component: Event, duration: str, timezone: str) -> None:
    value = component.pop("DURATION")
    if isinstance(value, list) or value.params or "DTEND" in component or duration.endswith("T"):
        raise InvalidCalendarError("Invalid duration", "DURATION")
    start = component.decoded("DTSTART")
    if isinstance(start, datetime):
        check_time(start)
        if "RRULE" in component and not duration.startswith("PT"):
            raise InvalidCalendarError("Recurring nominal duration unsupported", "DURATION")
    elif "T" in duration:
        raise InvalidCalendarError("Date-only duration requires days or weeks", "DURATION")
    component.add("DTEND", duration_end(start, duration, timezone))


def map_device_description(component: Event) -> None:
    """Map phone text to Core's description, never its private notes."""
    if "X-SCHEDULE-DESCRIPTION" in component:
        raise InvalidCalendarError("Private extension", "X-SCHEDULE-DESCRIPTION")
    if "DESCRIPTION" in component:
        component["X-SCHEDULE-DESCRIPTION"] = component.pop("DESCRIPTION")


def series_master(cal: Calendar, prior_created: datetime | None) -> Event:
    [master] = [c for c in cal.subcomponents if "RECURRENCE-ID" not in c]
    # An ordinary phone edit may omit creation metadata. Never use the server clock.
    if prior_created is not None and "CREATED" not in master:
        master.add("CREATED", prior_created)
    created = master.decoded("CREATED", None)
    for override in cal.subcomponents:
        if override is master:
            continue
        if override.decoded("CREATED", created) != created:
            # In particular, cancellation is reduced to EXDATE and cannot store its own stamp.
            raise InvalidCalendarError("CREATED belongs to master", "CREATED")
        if (
            created is not None
            and "CREATED" not in override
            and (override.keys() & FIELDS.keys() or override.subcomponents)
        ):
            override.add("CREATED", created)
    return master


def decode(
    body: bytes,
    calendar: str,
    timezone: str,
    *,
    instance: str | None,
    description: str | None,
    previous: bytes,
    device: bool = False,
    prior_created: datetime | None = None,
) -> Definition:
    cal = parse(body, previous, device=device)
    for c, duration in zip(cal.subcomponents, component_durations(body), strict=True):
        if duration is not None:
            normalize_duration(c, duration, timezone)
        validate(c, calendar, instance, device=device)
        if device:
            map_device_description(c)
    master = series_master(cal, prior_created)
    uid = str(master["UID"])
    if not re.fullmatch(r"[A-Za-z0-9_@.+:-]{1,255}", uid):
        raise InvalidCalendarError("Unsupported UID")
    # Durations were normalized to explicit ends before validating date types.
    [(_, _, _, record, excluded, modified)] = convert_calendar(
        cal, timezone, [None] * len(cal.subcomponents)
    )
    if isinstance(record, Exception):
        raise InvalidCalendarError("Invalid definition") from record
    if record.kind != "timed":
        if modified or (
            excluded
            and (
                not device
                or not record.all_day
                or len(excluded) > 52
                or len(set(excluded)) != len(excluded)
                or any(type(x) is not date for x in excluded)
            )
        ):
            raise InvalidCalendarError("Ambiguous date exclusions")
        record = EventCreateRequest.model_validate(
            {**record.model_dump(), "date_exclusions": sorted(excluded)}
        )
        excluded = []
    if not device and "X-SCHEDULE-DESCRIPTION" not in master:
        record.description = description
    event = CreateEvent(event=record.model_dump(exclude={"uid", "sequence", "dtstamp"})).event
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
        raise InvalidCalendarError("Ambiguous or orphan exceptions")
    for move in moves.values():
        if move.description is None:
            move.description = record.description
        if move.description != record.description:
            raise InvalidCalendarError("Description belongs to master")
    return Definition(uid, event, skips, moves, record.sequence if device else 0)
