"""One trusted roster through real installed CLI, MCP, file export and DAV."""

import json
from datetime import datetime
from uuid import UUID

import pytest
from aiohttp.web import HTTPConflict
from icalendar import Calendar
from schedule_dav.binding import Binding, database_id
from schedule_dav.engine import CalendarObject
from schedule_dav.writes import editable
from sqlalchemy.ext.asyncio import AsyncSession

from .test_checkpoint import cli
from .test_profile_open import DB, mcp, reject


@pytest.mark.asyncio
async def test_roster(tmp_path):
    data = tmp_path / "a"
    other = tmp_path / "b"
    for path in (data, other):
        cli(path, "init")
    foreign = cli(other, "contacts", "create", "--name", "Foreign")["contact_id"]
    alex = cli(
        data,
        "contacts",
        "create",
        "--name",
        "PrivateAlex",
        "--email",
        "work@example.org",
        "--notes",
        "Secret",
    )["contact_id"]
    phone = cli(data, "contacts", "create", "--name", "PrivatePat", "--phone", "555-1111")[
        "contact_id"
    ]
    guest = {
        "address": "mailto:work@example.org",
        "cn": "Alex",
        "role": "REQ-PARTICIPANT",
        "partstat": "ACCEPTED",
        "rsvp": False,
    }
    outside = {
        "attendee": {
            "address": "mailto:lee@example.org",
            "role": "OPT-PARTICIPANT",
            "partstat": "NEEDS-ACTION",
            "rsvp": True,
        }
    }
    people = [{"contact_id": alex, "attendee": guest}, outside, {"contact_id": phone}]
    event = {
        "kind": "timed",
        "title": "Meeting",
        "start_time": "2031-01-07T10:00:00Z",
        "end_time": "2031-01-07T11:00:00Z",
        "participants": people,
        "organizer": {"address": "mailto:sam@example.org", "cn": "Sam"},
    }
    event["participants"] = [
        {"contact": "work@example.org", "attendee": guest},
        outside,
        {"contact": "PrivatePat"},
    ]
    async with mcp(data) as call:
        result = await call("create_event", event=event)
        assert result["success"], result
        key = result["event_id"]

    def get():
        return cli(data, "events", "get", key)["event"]

    def patch(**fields):
        return cli(data, "events", "update", key, "--data", json.dumps(fields))["event"]

    async def dav(*, protected=False):
        binding = await Binding.open(data, database_id(data / DB), "primary")
        try:
            [row] = await binding.snapshot(UUID(key))
            resource = CalendarObject(row)
            if protected:
                async with AsyncSession(binding.engine) as session:
                    with pytest.raises(HTTPConflict):
                        await editable(session, resource)
            return resource
        finally:
            await binding.engine.dispose()

    first = get()
    assert first["participants"][0] == people[0]
    assert first["participants"][2]["contact_id"] == phone
    assert first["sequence"] == 0
    original = await dav(protected=True)
    cli(data, "contacts", "update", alex, "--email", "changed@example.org")
    assert (await dav()).body == original.body
    async with mcp(data) as call:
        result = await call("update_event", id=key, patch={"title": "Updated"})
        assert result["success"], result
    after = get()
    for selector in (
        "contact:" + alex,
        "work@example.org",
        "contact:" + phone,
        "contact:PrivateAlex",
        "contact:changed@example.org",
    ):
        assert [
            e["id"]
            for e in cli(data, "events", "list", "--definitions", "--participant", selector)[
                "events"
            ]
        ] == [key]
    assert after["participants"] == first["participants"]
    assert after["sequence"] == 1
    public = await dav()
    assert public.etag != original.etag
    file = tmp_path / "public.ics"
    cli(data, "export", "--format", "ics", "--output", str(file))
    for body in (file.read_bytes(), public.body):
        for private in (
            alex,
            phone,
            "PrivateAlex",
            "PrivatePat",
            "Secret",
            "555-1111",
            "changed@example.org",
            "METHOD:",
        ):
            assert private.encode() not in body
        [component] = Calendar.from_ical(body).walk("VEVENT")
        assert str(component["UID"]) == key
        assert int(component["SEQUENCE"]) == 1
        assert component.decoded("DTSTAMP") == datetime.fromisoformat(after["dtstamp"])
        assert str(component["ORGANIZER"]) == "mailto:sam@example.org"
        a, b = component["ATTENDEE"]
        assert str(a) == guest["address"]
        assert a.params["PARTSTAT"] == "ACCEPTED"
        assert b.params["PARTSTAT"] == "NEEDS-ACTION"
        assert b.params["RSVP"] == "TRUE"
    cli(other, "contacts", "create", "--name", "Match", "--email", "work@example.org")
    cli(other, "import", str(file), "--format", "ics", "--apply")
    copy = cli(other, "events", "get", key)["event"]
    assert [p["contact_id"] for p in copy["participants"]] == [None, None]
    assert copy["participants"][0]["attendee"] == guest
    for field in ("organizer", "uid", "sequence", "dtstamp"):
        assert copy[field] == after[field]
    reject(data, "import", str(file), "--format", "ics", "--apply")
    assert get() == after
    reject(data, "contacts", "delete", alex)
    cli(data, "contacts", "create", "--name", "PrivatePat")
    for bad in [
        [{"contact": "PrivatePat"}],
        [{"contact": "Foreign"}],
        [{"contact": "Private"}],
        [{"contact": "unknown@example.org"}],
        [{"contact": "PrivateAlex", "contact_id": phone}],
        [{"contact": "PrivateAlex"}, {"contact": "changed@example.org"}],
        [*people, {"contact_id": foreign}],
        [outside, outside],
        [{}],
        None,
        [{"contact_id": alex}, {"contact_id": alex}],
    ]:
        reject(
            data,
            "events",
            "update",
            key,
            "--data",
            json.dumps({"title": "Wrong", "participants": bad}),
        )
        assert get() == after
    unlinked = patch(participants=[{"attendee": guest}, outside])
    assert unlinked["participants"][0]["contact_id"] is None
    assert unlinked["sequence"] == 1
    assert (await dav()).etag == public.etag
    assert (
        cli(data, "events", "list", "--definitions", "--participant", "contact:" + alex)["events"]
        == []
    )
    linked_only = patch(participants=[{"contact": "privatealex"}, outside])
    assert linked_only["participants"][0] == {"contact_id": alex, "attendee": None}
    assert linked_only["sequence"] == 2
    assert b"work@example.org" not in (await dav()).body
    private_only = patch(participants=[{"contact_id": phone}], organizer=None)
    assert private_only["participants"][0]["attendee"] is None
    hidden = await dav(protected=True)
    assert b"ATTENDEE" not in hidden.body
    assert b"ORGANIZER" not in hidden.body
    assert patch(participants=[])["participants"] == []
    assert (await dav()).body == hidden.body
    cli(data, "contacts", "delete", phone)
    cli(
        data,
        "contacts",
        "update",
        alex,
        "--data",
        json.dumps({"emails": [{"value": "changed@example.org"}, {"value": "second@example.org"}]}),
    )
    cli(
        data,
        "events",
        "participants",
        "set",
        key,
        "--participants",
        '[{"contact":"second@example.org"}]',
    )
    assert get()["participants"] == [{"contact_id": alex, "attendee": None}]
    assert (await dav()).body == hidden.body
