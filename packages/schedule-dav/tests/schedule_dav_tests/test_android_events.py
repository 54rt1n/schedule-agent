"""Authenticated primary writes, including Core reload and stale replacements."""

import json
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from icalendar import Calendar
from schedule_core.calendar_service import list_events
from schedule_dav.binding import Binding, database_id
from schedule_dav.prepare import provision
from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession

from .test_checkpoint import cli
from .test_profile_open import mcp, reject
from .test_writes import NEW, match, server

PATH = "/primary/mobile.ics"
TIMES = "DTSTART:20310108T120000Z\nDTEND:20310108T130000Z"


def event(fields: str, title: str = "Lunch") -> str:
    return f"BEGIN:VEVENT\nUID:phone@example.org\nDTSTAMP:20310101T010000Z\nSUMMARY:{title}\n{fields}\nEND:VEVENT"


def calendar(*events: str) -> str:
    return "\r\n".join(
        (
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Phone//EN",
            *(e.replace("\n", "\r\n") for e in events),
            "END:VCALENDAR",
            "",
        )
    )


@pytest_asyncio.fixture
async def primary(tmp_path):
    data = tmp_path / "data"
    cli(data, "init", "--timezone", "America/Chicago")
    pin = database_id(data / "schedule-agent.db")
    await provision(data, pin)
    binding = await Binding.open(data, pin, "primary", calendar_writes=True)
    async with server(data, binding=binding) as call:
        yield data, call


@pytest.mark.asyncio
async def test_public_properties_and_alarms(primary):
    data, call = primary
    fields = r"""DTSTART;TZID=America/Chicago:20310308T120000
DURATION:PT24H
DESCRIPTION:one\ntwo\, three\; four\\five
LOCATION:East\, Room 1
STATUS:TENTATIVE
TRANSP:TRANSPARENT
CLASS:CONFIDENTIAL
PRIORITY:4
BEGIN:VALARM
ACTION:DISPLAY
TRIGGER:-PT15M
DESCRIPTION:Go
END:VALARM
BEGIN:VALARM
ACTION:DISPLAY
TRIGGER;RELATED=END:PT5M
DESCRIPTION:Finish
END:VALARM
BEGIN:VALARM
ACTION:DISPLAY
TRIGGER;VALUE=DATE-TIME:20310308T170000Z
DESCRIPTION:Absolute
END:VALARM"""
    await call(path=PATH, body=calendar(event(fields)), condition=NEW, status=201)
    tag, body = await call("GET", PATH, status=200)
    [obj] = Calendar.from_ical(body).walk("VEVENT")
    assert obj.decoded("DTEND").isoformat() == "2031-03-09T13:00:00-05:00"
    assert str(obj["DESCRIPTION"]) == "one\ntwo, three; four\\five"
    assert str(obj["LOCATION"]) == "East, Room 1"
    assert [a["TRIGGER"].to_ical() for a in obj.walk("VALARM")] == [
        b"-PT15M",
        b"PT5M",
        b"20310308T170000Z",
    ]
    assert obj.walk("VALARM")[1]["TRIGGER"].params["RELATED"] == "END"
    await call(
        path=PATH,
        body=body.replace("ACTION:DISPLAY", "ACTION:EMAIL"),
        condition=match(tag),
        status=422,
    )
    assert await call("GET", PATH, status=200) == (tag, body)
    await call(path=PATH, body=body.replace("Lunch", "Edited"), condition=match(tag), status=204)
    [row] = cli(data, "events", "list", "--definitions")["events"]
    assert row["title"] == "Edited"
    props = row["properties"]
    assert (props["status"], props["transparency"], props["visibility"], props["priority"]) == (
        "TENTATIVE",
        "TRANSPARENT",
        "CONFIDENTIAL",
        4,
    )
    assert len(props["alarms"]) == 3
    async with mcp(data) as invoke:
        result = await invoke("update_event", id=row["id"], patch={"location": "Office"})
        assert result["event"]["properties"] == props
    tag, latest = await call("GET", PATH, status=200)
    assert "LOCATION:Office" in latest
    await call(path=PATH, body=calendar(event(TIMES)), condition=match(tag), status=409)
    assert await call("GET", PATH, status=200) == (tag, latest)


@pytest.mark.asyncio
async def test_roster_update(primary):
    data, call = primary
    group = (
        TIMES
        + """
ORGANIZER;CN=Host:mailto:host@example.org
ATTENDEE;ROLE=CHAIR;RSVP=TRUE;PARTSTAT=ACCEPTED:mailto:a@example.org
ATTENDEE;RSVP=FALSE;ROLE=OPT-PARTICIPANT;PARTSTAT=TENTATIVE:mailto:b@example.org"""
    )
    await call(path=PATH, body=calendar(event(group)), condition=NEW, status=201)
    tag, body = await call("GET", PATH, status=200)
    await call(
        path=PATH, body=body.replace("TENTATIVE", "DECLINED"), condition=match(tag), status=204
    )
    await call(path=PATH, body=body, condition=match(tag), status=412)
    [row] = cli(data, "events", "list", "--definitions")["events"]
    assert row["organizer"]["cn"] == "Host"
    first, second = row["participants"]
    assert first["attendee"]["role"] == "CHAIR"
    assert second["attendee"]["partstat"] == "DECLINED"
    assert second["attendee"]["rsvp"] is False
    assert not any(p["contact_id"] for p in row["participants"])


@pytest.mark.asyncio
async def test_alarm_zero_repeat_and_atomic_refusal(primary):
    _, call = primary
    alarm = "BEGIN:VALARM\nACTION:DISPLAY\nDESCRIPTION:Ping\nTRIGGER:PT0S\nDURATION:PT15M\nREPEAT:2\nEND:VALARM"
    payload = calendar(event(TIMES + "\n" + alarm))
    for invalid in (payload.replace("REPEAT:2\r\n", ""), payload.replace("REPEAT:2", "REPEAT:0")):
        await call(path=PATH, body=invalid, condition=NEW, status=422)
    await call(path=PATH, body=payload, condition=NEW, status=201)
    tag, body = await call("GET", PATH, status=200)
    [alarm] = Calendar.from_ical(body).walk("VALARM")
    assert alarm["REPEAT"] == 2
    assert alarm.decoded("DURATION").total_seconds() == 900
    assert alarm.decoded("TRIGGER").total_seconds() == 0
    await call(path=PATH, body=body.replace("Lunch", "Edit"), condition=match(tag), status=204)


@pytest.mark.asyncio
async def test_bound_guest_edit_keeps_later_private_links(primary):
    data, call = primary
    group = TIMES + "\nATTENDEE;RSVP=TRUE;PARTSTAT=TENTATIVE:mailto:a@example.org"
    await call(path=PATH, body=calendar(event(group)), condition=NEW, status=201)
    tag, body = await call("GET", PATH, status=200)
    [row] = cli(data, "events", "list", "--definitions")["events"]
    linked, hidden = [
        cli(data, "contacts", "create", "--name", name)["contact_id"]
        for name in ("PrivateLink", "PrivateOnly")
    ]
    people = [
        {"contact_id": hidden, "attendee": None},
        {"contact_id": linked, "attendee": row["participants"][0]["attendee"]},
    ]
    cli(data, "events", "update", row["id"], "--data", json.dumps({"participants": people}))
    assert await call("GET", PATH, status=200) == (tag, body)
    await call(
        path=PATH, body=body.replace("TENTATIVE", "ACCEPTED"), condition=match(tag), status=204
    )
    tag, body = await call("GET", PATH, status=200)
    assert all(s not in body for s in [linked, hidden, "PrivateLink", "PrivateOnly"])
    await call("DELETE", PATH, condition=match(tag), status=409)
    await call(
        path=PATH,
        body=body.replace("a@example.org", "b@example.org"),
        condition=match(tag),
        status=409,
    )
    people[1]["attendee"]["partstat"] = "ACCEPTED"
    assert cli(data, "events", "get", row["id"])["event"]["participants"] == people


@pytest.mark.asyncio
async def test_repeat_alarm_loss(primary):
    _, call = primary
    alarm = "\nBEGIN:VALARM\nACTION:DISPLAY\nDESCRIPTION:Go\nTRIGGER:-PT5M\nREPEAT:3\nDURATION:PT1M\nEND:VALARM"
    await call(path=PATH, body=calendar(event(TIMES + alarm)), condition=NEW, status=201)
    tag, body = await call("GET", PATH, status=200)
    assert "REPEAT:3" in body
    assert "DURATION:PT1M" in body
    flattened = body.replace("REPEAT:3\r\n", "").replace("DURATION:PT1M\r\n", "")
    await call(path=PATH, body=flattened, condition=match(tag), status=409)
    assert await call("GET", PATH, status=200) == (tag, body)
    await call(
        path=PATH, body=body.replace("REPEAT:3", "REPEAT:2"), condition=match(tag), status=204
    )
    assert "REPEAT:2" in (await call("GET", PATH, status=200))[1]


@pytest.mark.asyncio
async def test_rule_and_class_loss_rejected(primary):
    _, call = primary
    for rule in ("FREQ=MONTHLY;BYMONTHDAY=0", "FREQ=DAILY;COUNT=0", "FREQ=WEEKLY;BYDAY=1MO"):
        await call(
            path=PATH, body=calendar(event(TIMES + "\nRRULE:" + rule)), condition=NEW, status=422
        )
        await call("GET", PATH, status=404)
    protected = calendar(event(TIMES + "\nCLASS:PRIVATE\nPRIORITY:2"))
    await call(path=PATH, body=protected, condition=NEW, status=201)
    tag, body = await call("GET", PATH, status=200)
    for field in ("CLASS:PRIVATE", "PRIORITY:2"):
        await call(
            path=PATH, body=body.replace(field + "\r\n", ""), condition=match(tag), status=409
        )
        assert await call("GET", PATH, status=200) == (tag, body)


@pytest.mark.asyncio
async def test_recurrence_write(primary):
    _, call = primary
    base = event(TIMES + "\nRRULE:FREQ=WEEKLY;BYDAY=WE,FR;COUNT=8\nEXDATE:20310110T120000Z")
    moved = event(
        "RECURRENCE-ID:20310115T120000Z\nDTSTART:20310115T140000Z\nDURATION:PT1H", "Moved"
    )
    cancelled = event("RECURRENCE-ID:20310117T120000Z\nDTSTART:20310117T120000Z\nSTATUS:CANCELLED")
    await call(path=PATH, body=calendar(base, moved, cancelled), condition=NEW, status=201)
    tag, body = await call("GET", PATH, status=200)
    master, override = Calendar.from_ical(body).walk("VEVENT")
    assert len(master["EXDATE"]) == 2
    assert override.decoded("RECURRENCE-ID").hour == 12
    assert override.decoded("DTSTART").hour == 14
    await call(
        path=PATH, body=body.replace("Lunch", "Series edit"), condition=match(tag), status=204
    )
    await call("DELETE", PATH, condition=match(tag), status=412)
    tag, body = await call("GET", PATH, status=200)
    assert "Series edit" in body
    assert "Moved" in body
    await call("DELETE", PATH, condition=match(tag), status=204)
    await call("GET", PATH, status=404)


@pytest.mark.asyncio
async def test_calendar_dates(primary):
    data, call = primary
    fields = "DTSTART;VALUE=DATE:20310108\nDURATION:P3D\nDESCRIPTION:Holiday\nRRULE:FREQ=YEARLY;COUNT=3\nCLASS:PRIVATE"
    await call(path=PATH, body=calendar(event(fields)), condition=NEW, status=201)
    tag, body = await call("GET", PATH, status=200)
    assert "DTEND;VALUE=DATE:20310111" in body
    assert "DESCRIPTION:Holiday" in body
    await call(path=PATH, body=body.replace("Holiday", "Trip"), condition=match(tag), status=204)
    [row] = cli(data, "events", "list", "--definitions")["events"]
    assert row["kind"] == "all_day"
    assert row["description"] == "Trip"
    assert row["properties"]["visibility"] == "PRIVATE"


@pytest.mark.asyncio
async def test_timed_exclusion_identities(primary):
    data, call = primary
    base = event(
        "DTSTART;TZID=America/Chicago:20310308T120000\nDTEND;TZID=America/Chicago:20310308T130000"
        "\nRRULE:FREQ=DAILY;COUNT=5\nEXDATE;TZID=America/Chicago:20310311T120000,20310308T120000"
    )
    moved = event(
        "RECURRENCE-ID:20310309T170000Z\nDTSTART:20310309T190000Z\nDTEND:20310309T200000Z"
    )
    await call(path=PATH, body=calendar(base, moved), condition=NEW, status=201)
    expected = ["2031-03-08T18:00:00Z", "2031-03-11T17:00:00Z"]
    [row] = cli(data, "events", "list", "--definitions")["events"]
    assert row["excluded_dates"] == expected
    reject(data, "events", "update", row["id"], "--data", '{"excluded_dates":[]}')
    assert cli(data, "events", "get", row["id"])["event"]["excluded_dates"] == expected
    async with mcp(data) as invoke:
        [definition] = (await invoke("query_schedule", view="definitions"))["events"]
        assert definition["excluded_dates"] == expected
        result = await invoke("update_event", id=row["id"], patch={"location": "Office"})
        assert result["event"]["excluded_dates"] == expected


@pytest.mark.asyncio
async def test_exclusions_batched(primary):
    data, call = primary
    for day in (8, 9, 10):
        start = f"203101{day:02}T120000Z"
        fields = f"DTSTART:{start}\nDURATION:PT1H\nRRULE:FREQ=WEEKLY;COUNT=2\nEXDATE:{start}"
        await call(
            path=f"/primary/day{day}.ics",
            body=calendar(event(fields)).replace("phone@", f"day{day}@"),
            condition=NEW,
            status=201,
        )
    binding = await Binding.open(data, database_id(data / "schedule-agent.db"), "primary")
    queries = []

    def trace(_conn, _cursor, statement, *_args):
        if "excludeddate" in statement.lower():
            queries.append(statement)

    try:
        sa_event.listen(binding.engine.sync_engine, "before_cursor_execute", trace)
        async with AsyncSession(binding.engine) as session:
            rows = await list_events(session, definitions=True)
        assert [r.excluded_dates for r in rows] == [
            (datetime(2031, 1, day, 12, tzinfo=UTC),) for day in (8, 9, 10)
        ]
        assert len(queries) == 1
    finally:
        await binding.engine.dispose()


@pytest.mark.asyncio
async def test_client_created_survives_edits(primary):
    data, call = primary
    created = "CREATED:20240101T010000Z"
    for invalid in (created[:-1], created + "\n" + created):
        await call(
            path=PATH, body=calendar(event(TIMES + "\n" + invalid)), condition=NEW, status=422
        )
    fields = (
        TIMES
        + "\n"
        + created
        + "\nPRIORITY:4\nRRULE:FREQ=MONTHLY;BYDAY=2WE;COUNT=3\nEXDATE:20310108T120000Z"
    )
    await call(path=PATH, body=calendar(event(fields)), condition=NEW, status=201)
    tag, body = await call("GET", PATH, status=200)
    assert created in body.splitlines()
    edit = body.replace(created + "\r\n", "").replace("Lunch", "Edited")
    await call(path=PATH, body=edit, condition=match(tag), status=204)
    [row] = cli(data, "events", "list", "--definitions")["events"]
    stamp = datetime(2024, 1, 1, 1, tzinfo=UTC)
    assert datetime.fromisoformat(row["properties"]["created"]) == stamp
    assert datetime.fromisoformat(row["created_at"]) != stamp
    async with mcp(data) as invoke:
        [definition] = (await invoke("query_schedule", view="definitions"))["events"]
        assert definition["properties"] == row["properties"]
        result = await invoke("update_event", id=row["id"], patch={"location": "Second"})
        assert result["event"]["properties"] == row["properties"]
    _, latest = await call("GET", PATH, status=200)
    assert created in latest.splitlines()
    assert "LOCATION:Second" in latest
    cli(data, "events", "update", row["id"], "--title", "Final")
    _, latest = await call("GET", PATH, status=200)
    assert created in latest.splitlines()
    assert "SUMMARY:Final" in latest


@pytest.mark.asyncio
async def test_created_is_series_metadata(primary):
    _, call = primary
    base = event(TIMES + "\nRRULE:FREQ=DAILY;COUNT=3")
    cancelled = event(
        "RECURRENCE-ID:20310109T120000Z\nDTSTART:20310109T120000Z\nSTATUS:CANCELLED\nCREATED:20240101T010000Z"
    )
    await call(path=PATH, body=calendar(base, cancelled), condition=NEW, status=422)
    await call(path=PATH, body=calendar(base), condition=NEW, status=201)
    _, body = await call("GET", PATH, status=200)
    assert "CREATED:" not in body


@pytest.mark.asyncio
async def test_recurrence_set(primary):
    data, call = primary
    monthly = (
        TIMES
        + "\nSEQUENCE:3\nRRULE:FREQ=MONTHLY;BYDAY=2WE;COUNT=3\nRDATE:20310109T120000Z\nEXDATE:20310108T120000Z"
    )
    await call(path=PATH, body=calendar(event(monthly)), condition=NEW, status=201)
    tag, body = await call("GET", PATH, status=200)
    assert "RDATE:20310109T120000Z" in body
    assert "SEQUENCE:3" in body
    await call(path=PATH, body=body.replace("Lunch", "Later"), condition=match(tag), status=204)
    dates = "DTSTART;VALUE=DATE:20310101\nDTEND;VALUE=DATE:20310102\nRRULE:FREQ=DAILY;INTERVAL=2;COUNT=5\nEXDATE;VALUE=DATE:20310103,20310105\nEXDATE;VALUE=DATE:20310109"
    other = PATH.replace("mobile", "dates")
    await call(
        path=other,
        body=calendar(event(dates)).replace("phone@", "dates@"),
        condition=NEW,
        status=201,
    )
    tag, body = await call("GET", other, status=200)
    assert "EXDATE;VALUE=DATE" in body
    await call(path=other, body=body.replace("Lunch", "Dates"), condition=match(tag), status=204)
    events = cli(
        data, "events", "list", "--start", "2031-01-01T00:00:00Z", "--end", "2031-02-01T00:00:00Z"
    )["events"]
    assert [row["occurrence_start"][:10] for row in events if row["title"] == "Dates"] == [
        "2031-01-01",
        "2031-01-07",
    ]
    assert [row["start_time"][:10] for row in events if row["title"] == "Later"] == ["2031-01-09"]
