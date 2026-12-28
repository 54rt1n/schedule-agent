"""Exercise actual iCalendar bytes, independent of DB and public v1 commands."""

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from icalendar import Calendar, Event, vCalAddress
from pydantic import ValidationError
from schedule_core.contracts import ContactDetail, EventDetail
from schedule_core.db.dao import EventCreate, EventUpdate
from schedule_core.db.models.event import Event as StoredEvent
from schedule_core.db.models.event import Participant
from schedule_core.event.exporters.ical_exporter import ICalExporter
from schedule_core.exporting import render_ics
from schedule_core.interchange import parse_ics_file
from schedule_core.participation import (
    Address,
    Attendee,
    Participation,
    Roster,
    from_event,
    to_event,
)


def wire(component):
    calendar = Calendar()
    calendar.add("prodid", "-//Schedule tests//EN")
    calendar.add("version", "2.0")
    if "DTSTAMP" not in component:
        component.add("dtstamp", datetime(2030, 1, 1, tzinfo=UTC))
    start = datetime(2031, 1, 1, 12, tzinfo=UTC)
    if type(component.decoded("RECURRENCE-ID", None)) is date:
        start = start.date()
    component.add("dtstart", start)
    component.add("dtend", start + timedelta(days=1))
    component.add("summary", "Meeting")
    calendar.add_component(component)
    raw = calendar.to_ical()
    [parsed] = Calendar.from_ical(raw).walk("VEVENT")
    return raw, parsed


def test_imported_decline_keeps_public_revision_and_response():
    event = Event()
    event.add("uid", "external@example.org")
    event.add("sequence", 3)
    event.add("organizer", "mailto:host@example.org")
    event.add(
        "attendee",
        "mailto:guest@example.org",
        parameters={"CN": "Guest", "ROLE": "CHAIR", "PARTSTAT": "DECLINED", "RSVP": "FALSE"},
    )
    _, parsed = wire(event)
    roster = from_event(parsed)
    [guest] = roster.participants
    assert guest.contact_id is None
    assert guest.attendee == Attendee(
        address="mailto:guest@example.org",
        cn="Guest",
        role="CHAIR",
        partstat="DECLINED",
        rsvp=False,
    )
    _, out = wire(to_event(roster))
    assert str(out["UID"]) == "external@example.org"
    assert out["SEQUENCE"] == 3
    assert str(out["ORGANIZER"]) == "mailto:host@example.org"
    assert out["ATTENDEE"].params == parsed["ATTENDEE"].params
    assert from_event(out) == roster


def test_plain_recipient_file_and_both_exporters(tmp_path):
    event = Event()
    event.add("uid", "external@example.org")
    event.add("attendee", "mailto:guest@example.org")
    raw, _ = wire(event)
    path = tmp_path / "input.ics"
    path.write_bytes(raw)
    [(_, _, meta, request, _, _)] = parse_ics_file(path, "UTC")
    assert meta["ID"] == "external@example.org"
    assert request.participants == (
        Participation(attendee=Attendee(address="mailto:guest@example.org")),
    )
    detail = EventDetail(id=uuid4(), **request.model_dump())
    [out] = Calendar.from_ical(render_ics([detail], [], {})).walk("VEVENT")
    assert str(out["ATTENDEE"]) == "mailto:guest@example.org"
    assert str(out["UID"]) == request.uid == "external@example.org"
    assert from_event(out).participants == (
        Participation(attendee=Attendee(address="mailto:guest@example.org")),
    )

    row = StoredEvent(
        id=detail.id,
        title=detail.title,
        start_time=detail.start_time.replace(tzinfo=None),
        end_time=detail.end_time.replace(tzinfo=None),
        time_zone="UTC",
        uid=detail.uid,
        dtstamp=detail.dtstamp,
        participants=[
            Participant(position=i, **p.model_dump()) for i, p in enumerate(request.participants)
        ],
    )
    [legacy] = Calendar.from_ical(ICalExporter().export([row])).walk("VEVENT")
    assert str(legacy["ATTENDEE"]) == str(out["ATTENDEE"])
    assert from_event(legacy).participants == from_event(out).participants


@pytest.mark.parametrize(
    "recipient",
    [{"attendee": {"address": "mailto:outside@example.org"}}, {"contact_id": uuid4()}],
    ids=["address", "contact-reference"],
)
def test_rpc_dao_supported_fields_and_strict_roster_boundary(recipient):
    payload = {
        "participants": [recipient],
    }
    created = EventCreate.model_validate(
        dict(
            payload,
            title="Test",
            start_time="2031-01-01T11:00:00Z",
            end_time="2031-01-01T12:00:00Z",
            time_zone="UTC",
        )
    )
    assert created.participants == (Participation.model_validate(recipient),)
    updated = EventUpdate.model_validate({"id": uuid4(), "title": "Renamed"})
    assert updated.model_dump(exclude_unset=True) == {"id": updated.id, "title": "Renamed"}
    link = uuid4()
    structured = {"uid": "one", "participants": [{"contact_id": str(link)}]}
    assert Roster.model_validate(structured).participants == (Participation(contact_id=link),)
    with pytest.raises(ValidationError):
        Roster.model_validate({**structured, "participants": [{}]})


def test_scheduling_round_trip():

    person = ContactDetail(
        id=uuid4(),
        name="Private name",
        notes="Private notes",
        emails=[{"value": "first@example.org"}, {"value": "Chosen@example.org"}],
    )
    phone = ContactDetail(id=uuid4(), name="Phone only", phone="5551234")
    known = Attendee(
        address="mailto:" + person.emails[1].value,
        cn="Public, Éloïse",
        role="REQ-PARTICIPANT",
        partstat="ACCEPTED",
        rsvp=False,
    )
    outside = Attendee(
        address="MAILTO:guest@example.org",
        cn="Guest",
        role="OPT-PARTICIPANT",
        partstat="TENTATIVE",
        rsvp=True,
    )
    roster = Roster(
        uid="series@example.org",
        dtstamp=datetime(2029, 12, 15, tzinfo=UTC),
        sequence=4,
        recurrence_id=datetime(2031, 1, 1, 11, tzinfo=UTC),
        organizer=Address(address="mailto:owner@example.org", cn="Organizer"),
        participants=(
            Participation(contact_id=person.id, attendee=known),
            Participation(attendee=outside),
            Participation(contact_id=phone.id),
        ),
    )
    person = ContactDetail(
        id=person.id, name=person.name, notes=person.notes, email="changed@example.org"
    )
    assert person.email != known.address[7:]
    assert phone.phone is not None
    assert person.notes is not None
    raw, parsed = wire(to_event(roster))
    assert all(
        x.encode() not in raw
        for x in (
            str(person.id),
            str(phone.id),
            phone.phone,
            phone.name,
            person.name,
            person.notes,
            "first@example.org",
            "changed@example.org",
            "METHOD:",
            "CONTACT:",
            "DIR=",
            "BEGIN:PARTICIPANT",
            "X-",
        )
    )
    assert isinstance(parsed["ORGANIZER"], vCalAddress)
    assert parsed["ORGANIZER"].params == {"CN": "Organizer"}
    a, b = parsed["ATTENDEE"]
    assert str(a) == "mailto:Chosen@example.org"
    assert a.params == {
        "CN": "Public, Éloïse",
        "ROLE": "REQ-PARTICIPANT",
        "PARTSTAT": "ACCEPTED",
        "RSVP": "FALSE",
    }
    assert b.params["RSVP"] == "TRUE"
    assert b.params["PARTSTAT"] == "TENTATIVE"
    public = from_event(parsed)
    assert public == Roster(
        uid=roster.uid,
        dtstamp=roster.dtstamp,
        sequence=4,
        recurrence_id=roster.recurrence_id,
        organizer=roster.organizer,
        participants=(Participation(attendee=known), Participation(attendee=outside)),
    )
    assert wire(to_event(public))[0] == raw
    assert roster.participants[0].contact_id == person.id
    assert roster.participants[0].attendee == known
    assert Roster.model_validate_json(roster.model_dump_json()) == roster


def test_solo_and_private_link_have_same_bytes():

    solo = Roster(uid="solo", dtstamp=datetime(2030, 1, 1, tzinfo=UTC))
    private = Roster(uid="solo", participants=(Participation(contact_id=uuid4()),))
    raw, parsed = wire(to_event(solo))
    assert raw == wire(to_event(private))[0]
    assert "ATTENDEE" not in parsed
    assert "ORGANIZER" not in parsed
    assert from_event(parsed) == solo


def test_optional_parameters_and_zero_sequence():

    event = Event()
    event.add("uid", "id")
    event.add("sequence", 0)
    event.add("attendee", "mailto:unknown@example.org")
    event.add("recurrence-id", date(2030, 1, 2))
    _, parsed = wire(event)
    roster = from_event(parsed)
    assert roster.sequence == 0
    assert roster.recurrence_id == date(2030, 1, 2)
    [person] = roster.participants
    assert person.contact_id is None
    assert person.attendee.rsvp is None
    assert not to_event(roster)["ATTENDEE"].params


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"attendee": {"address": "contact:" + str(uuid4())}},
        {"attendee": {"address": "mailto:bad@example.org\r\nATTENDEE:foo"}},
        {"attendee": {"address": "mailto:a@example.org", "rsvp": "false"}},
        {"attendee": {"address": "mailto:a@example.org", "role": "ADMIN"}},
        {"attendee": {"address": "mailto:a@example.org", "cn": "bad\nname"}},
        {"attendee": {"address": "mailto:a@example.org", "partstat": "COMPLETED"}},
        {"contact_id": uuid4(), "notes": "secret"},
    ],
)
def test_invalid_participation(fields):

    with pytest.raises(ValidationError):
        Participation.model_validate(fields)


@pytest.mark.parametrize(
    "line",
    [
        "ATTENDEE:contact:123",
        'ATTENDEE;DIR="https://example.org/card":mailto:a@example.org',
        "ATTENDEE;RSVP=MAYBE:mailto:a@example.org",
        "ORGANIZER;CN=A:mailto:a@example.org\r\nORGANIZER:mailto:b@example.org",
        "RECURRENCE-ID;RANGE=THISANDFUTURE:20300101T120000Z",
        "RECURRENCE-ID;VALUE=DATE:20300101T120000Z",
        "ATTENDEE:mailto:a@example.org\r\nATTENDEE:MAILTO:a@EXAMPLE.ORG",
        "CONTACT:Private",
        "SEQUENCE:-1",
        "DTSTAMP:20300101T010101",
        "BEGIN:PARTICIPANT\r\nUID:other\r\nPARTICIPANT-TYPE:SPEAKER\r\nEND:PARTICIPANT",
    ],
)
def test_reject_unsupported_wire(line):

    event = Event.from_ical(f"BEGIN:VEVENT\r\nUID:meeting\r\n{line}\r\nEND:VEVENT\r\n")
    with pytest.raises(ValueError, match=r".+"):
        from_event(event)


def test_midnight_utc_is_not_date():

    instant = datetime(2031, 1, 1, tzinfo=UTC)
    roster = Roster(uid="id", recurrence_id=instant)
    assert Roster.model_validate_json(roster.model_dump_json()).recurrence_id == instant


def test_unlink_or_remove_recipient_independently():

    key = uuid4()
    guest = Attendee(address="mailto:a@example.org")
    linked = Roster(uid="one", participants=(Participation(contact_id=key, attendee=guest),))
    unlinked = Roster(uid="one", participants=(Participation(attendee=guest),))
    private = Roster(uid="one", participants=(Participation(contact_id=key),))
    assert to_event(linked).to_ical() == to_event(unlinked).to_ical()
    assert "ATTENDEE" not in to_event(private)
    assert private.participants[0].contact_id == key
    with pytest.raises(ValidationError):
        Roster(uid="one", organizer=guest)
    with pytest.raises(ValidationError):
        Roster.model_validate({"uid": "one", "participant_identifiers": ["a@example.org"]})
