"""Trusted Core roster and public calendar projection. Never sends invitations.

Map only the identity and participation slice of one VEVENT. Never replace an
existing event with this projection: dates, content and alarms belong to callers.
"""

import re
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from email_validator import validate_email
from icalendar import Event, vCalAddress
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationInfo,
    field_validator,
    model_validator,
)


def _text(value: str) -> str:
    if not value.strip() or re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError("Expected nonblank single-line text")
    return value


Text = Annotated[str, AfterValidator(_text)]


class _Value(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Address(_Value):
    address: Text
    cn: Text | None = None

    @field_validator("address")
    @classmethod
    def mailbox(cls, value: str) -> str:
        # Narrow, literal MAILTO subset. Never normalize a saved recipient,
        # resolve a contact token, interpret a URI query or check DNS.
        if not re.fullmatch(r"(?i:mailto):[a-zA-Z0-9._+~-]+@[a-zA-Z0-9.-]+", value):
            raise ValueError("Expected a simple MAILTO calendar address")
        validate_email(value[7:], check_deliverability=False)
        return value


class Attendee(Address):
    role: Literal["CHAIR", "REQ-PARTICIPANT", "OPT-PARTICIPANT", "NON-PARTICIPANT"] | None = None
    partstat: Literal["NEEDS-ACTION", "ACCEPTED", "DECLINED", "TENTATIVE", "DELEGATED"] | None = (
        None
    )
    rsvp: StrictBool | None = None


class Participation(_Value):
    contact_id: UUID | None = Field(default=None, repr=False)
    attendee: Attendee | None = None

    @model_validator(mode="after")
    def meaningful(self) -> "Participation":
        if self.contact_id is None and self.attendee is None:
            raise ValueError("A participation needs a local contact or an attendee")
        return self


class Roster(_Value):
    uid: Text
    dtstamp: datetime | None = None
    sequence: StrictInt | None = Field(default=None, ge=0, le=2147483647)
    recurrence_id: date | datetime | None = None
    organizer: Address | None = None
    participants: tuple[Participation, ...] = ()

    @field_validator("recurrence_id", "dtstamp", mode="before")
    @classmethod
    def temporal_identity(cls, value: object, info: ValidationInfo) -> object:
        if isinstance(value, str):
            value = date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
        if value is None or (info.field_name == "recurrence_id" and type(value) is date):
            return value
        if (
            not isinstance(value, datetime)
            or value.utcoffset() != timedelta(0)
            or value.microsecond
        ):
            raise ValueError("Expected whole-second UTC timestamp or DATE recurrence identity")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def unambiguous(self) -> "Roster":
        if isinstance(self.organizer, Attendee):
            raise ValueError("Organizer cannot carry attendee parameters")  # noqa: TRY004 - Pydantic validation
        seen = set()
        linked = set()
        for person in self.participants:
            if person.contact_id is not None:
                if person.contact_id in linked:
                    raise ValueError("Duplicate contact in roster")
                linked.add(person.contact_id)
            if person.attendee is not None:
                local, domain = person.attendee.address[7:].split("@")
                key = (local, domain.lower())
                if key in seen:
                    raise ValueError("Duplicate attendee address")
                seen.add(key)
        return self


def _wire(person: Address) -> vCalAddress:
    value = vCalAddress(person.address)
    if person.cn is not None:
        value.params["CN"] = person.cn
    if isinstance(person, Attendee):
        if person.role is not None:
            value.params["ROLE"] = person.role
        if person.partstat is not None:
            value.params["PARTSTAT"] = person.partstat
        if person.rsvp is not None:
            value.params["RSVP"] = "TRUE" if person.rsvp else "FALSE"
    return value


def to_event(roster: Roster) -> Event:
    """Start a fresh component. No links, contact lookups, inferred CN or METHOD."""
    event = Event()
    event.add("uid", roster.uid)
    if roster.dtstamp is not None:
        event.add("dtstamp", roster.dtstamp)
    if roster.sequence is not None:
        event.add("sequence", roster.sequence)
    if roster.recurrence_id is not None:
        event.add("recurrence-id", roster.recurrence_id)
    if roster.organizer is not None:
        event.add("organizer", _wire(roster.organizer))
    for person in roster.participants:
        if person.attendee is not None:
            event.add("attendee", _wire(person.attendee))
    return event


def _address(value: vCalAddress, *, organizer: bool = False) -> Address:
    if not isinstance(value, vCalAddress):
        raise ValueError("Expected a calendar address")  # noqa: TRY004 - invalid wire data
    params = value.params
    allowed = {"CN"} if organizer else {"CN", "ROLE", "PARTSTAT", "RSVP"}
    if set(params) - allowed or not all(isinstance(item, str) for item in params.values()):
        raise ValueError("Unsupported address parameters")
    if organizer:
        return Address(address=str(value), cn=params.get("CN"))
    rsvp = params.get("RSVP")
    if rsvp not in (None, "TRUE", "FALSE"):
        raise ValueError("Unsupported RSVP")
    return Attendee(
        address=str(value),
        cn=params.get("CN"),
        role=params.get("ROLE"),
        partstat=params.get("PARTSTAT"),
        rsvp=None if rsvp is None else rsvp == "TRUE",
    )


def from_event(event: Event) -> Roster:
    """Read public data only. Never use this unlinked view as a replacement patch."""
    if not isinstance(event, Event) or event.errors or "UID" not in event:
        raise ValueError("Expected a parsed VEVENT with UID")
    if "CONTACT" in event or event.walk("PARTICIPANT"):
        raise ValueError("Unsupported public contact or participant information")
    if any(
        isinstance(event.get(key), list)
        for key in ("UID", "SEQUENCE", "DTSTAMP", "ORGANIZER", "RECURRENCE-ID")
    ):
        raise ValueError("Duplicate singleton property")
    for key in ("UID", "SEQUENCE", "DTSTAMP"):
        if key in event and event[key].params:
            raise ValueError("Unsupported identity parameters")
    recurrence = event.get("RECURRENCE-ID")
    if recurrence is not None:
        kind = "DATE" if type(recurrence.dt) is date else "DATE-TIME"
        if (
            set(recurrence.params) - {"VALUE"}
            or recurrence.params.get("VALUE", "DATE-TIME") != kind
        ):
            raise ValueError("Unsupported or mismatched recurrence identity parameters")
    guests = event.get("ATTENDEE", [])
    if not isinstance(guests, list):
        guests = [guests]
    return Roster(
        uid=str(event["UID"]),
        dtstamp=event.decoded("DTSTAMP", None),
        sequence=event.get("SEQUENCE"),
        recurrence_id=event.decoded("RECURRENCE-ID", None),
        organizer=_address(event["ORGANIZER"], organizer=True) if "ORGANIZER" in event else None,
        participants=tuple(Participation(attendee=_address(guest)) for guest in guests),
    )
