"""A change of DTSTART type must not replace the calendar resource."""

import json
import sqlite3

import pytest
from icalendar import Calendar

from .test_android_events import PATH, TIMES, calendar, event, primary  # noqa: F401
from .test_checkpoint import cli
from .test_writes import NEW, match

DAY = "DTSTART;VALUE=DATE:20310108\nDTEND;VALUE=DATE:20310109"
GROUP = """
RRULE:FREQ=YEARLY
CLASS:PRIVATE
DESCRIPTION:Public text
ORGANIZER:mailto:host@example.org
ATTENDEE:mailto:a@example.org
ATTENDEE:mailto:b@example.org
ATTENDEE:mailto:c@example.org
ATTENDEE:mailto:d@example.org
BEGIN:VALARM
ACTION:DISPLAY
TRIGGER:-PT15M
DESCRIPTION:Go
END:VALARM"""


@pytest.mark.asyncio
async def test_same_annual_resource(primary):
    data, call = primary
    await call(path=PATH, body=calendar(event(TIMES + GROUP)), condition=NEW, status=201)
    [original] = cli(data, "events", "list", "--definitions")["events"]
    linked, hidden = [
        cli(data, "contacts", "create", "--name", name)["contact_id"]
        for name in ("Linked", "PrivateOnly")
    ]
    people = original["participants"]
    people[0]["contact_id"] = linked
    people.append({"contact_id": hidden, "attendee": None})
    cli(
        data,
        "events",
        "update",
        original["id"],
        "--data",
        json.dumps({"participants": people, "notes": "hidden"}),
    )
    with sqlite3.connect(data / "schedule-agent.db") as db:
        identity = db.execute("SELECT rowid,id,uid,created_at FROM event").fetchall()
        roster = db.execute("SELECT id,contact_id FROM participant ORDER BY position").fetchall()
    for fields in (DAY, TIMES):
        tag, _ = await call("GET", PATH, status=200)
        await call(
            path=PATH, body=calendar(event(fields + GROUP)), condition=match(tag), status=204
        )
        latest, body = await call("GET", PATH, status=200)
        assert latest != tag and all(
            value not in body for value in ("hidden", linked, hidden, "PrivateOnly")
        )
        [component] = Calendar.from_ical(body).walk("VEVENT")
        assert len(component["ATTENDEE"]) == 4
        [row] = cli(data, "events", "list", "--definitions")["events"]
        assert row["notes"] == "hidden"
        assert row["all_day"] is (fields == DAY)
        for field in (
            "id",
            "uid",
            "participants",
            "organizer",
            "rrule",
            "description",
            "properties",
        ):
            assert row[field] == original[field]
        with sqlite3.connect(data / "schedule-agent.db") as db:
            assert db.execute("SELECT rowid,id,uid,created_at FROM event").fetchall() == identity
            assert (
                db.execute("SELECT id,contact_id FROM participant ORDER BY position").fetchall()
                == roster
            )
            assert db.execute("SELECT count(*) FROM schedule_item").fetchone() == (0,)


@pytest.mark.asyncio
async def test_conversion_cannot_erase_date_exceptions(primary):
    _, call = primary
    await call(
        path=PATH,
        body=calendar(event(DAY + "\nEXDATE;VALUE=DATE:20320108" + GROUP)),
        condition=NEW,
        status=201,
    )
    tag, body = await call("GET", PATH, status=200)
    await call(path=PATH, body=calendar(event(TIMES + GROUP)), condition=match(tag), status=409)
    assert await call("GET", PATH, status=200) == (tag, body)
