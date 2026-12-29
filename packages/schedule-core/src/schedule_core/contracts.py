"""Public transport-independent scheduling contracts (schema version 1)."""

from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    Field,
    StrictBool,
    field_serializer,
    field_validator,
    model_validator,
)

from .participation import Address, Participation, Roster


def parse_calendar_date(value):
    """Resolve ISO strings before union coercion can discard a midnight time/offset."""
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return datetime.fromisoformat(value)
    return value


CalendarDate = Annotated[date | datetime, BeforeValidator(parse_calendar_date)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    @field_serializer("*", mode="wrap", when_used="json", check_fields=False)
    def serialize_datetime(self, value, handler):
        return value.isoformat() if isinstance(value, datetime) else handler(value)


class CalendarConfig(Contract):
    default_timezone: str = "UTC"
    log_level: Literal["INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    @field_validator("default_timezone")
    @classmethod
    def valid_zone(cls, value):
        ZoneInfo(value)
        return value


class DisplayAlarm(Contract):
    description: str = Field(min_length=1)
    repeat: int | None = Field(default=None, strict=True, gt=0, le=2147483647)
    interval_seconds: int | None = Field(default=None, strict=True, gt=0, le=86399)
    related: Literal["START", "END"] | None = None
    offset_seconds: int | None = Field(default=None, strict=True)
    absolute: datetime | None = None

    @model_validator(mode="after")
    def trigger(self) -> "DisplayAlarm":
        if (self.repeat is None) != (self.interval_seconds is None):
            raise ValueError("An alarm repeat and interval must be specified together")
        if self.absolute is not None:
            if (
                self.related
                or self.offset_seconds is not None
                or self.absolute.microsecond
                or self.absolute.tzinfo is None
            ):
                raise ValueError("Expected an absolute, whole-second trigger only")
            self.absolute = self.absolute.astimezone(UTC)
        elif self.related is None or self.offset_seconds is None:
            raise ValueError("Relative triggers need a reference and offset")
        return self


class EventProperties(Contract):
    created: datetime | None = None
    status: Literal["TENTATIVE", "CONFIRMED", "CANCELLED"] | None = None
    transparency: Literal["TRANSPARENT", "OPAQUE"] | None = None
    visibility: Literal["PUBLIC", "PRIVATE", "CONFIDENTIAL"] | None = None
    priority: int | None = Field(default=None, strict=True, ge=0, le=9)
    alarms: tuple[DisplayAlarm, ...] = ()

    @field_validator("created")
    @classmethod
    def client_created(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.utcoffset() is None or value.microsecond:
            raise ValueError("CREATED requires an offset and whole seconds")
        return value.astimezone(UTC)


class EventFields(Contract):
    all_day: StrictBool = False
    anniversary: StrictBool = False
    repeat: str | None = Field(default=None, pattern=r"^(?:\+\+|\.\+|\+)[1-9]\d*[dwmy]$")
    date_exclusions: tuple[date, ...] = ()
    rdates: tuple[datetime, ...] | None = None
    properties: EventProperties | None = None
    title: str = Field(min_length=1)
    start_time: CalendarDate
    end_time: CalendarDate | None = None
    time_zone: str = "UTC"
    location: str | None = None
    notes: str | None = None
    rrule: str | None = None
    participants: tuple[Participation, ...] = ()
    organizer: Address | None = None
    sequence: int = Field(default=0, strict=True, ge=0, le=2147483647)
    calendar_id: str = "primary"
    description: str | None = None

    @property
    def event_kind(self) -> str:
        if self.all_day:
            return "anniversary" if self.anniversary else "all_day"
        return "point" if self.end_time is None else "timed"

    @model_validator(mode="after")
    def validate_event(self):
        import re

        zone = ZoneInfo(self.time_zone)
        if self.rrule and any(
            int(v) <= 0 for v in re.findall(r"(?:INTERVAL|COUNT)=(-?\d+)", self.rrule.upper())
        ):
            raise ValueError("Recurrence COUNT and INTERVAL must be positive")
        if self.all_day:
            if type(self.start_time) is not date or (
                self.end_time is not None and type(self.end_time) is not date
            ):
                raise ValueError("All-day events require dates without times")
            if self.end_time is not None and self.end_time <= self.start_time:
                raise ValueError("Exclusive end must be after start")
            if self.rdates or (self.date_exclusions and not self.rrule):
                raise ValueError("Invalid DATE recurrence exceptions")
            if self.anniversary and (
                self.end_time
                or (self.repeat and not self.repeat.endswith("y"))
                or (self.rrule and "FREQ=YEARLY" not in self.rrule.upper())
            ):
                raise ValueError("Anniversaries are single-day yearly events")
            if self.rrule:
                if re.search(
                    r"BY(?:HOUR|MINUTE|SECOND)=|UNTIL=\d{8}T|FREQ=(?:HOURLY|MINUTELY|SECONDLY)",
                    self.rrule.upper(),
                ):
                    raise ValueError("Invalid date recurrence")
                rule = rrulestr(
                    self.rrule, dtstart=datetime.combine(self.start_time, datetime.min.time())
                )
                for day in self.date_exclusions:
                    member = datetime.combine(day, datetime.min.time())
                    if rule.before(member, inc=True) != member:
                        raise ValueError("Excluded day is not a series member")
            return self
        if self.anniversary or self.date_exclusions:
            raise ValueError("Anniversaries and DATE exclusions require all_day")
        for name in ("start_time", "end_time"):
            value = getattr(self, name)
            if value is None:
                continue
            if not isinstance(value, datetime):
                raise ValueError("Expected a date and time")
            if value.tzinfo is None:
                value = value.replace(tzinfo=zone)
            # Reject nonexistent wall times instead of moving a commitment silently.
            local = value.astimezone(zone)
            if local.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != local.replace(
                tzinfo=None
            ):
                raise ValueError(f"{name} is a nonexistent local time")
            setattr(self, name, value.astimezone(UTC))
        if self.end_time is not None and self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        if self.rdates:
            if (
                not self.end_time
                or not self.rrule
                or any(
                    t.tzinfo is None or t.microsecond or t < self.start_time for t in self.rdates
                )
            ):
                raise ValueError("RDATE requires a series and whole-second instants from DTSTART")
            self.rdates = tuple(sorted({t.astimezone(UTC) for t in self.rdates}))
        if self.rrule:
            rule = rrulestr(self.rrule, dtstart=self.start_time.astimezone(zone))
            # Finite bounded iteration is owned by the query service.
            if rule is None:
                raise ValueError("Invalid recurrence rule")
        return self


class EventCreateRequest(EventFields):
    @property
    def kind(self) -> str:
        return self.event_kind

    uid: str | None = None
    dtstamp: datetime | None = None


class EventPatchRequest(Contract):
    all_day: StrictBool | None = None
    anniversary: StrictBool | None = None
    repeat: str | None = None
    date_exclusions: tuple[date, ...] | None = None
    rdates: tuple[datetime, ...] | None = None
    properties: EventProperties | None = None
    title: str | None = None
    start_time: CalendarDate | None = None
    end_time: CalendarDate | None = None
    time_zone: str | None = None
    location: str | None = None
    notes: str | None = None
    rrule: str | None = None
    participants: tuple[Participation, ...] | None = None
    organizer: Address | None = None
    calendar_id: str | None = None
    description: str | None = None
    original_start_time: datetime | None = None

    @model_validator(mode="after")
    def validate_patch(self):
        required = {
            "title",
            "start_time",
            "all_day",
            "time_zone",
            "calendar_id",
            "participants",
        }
        for name in self.model_fields_set & required:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class ContactChannel(Contract):
    label: str | None = None
    preferred: StrictBool = False


class ContactPhone(ContactChannel):
    value: str


class ContactEmail(ContactChannel):
    value: EmailStr


class ContactFields(Contract):
    email: EmailStr | None = None
    phone: str | None = None
    notes: str | None = None
    emails: list[ContactEmail] = Field(default_factory=list)
    phones: list[ContactPhone] = Field(default_factory=list)

    @model_validator(mode="after")
    def preferred_slots(self):
        for field in ("email", "phone"):
            entries = getattr(self, field + "s")
            if field + "s" not in self.model_fields_set:
                continue
            if len({entry.value for entry in entries}) != len(entries):
                raise ValueError(f"Duplicate {field} value")
            if sum(entry.preferred for entry in entries) > 1:
                raise ValueError(f"Multiple preferred {field} values")
            entries.sort(key=lambda entry: not entry.preferred)
            if entries:
                entries[0] = entries[0].model_copy(update={"preferred": True})
            first = entries[0].value if entries else None
            if field in self.model_fields_set and getattr(self, field) != first:
                raise ValueError(f"Conflicting preferred {field}")
            setattr(self, field, first)
        return self


class ContactCreateRequest(ContactFields):
    name: str = Field(min_length=1)

    @model_validator(mode="after")
    def scalar_projection(self):
        # MCP shallow dumps include defaults. Keep them consistent without
        # marking a legacy import as an explicit replacement of the list.
        if self.email is not None and "emails" not in self.model_fields_set:
            self.emails[:] = [ContactEmail(value=self.email, preferred=True)]
        if self.phone is not None and "phones" not in self.model_fields_set:
            self.phones[:] = [ContactPhone(value=self.phone, preferred=True)]
        return self


class ContactPatchRequest(ContactFields):
    name: str | None = None

    @model_validator(mode="after")
    def valid_name(self):
        if "name" in self.model_fields_set and not self.name:
            raise ValueError("name cannot be empty or null")
        return self


class OccurrenceRef(Contract):
    series_id: UUID
    original_start: datetime


class EventDetail(EventFields):
    excluded_dates: tuple[CalendarDate, ...] = ()
    id: UUID
    uid: str
    dtstamp: datetime

    def roster(self) -> Roster:
        return Roster(
            uid=self.uid,
            sequence=self.sequence,
            dtstamp=self.dtstamp,
            organizer=self.organizer,
            participants=self.participants,
        )

    created_at: datetime | None = None
    updated_at: datetime | None = None
    occurrence: OccurrenceRef | None = None


class ContactDetail(ContactCreateRequest):
    id: UUID
    created_at: datetime | None = None
    updated_at: datetime | None = None


class FieldIssue(Contract):
    path: str
    message: str


class CommandError(Contract):
    code: str
    message: str
    issues: list[FieldIssue] = Field(default_factory=list)


class EventResult(Contract):
    schema_version: Literal[1] = 1
    success: Literal[True] = True
    event_id: UUID
    event: EventDetail | None = None


class EventsResult(Contract):
    schema_version: Literal[1] = 1
    success: Literal[True] = True
    count: int
    events: list[EventDetail]


class ContactResult(Contract):
    schema_version: Literal[1] = 1
    success: Literal[True] = True
    contact_id: UUID
    contact: ContactDetail | None = None


class ContactsResult(Contract):
    schema_version: Literal[1] = 1
    success: Literal[True] = True
    count: int
    contacts: list[ContactDetail]


class FailureResult(Contract):
    schema_version: Literal[1] = 1
    success: Literal[False] = False
    error: str
    problem: CommandError
    conflicts: list[EventDetail] = Field(default_factory=list)
