"""Full DAV resources, never isolated occurrence URLs."""

import sqlite3
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest
from icalendar import Calendar, Event

from .test_checkpoint import cli
from .test_series import create, restart
from .test_writes import NEW, ROOT, match, server

ZONE = ZoneInfo("America/Chicago")


def component(title="Master"):
    e = Event()
    e.add("uid", "external-5@example.net")
    e.add("dtstamp", datetime(2030, 1, 1, tzinfo=UTC))
    e.add("summary", title)
    e.add("description", "Notes, café")
    return e


def payload(*events):
    cal = Calendar()
    cal.add("prodid", "-//Test//EN")
    cal.add("version", "2.0")
    for e in events:
        cal.add_component(e)
    return cal.to_ical().decode()


def series():
    master = component()
    master.add("dtstart", datetime(2030, 3, 4, 9, tzinfo=ZONE))
    master.add("dtend", datetime(2030, 3, 4, 10, tzinfo=ZONE))
    master.add("rrule", {"freq": "weekly", "count": 5})
    master.add("exdate", datetime(2030, 3, 11, 9, tzinfo=ZONE))
    moved = component("Moved")
    moved.add("recurrence-id", datetime(2030, 3, 18, 9, tzinfo=ZONE))
    moved.add("dtstart", datetime(2030, 3, 19, 12, tzinfo=ZoneInfo("America/New_York")))
    moved.add("dtend", datetime(2030, 3, 19, 13, tzinfo=ZoneInfo("America/New_York")))
    return master, moved


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["point", "anniversary", "all_day"])
async def test_item(prepared, kind):
    e = component()
    e.add("x-schedule-kind", kind)
    e.add("dtstart", datetime(2030, 3, 11, 9, tzinfo=ZONE) if kind == "point" else date(2030, 3, 9))
    if kind == "all_day":
        e.add("dtend", date(2030, 3, 12))
    async with server(prepared) as call:
        await call(body=payload(e), condition=NEW, status=201)
        tag, body = await call("GET", status=200)
        assert "UID:external-5@example.net" in body
        if kind == "anniversary":
            assert "X-SCHEDULE-KIND:anniversary" in body
        else:
            assert "X-SCHEDULE-KIND:" not in body
        if kind == "all_day":
            assert "DTEND;VALUE=DATE:20300312" in body
        if kind == "anniversary":
            assert "RRULE:FREQ=YEARLY" in body
        await call(body=body.replace("Master", "Changed"), condition=match(tag), status=204)
        fresh, changed = await call("GET", status=200)
        assert restart(prepared, "lab")["phone-1.ics"] == (fresh, changed.encode())
        with sqlite3.connect(prepared / "schedule-agent.db") as conn:
            key = conn.execute("SELECT event_id FROM dav_identity").fetchone()[0]
        record = cli(prepared, "events", "get", key)["event"]
        assert record["kind"] == kind
        assert record["notes"] == "Notes, café"
        assert record["title"] == "Changed"
        wrong = component("Wrong UID")
        wrong["UID"] = "replacement@example.org"
        wrong.add("dtstart", datetime(2030, 3, 9, 11, tzinfo=UTC))
        wrong.add("dtend", datetime(2030, 3, 9, 12, tzinfo=UTC))
        await call(body=payload(wrong), condition=match(fresh), status=409)
        assert await call("GET", status=200) == (fresh, changed)
        await call("DELETE", condition=match(fresh), status=204)
        assert not restart(prepared, "lab")


@pytest.mark.asyncio
async def test_series(prepared):
    sibling = create(prepared, "Sibling", kind="all_day", start="2030-04-01", calendar_id="lab")
    async with server(prepared) as call:
        other = ROOT + sibling + ".ics"
        before = await call("GET", other, status=200)
        master, moved = series()
        await call(body=payload(master, moved), condition=NEW, status=201)
        tag, body = await call("GET", status=200)
        assert "EXDATE;TZID=America/Chicago:20300311T090000" in body
        assert "RECURRENCE-ID;TZID=America/Chicago:20300318T090000" in body
        await call(body=body.replace("Master", "Renamed"), condition=match(tag), status=204)
        fresh, new = await call("GET", status=200)
        assert "SUMMARY:Moved" in new
        assert restart(prepared, "lab")["phone-1.ics"] == (fresh, new.encode())
        await call(body=body, condition=match(tag), status=412)
        for invalid in [
            new.replace("COUNT=5", "COUNT=6"),
            new.replace(
                "END:VEVENT",
                "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Reminder\r\n"
                "TRIGGER:-PT15M\r\nEND:VALARM\r\nEND:VEVENT",
                1,
            ),
            new.replace("RECURRENCE-ID;", "RECURRENCE-ID;RANGE=THISANDFUTURE;"),
            payload(master, moved, moved),
            new.replace("20300318T090000", "20300311T090000"),
            new.replace("20300318T090000", "20300312T090000"),
        ]:
            assert await call(body=invalid, condition=match(fresh)) in (409, 422)
            assert await call("GET", status=200) == (fresh, new)
        del master["EXDATE"]
        # A client that submits just a changed master must not silently
        # reinstate cancelled dates or drop detached overrides.
        await call(body=payload(master), condition=match(fresh), status=409)
        assert await call("GET", status=200) == (fresh, new)
        master["SUMMARY"] = "Renamed"
        await call(body=payload(master), condition=match(fresh), status=204)
        restored, clean = await call("GET", status=200)
        assert "RECURRENCE-ID" not in clean
        assert "EXDATE" not in clean
        await call(body=payload(*series()), condition=match(restored), status=204)
        tag, body = await call("GET", status=200)
        await call("DELETE", condition=match(tag), status=204)
        await call("GET", status=404)
        assert await call("GET", other, status=200) == before


@pytest.mark.asyncio
async def test_exception_rollback_and_cancel(prepared):
    master, _ = series()
    del master["EXDATE"]
    async with server(prepared) as call:
        await call(body=payload(master), condition=NEW, status=201)
        tag, original = await call("GET", status=200)
        # Core will write the changed title, then the skip, then reject
        # this move because its recurrence identity is not in the series.
        invalid = (
            payload(*series())
            .replace("Master", "Rollback")
            .replace("20300318T090000", "20300312T090000")
        )
        await call(body=invalid, condition=match(tag), status=422)
        assert await call("GET", status=200) == (tag, original)
        with sqlite3.connect(prepared / "schedule-agent.db") as conn:
            assert conn.execute("SELECT title FROM event").fetchall() == [("Master",)]
            assert not conn.execute("SELECT * FROM excludeddate").fetchall()
            assert not conn.execute("SELECT * FROM modifiedinstance").fetchall()
        await call(body=payload(*series()), condition=match(tag), status=204)
        tag, old = await call("GET", status=200)
        await call(
            body=old.replace("SUMMARY:Moved", "SUMMARY:Revised"), condition=match(tag), status=204
        )
        tag, changed = await call("GET", status=200)
        assert "SUMMARY:Revised" in changed
        assert "EXDATE" in changed
        master.add("exdate", datetime(2030, 3, 18, 9, tzinfo=ZONE))
        await call(body=payload(master), condition=match(tag), status=204)
        tag, cancelled = await call("GET", status=200)
        assert "RECURRENCE-ID" not in cancelled
        assert "EXDATE;TZID=America/Chicago:20300318T090000" in cancelled
        assert "RRULE:FREQ=WEEKLY;COUNT=5" in cancelled
        with sqlite3.connect(prepared / "schedule-agent.db") as conn:
            assert conn.execute("SELECT count(*) FROM excludeddate").fetchone() == (1,)
            assert not conn.execute("SELECT * FROM modifiedinstance").fetchall()
        await call("DELETE", condition=match(tag), status=204)
        assert not restart(prepared, "lab")


@pytest.mark.asyncio
async def test_native_series_and_guarded_items(prepared):
    key = create(
        prepared,
        "Native",
        calendar_id="lab",
        start_time="2030-03-04T09:00:00-06:00",
        end_time="2030-03-04T10:00:00-06:00",
        rrule="FREQ=WEEKLY;COUNT=5",
    )
    point = create(
        prepared,
        "Repeater",
        calendar_id="lab",
        kind="point",
        start="2030-03-01T10:00:00-06:00",
        repeat="+1w",
    )
    async with server(prepared) as call:
        href = ROOT + key + ".ics"
        tag, body = await call("GET", href, status=200)
        await call(
            path=href, body=body.replace("COUNT=5", "COUNT=4"), condition=match(tag), status=204
        )
        assert cli(prepared, "events", "get", key)["event"]["rrule"] == "FREQ=WEEKLY;COUNT=4"
        href = ROOT + point + ".ics"
        tag, body = await call("GET", href, status=200)
        await call(
            path=href, body=body.replace("Repeater", "Edited"), condition=match(tag), status=409
        )
        assert await call("GET", href, status=200) == (tag, body)


@pytest.mark.asyncio
async def test_restore_complete_resource(prepared, tmp_path):
    async with server(prepared) as call:
        await call(body=payload(*series()), condition=NEW, status=201)
        tag, body = await call("GET", status=200)
    backup = tmp_path / "copy"
    restored = tmp_path / "isolated"
    cli(prepared, "backup", "create", str(backup))
    assert cli(prepared, "backup", "inspect", str(backup))["integrity"] == "ok"
    cli(restored, "backup", "restore", str(backup), "--apply")
    async with server(restored) as call:
        assert await call("GET", status=200) == (tag, body)
        await call("DELETE", condition=match(tag), status=204)
    assert not restart(restored, "lab")
    assert restart(prepared, "lab")["phone-1.ics"] == (tag, body.encode())
