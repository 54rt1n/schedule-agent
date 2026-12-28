"""Encode one canonical definition, including its effective exception set."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

from icalendar import Calendar, Timezone
from schedule_core.calendar_service import detail, utc
from schedule_core.db.models.event import Event, ExcludedDate, ModifiedInstance
from schedule_core.exporting import build_icalendar
from schedule_core.items import ItemDetail

from .identity import External

# ItemRecord has no revision time. This is a sentinel, not a Last-Modified value.
UNKNOWN_STAMP = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Exceptions:
    excluded_dates: list[ExcludedDate]
    modified_instances: list[ModifiedInstance]


def timed_calendar(row: Event) -> Calendar:
    master = detail(row)

    excluded = sorted(row.excluded_dates, key=lambda x: x.excluded_date)
    skipped = {x.excluded_date for x in excluded}
    # Core can retain the previous move after cancellation. Exclusion wins.
    moves = sorted(
        (x for x in row.modified_instances if x.original_date not in skipped),
        key=lambda x: x.original_date,
    )
    if len({x.original_date for x in moves}) != len(moves):
        raise ValueError("Duplicate recurrence identity")
    base = {master.id: Exceptions(excluded, moves)}
    calendar = build_icalendar([master], [], base)
    # The recurrence identity belongs to the master even if the replacement
    # appointment is in another zone. Keep the moved DTSTART in its own zone.
    for component, move in zip(calendar.subcomponents[1:], moves, strict=True):
        del component["RECURRENCE-ID"]
        component.add(
            "RECURRENCE-ID", utc(move.original_date).astimezone(ZoneInfo(master.time_zone))
        )

    return calendar


@lru_cache(maxsize=64)
def zone_definition(tzid: str, first: int, last: int) -> Timezone:
    # Read-only shared component: no calendar data enters the cache.
    return Timezone.from_tzinfo(
        ZoneInfo(tzid), tzid=tzid, first_date=date(first, 1, 1), last_date=date(last, 1, 1)
    )


def encode(row: Event | ItemDetail | External, *, omit_notes: bool = False) -> bytes:
    external = row if isinstance(row, External) else None
    if isinstance(row, External):
        row = row.row
    if isinstance(row, Event):
        calendar = timed_calendar(row)
    elif row.kind == "task":
        raise ValueError("VTODO does not belong in an event collection")
    else:
        calendar = build_icalendar([], [row], {}, dtstamp=UNKNOWN_STAMP)
    if omit_notes:
        # Core file exports and disposable write round trips retain both fields.
        for component in calendar.walk("VEVENT"):
            component.pop("DESCRIPTION", None)
            component.pop("X-SCHEDULE-DESCRIPTION", None)
    if external is not None:
        for component in calendar.subcomponents:
            del component["UID"]
            component.add("UID", external.uid)
            # Prevent a stale validator from matching a recreated object.
            component.add("X-SCHEDULE-INSTANCE", str(row.id))
    # Derive the transition window from the resource, never today's date. Include
    # explicit distant exceptions and a long projection for unbounded rules.
    years = []
    for component in calendar.subcomponents:
        for name in ("DTSTART", "DTEND", "RECURRENCE-ID"):
            if name in component:
                value = component.decoded(name)
                years.append(value.year)
                if isinstance(value, datetime) and value.fold:
                    # RFC local timestamps denote the first occurrence in a fold.
                    if name == "DTSTART" and "RRULE" in component:
                        raise ValueError("Ambiguous recurring local start")
                    del component[name]
                    component.add(name, value.astimezone(UTC))
        exdates = component.get("EXDATE", [])
        for exdate in exdates if isinstance(exdates, list) else [exdates]:
            years.extend(entry.dt.year for entry in exdate.dts)
        years.extend(x.year for x in component.get("RRULE", {}).get("UNTIL", []))
    first, last = max(1, min(years) - 1), min(9998, max(years) + 101)
    definitions = [zone_definition(name, first, last) for name in sorted(calendar.get_used_tzids())]
    calendar.subcomponents[:0] = definitions
    return calendar.to_ical()
