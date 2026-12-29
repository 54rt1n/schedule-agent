"""Read real Core data in independent interpreters; no HTTP listener or Hermes."""

import asyncio
import base64
import hashlib
import json
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID

import pytest
from icalendar import Calendar
from schedule_core.interchange import parse_ics_file
from schedule_dav.binding import Binding, database_id
from schedule_dav.engine import Reader


async def inspect_collection(data: Path, calendar: str) -> dict:
    binding = await Binding.open(data, database_id(data / "schedule-agent.db"), calendar)
    try:
        backend = Reader(calendar, await binding.snapshot())
        result = {}
        for href, resource in backend.collection.members():
            body = b"".join(await resource.get_body())
            result[href] = [await resource.get_etag(), base64.b64encode(body).decode()]
        return result
    finally:
        await binding.engine.dispose()


if __name__ == "__main__":
    sys.stdout.write(json.dumps(asyncio.run(inspect_collection(Path(sys.argv[1]), sys.argv[2]))))
else:
    from .test_checkpoint import ZONE, cli


def restart(data, calendar="primary"):
    raw = subprocess.check_output([sys.executable, "-I", __file__, data, calendar], timeout=30)
    return {href: (tag, base64.b64decode(body)) for href, (tag, body) in json.loads(raw).items()}


def create(data, title, **fields):
    payload = json.dumps({"title": title, **fields})
    return cli(data, "events", "create", "--data", payload)["event_id"]


def change(data, uid, original, **fields):
    action = "update" if fields else "delete"
    args = ["--data", json.dumps(fields)] if fields else []
    cli(data, "events", action, uid, "--scope", "occurrence", "--occurrence", original, *args)


def decode(tmp_path, resources, uid):
    tag, body = resources[f"{uid}.ics"]
    assert tag == f'"{hashlib.sha256(body).hexdigest()}"'
    cal = Calendar.from_ical(body)
    events = cal.walk("VEVENT")
    assert {str(e["UID"]) for e in events} == {uid}
    assert not cal.walk("VTODO")
    path = tmp_path / f"{uid}.ics"
    path.write_bytes(body)
    [(_, _, props, record, excluded, modified)] = list(parse_ics_file(path, "UTC"))
    assert props["ID"] == uid
    assert not isinstance(record, Exception), record
    assert record.time_zone == ZONE
    return cal, events, record, excluded, modified


@pytest.mark.asyncio
async def test_weekly_series_isolation_and_restart(tmp_path):
    data = tmp_path / "series"
    cli(data, "init", "--timezone", ZONE)
    uid = create(
        data,
        "Weekly",
        start_time="2030-03-04T09:00:00-06:00",
        end_time="2030-03-04T10:00:00-06:00",
        rrule="FREQ=WEEKLY;COUNT=5",
        notes="Notes, café",
        description="Separate",
        participants=[{"attendee": {"address": f"mailto:{name}@example.org"}} for name in "ba"],
    )
    sibling = create(data, "Unrelated", kind="point", start="2030-03-05T11:00:00-06:00")
    cli(data, "calendars", "create", "--id", "other", "--name", "Other")
    other_id = create(data, "Separate", kind="all_day", start="2030-03-01", calendar_id="other")
    other = restart(data, "other")
    assert set(other) == {f"{other_id}.ics"}
    change(data, uid, "2030-03-11T14:00:00Z")
    original = "2030-03-18T14:00:00Z"
    change(
        data,
        uid,
        original,
        title="Moved",
        time_zone="America/New_York",
        start_time="2030-03-19T12:00:00-04:00",
        end_time="2030-03-19T13:00:00-04:00",
        location="Remote",
        notes="Exception",
    )
    before = restart(data)
    assert set(before) == {f"{uid}.ics", f"{sibling}.ics"}
    assert restart(data) == before
    cal, (master, moved), record, excluded, modified = decode(tmp_path, before, uid)
    assert {str(z["TZID"]) for z in cal.walk("VTIMEZONE")} == {ZONE, "America/New_York"}
    assert master["DTSTART"].params["TZID"] == ZONE
    assert master.decoded("DTSTART").astimezone(UTC) == datetime(2030, 3, 4, 15, tzinfo=UTC)
    assert master["RRULE"]["COUNT"] == [5]
    assert record.notes == "Notes, café"
    assert record.description == "Separate"
    assert [p.attendee.address for p in record.participants] == [
        "mailto:b@example.org",
        "mailto:a@example.org",
    ]
    assert excluded == [datetime(2030, 3, 11, 14, tzinfo=UTC)]
    assert moved["RECURRENCE-ID"].params["TZID"] == ZONE
    assert moved["DTSTART"].params["TZID"] == "America/New_York"
    assert "RRULE" not in moved
    assert modified[0].original_start == datetime.fromisoformat(original)
    assert modified[0].event.start_time == datetime(2030, 3, 19, 16, tzinfo=UTC)
    assert modified[0].event.notes == "Exception"
    assert modified[0].event.location == "Remote"
    change(data, uid, original, title="Edited only this occurrence")
    after = restart(data)
    assert after[f"{uid}.ics"][0] != before[f"{uid}.ics"][0]
    assert after[f"{sibling}.ics"] == before[f"{sibling}.ics"]
    assert restart(data, "other") == other
    assert b"Edited only this occurrence" in after[f"{uid}.ics"][1]
    change(data, uid, original)
    _, events, _, skipped, overrides = decode(tmp_path, restart(data), uid)
    assert len(events) == 1
    assert len(skipped) == 2
    assert not overrides
    binding = await Binding.open(data, database_id(data / "schedule-agent.db"), "primary")
    try:
        assert len(await binding.snapshot(UUID(sibling))) == 1
        assert await binding.snapshot(UUID(other_id)) == []
        targeted = Reader("primary", await binding.snapshot(UUID(uid)))
        complete = Reader("primary", await binding.snapshot())
        path = f"/primary/{uid}.ics"
        one = targeted.get_resource(path)
        [(href, many)] = complete.get_resources([path])
        assert href == path
        assert await one.get_body() == await many.get_body()
        assert await one.get_etag() == await many.get_etag()
    finally:
        await binding.engine.dispose()


def test_item_roundtrips_and_task_separation(tmp_path):
    data = tmp_path / "items"
    cli(data, "init", "--timezone", ZONE)
    day = create(data, "Stay", kind="all_day", start="2030-03-09", end="2030-03-12")
    ann = create(data, "Yearly", kind="anniversary", start="2000-11-04")
    point = create(data, "Point", kind="point", start="2030-03-10T10:30:00-05:00", repeat="+1w")
    cli(data, "tasks", "create", "--title", "Private task")
    create(
        data, "Not selected", kind="point", start="2030-03-09T09:00:00-06:00", calendar_id="other"
    )
    resources = restart(data)
    assert restart(data) == resources
    assert set(resources) == {f"{uid}.ics" for uid in [day, ann, point]}
    _, (stay,), record, _, _ = decode(tmp_path, resources, day)
    assert stay.decoded("DTSTART") == date(2030, 3, 9)
    assert stay.decoded("DTEND") == date(2030, 3, 12)
    assert record.kind == "all_day"
    assert record.all_day and record.end_time == date(2030, 3, 12)
    _, (yearly,), record, _, _ = decode(tmp_path, resources, ann)
    assert record.kind == "anniversary"
    assert yearly["RRULE"]["FREQ"] == ["YEARLY"]
    assert yearly.decoded("DTSTART") == date(2000, 11, 4)
    cal, (appt,), record, _, _ = decode(tmp_path, resources, point)
    assert "DTEND" not in appt
    assert record.kind == "point"
    assert record.repeat == "+1w"
    assert record.end_time is None
    assert record.start_time.astimezone(UTC) == datetime(2030, 3, 10, 15, 30, tzinfo=UTC)
    assert str(cal.walk("VTIMEZONE")[0]["TZID"]) == ZONE
