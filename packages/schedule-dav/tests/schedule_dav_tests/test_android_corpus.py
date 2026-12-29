"""Synthetic Android and standards cases over authenticated TLS, CLI and stdio MCP."""

import asyncio
import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from icalendar import Calendar, Event, vRecur
from schedule_dav.binding import Binding, database_id
from schedule_dav.prepare import provision

from .test_checkpoint import ZONE, cli
from .test_profile_open import mcp
from .test_protocol import ROOT, C, D, properties, query, responses
from .test_writes import NEW, match, server

FIXTURES = Path(__file__).with_name("android_fixtures")
CASES = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))["cases"]
PRIVATE = "private-note-not-for-the-phone"


@dataclass
class Snapshot:
    resources: dict[str, tuple[str, str]]
    definitions: dict[str, dict]
    agenda: list[dict]


def definitions(data: Path) -> dict[str, dict]:
    events = cli(data, "events", "list", "--definitions")["events"]
    by_id = {e["id"]: e for e in events}
    assert len(by_id) == len(events) == len(CASES)
    return by_id


async def snapshot(data: Path, call: Any) -> Snapshot:
    _, xml = await call("REPORT", ROOT, body=query(), status=207)
    assert PRIVATE not in xml
    rows = responses(xml)
    assert set(rows) == {ROOT + name for name in CASES}
    resources = {}
    for name in CASES:
        path = ROOT + name
        props = properties(rows[path])
        tag, body = await call("GET", path, status=200)
        assert tag
        assert props[D + "getetag"].text == tag
        assert props[C + "calendar-data"].text.replace("\r\n", "\n") == body.replace("\r\n", "\n")
        assert PRIVATE not in body
        resources[name] = tag, body
    agenda = cli(
        data, "events", "list", "--start", "2026-01-01T00:00:00Z", "--end", "2037-01-01T00:00:00Z"
    )["events"]
    return Snapshot(resources, definitions(data), agenda)


async def exercise(data: Path) -> list[Snapshot]:
    cli(data, "init", "--timezone", ZONE)
    pin = database_id(data / "schedule-agent.db")
    await provision(data, pin)
    binding = await Binding.open(data, pin, "primary", calendar_writes=True)
    async with server(data, binding=binding) as call:
        for name in CASES:
            path = ROOT + name
            payload = (FIXTURES / name).read_bytes().decode("utf-8")
            await call(path=path, body=payload, condition=NEW, auth=False, status=401)
            await call(path=path, body=payload, condition=NEW, status=201)
            await call(path=path, body=payload, condition=NEW, status=412)
        original = await snapshot(data, call)
        for name, (tag, body) in original.resources.items():
            path = ROOT + name
            injected = body.replace("SUMMARY:", f"X-PRIVATE-MARKER:{PRIVATE}\r\nSUMMARY:", 1)
            _, error = await call(path=path, body=injected, condition=match(tag), status=422)
            assert PRIVATE not in error
            assert await call("GET", path, status=200) == (tag, body)
            edited = body.replace("SUMMARY:", "SUMMARY:Phone ", 1)
            await call(path=path, body=edited, condition=match(tag), status=204)
            await call(path=path, body=body, condition=match(tag), status=412)
            await call("DELETE", path, condition=match(tag), status=412)
        phone = await snapshot(data, call)

    # With DAV stopped, change the same titles and add hidden notes via Core.
    async with mcp(data) as invoke:
        result = await invoke("query_schedule", view="definitions", resource="events")
        assert result["count"] == len(CASES)
        assert {row["id"]: row for row in result["events"]} == phone.definitions
        for uid, row in phone.definitions.items():
            patch = {"title": "Core " + row["title"], "notes": PRIVATE}
            await invoke("update_event", id=uid, patch=patch)
    winners = definitions(data)
    binding = await Binding.open(data, pin, "primary", calendar_writes=True)
    async with server(data, binding=binding) as call:
        for name, (old, body) in phone.resources.items():
            path = ROOT + name
            offline = body.replace("SUMMARY:Phone ", "SUMMARY:Offline ", 1)
            await call(path=path, body=offline, condition=match(old), status=412)
            await call("DELETE", path, condition=match(old), status=412)
            tag, latest = await call("GET", path, status=200)
            # Even a fresh validator cannot authorize losing private data.
            for method, payload in (("PUT", latest), ("DELETE", "")):
                _, refused = await call(
                    method, path, body=payload, condition=match(tag), status=409
                )
                assert PRIVATE not in refused
            assert await call("GET", path, status=200) == (tag, latest)
        core = await snapshot(data, call)
        assert core.definitions == winners
        for method, path, payload in (("REPORT", ROOT, query()), ("GET", ROOT + "text.ics", "")):
            _, denied = await call(method, path, body=payload, auth=False, status=401)
            assert PRIVATE not in denied
            assert "VCALENDAR" not in denied

    binding = await Binding.open(data, pin, "primary", calendar_writes=True)
    async with server(data, binding=binding) as call:
        assert await snapshot(data, call) == core
    return [original, phone, core]


@pytest.fixture(scope="module")
def corpus(tmp_path_factory: pytest.TempPathFactory) -> list[Snapshot]:
    assert set(CASES) == {p.name for p in FIXTURES.glob("*.ics")}
    assert len(CASES) == len({case["uid"] for case in CASES.values()}) == 12
    # The suite's function-scoped dav_login runs after this module fixture.
    with pytest.MonkeyPatch.context() as env:
        env.setenv("SCHEDULE_DAV_USERNAME", "casey@example.org")
        return asyncio.run(exercise(tmp_path_factory.mktemp("android") / "data"))


def when(value: str) -> date | datetime:
    return datetime.fromisoformat(value) if "T" in value else date.fromisoformat(value)


def multiple(event: Event, key: str) -> list:
    value = event.get(key, [])
    return value if isinstance(value, list) else [value]


def bag(records: list[dict]) -> Counter:
    return Counter(tuple(sorted(record.items())) for record in records)


def check_people(event: Event, row: dict, case: dict) -> None:
    assert event.get("ORGANIZER") == case.get("organizer")
    organizer = row.get("organizer")
    assert (organizer and organizer["address"]) == case.get("organizer")
    wire = []
    for guest in multiple(event, "ATTENDEE"):
        params = guest.params
        wire.append(
            {
                "uri": str(guest),
                "cn": params.get("CN"),
                "role": params.get("ROLE", "REQ-PARTICIPANT"),
                "partstat": params.get("PARTSTAT", "NEEDS-ACTION"),
                "rsvp": params.get("RSVP", "FALSE") == "TRUE",
            }
        )
    core = []
    for person in row.get("participants", []):
        assert person["contact_id"] is None
        guest = person["attendee"]
        core.append(
            {
                "uri": guest["address"],
                "cn": guest["cn"],
                "role": guest["role"] or "REQ-PARTICIPANT",
                "partstat": guest["partstat"] or "NEEDS-ACTION",
                "rsvp": guest["rsvp"],
            }
        )
    assert bag(wire) == bag(case.get("guests", [])) == bag(core)


def check_alarms(event: Event, props: dict, case: dict) -> None:
    wire = []
    for alarm in event.walk("VALARM"):
        assert not {"REPEAT", "DURATION"}.intersection(alarm)
        value = {"action": str(alarm["ACTION"]), "description": str(alarm["DESCRIPTION"])}
        trigger = alarm.decoded("TRIGGER")
        if isinstance(trigger, timedelta):
            value.update(
                related=alarm["TRIGGER"].params.get("RELATED", "START"),
                seconds=trigger.total_seconds(),
            )
        else:
            value.update(at=trigger)
        wire.append(value)
    core = []
    for alarm in props.get("alarms", []):
        assert alarm["repeat"] is None
        assert alarm["interval_seconds"] is None
        value = {"action": "DISPLAY", "description": alarm["description"]}
        if alarm["absolute"] is not None:
            value.update(at=when(alarm["absolute"]))
        else:
            value.update(related=alarm["related"], seconds=alarm["offset_seconds"])
        core.append(value)
    expected = [a | {"at": when(a["at"])} if "at" in a else a for a in case.get("alarms", [])]
    assert bag(wire) == bag(expected) == bag(core)


def check_series(
    event: Event, moves: list[Event], row: dict, agenda: list[dict], case: dict
) -> None:
    if "rrule" in case:
        assert event["RRULE"] == vRecur.from_ical(case["rrule"]) == vRecur.from_ical(row["rrule"])
    else:
        assert "RRULE" not in event
        assert row["rrule"] is None
    exclusions = [when(s) for s in case.get("exdates", [])]
    moved = []
    for change in case.get("exceptions", []):
        if change.get("status") == "CANCELLED":
            exclusions.append(when(change["recurrence_id"]))
        else:
            moved.append(change)
    inclusions = [when(s) for s in case.get("rdates", [])]
    for key, expected in (("EXDATE", exclusions), ("RDATE", inclusions)):
        assert sorted(d.dt for prop in multiple(event, key) for d in prop.dts) == sorted(expected)
    if row["kind"] == "all_day":
        assert sorted(map(when, row["excluded_dates"])) == sorted(exclusions)
        starts = [date.fromisoformat(e["occurrence_start"][:10]) for e in agenda]
    else:
        assert sorted(map(when, row["rdates"] or [])) == sorted(inclusions)
        starts = [when(e["start_time"]) for e in agenda]
    assert starts == [when(s) for s in case.get("occurrences", [case["start"]])]
    for move, change in zip(moves, moved, strict=True):
        original = when(change["recurrence_id"])
        assert move.decoded("RECURRENCE-ID") == original
        [item] = [e for e in agenda if when(e["occurrence"]["original_start"]) == original]
        assert move.decoded("DTSTART") == when(change["start"]) == when(item["start_time"])
        assert move.decoded("DTEND") == when(change["end"]) == when(item["end_time"])
        assert move["SUMMARY"] == change["summary"] == item["title"]
        assert move["LOCATION"] == change["location"] == item["location"]


@pytest.mark.parametrize("name", CASES)
def test_android_corpus(corpus: list[Snapshot], name: str) -> None:
    case = CASES[name]
    assert len({stage.resources[name][0] for stage in corpus}) == 3
    [initial] = [row for row in corpus[0].definitions.values() if row["title"] == case["summary"]]
    identity = initial["id"]
    for revision, stage in enumerate(corpus):
        row = stage.definitions[identity]
        _, body = stage.resources[name]
        calendar = Calendar.from_ical(body)
        events = calendar.walk("VEVENT")
        [event] = [e for e in events if "RECURRENCE-ID" not in e]
        moves = [e for e in events if "RECURRENCE-ID" in e]
        assert all(e["UID"] == case["uid"] for e in events)
        if "local_self" in case:
            assert case["local_self"] not in body
        assert row["calendar_id"] == "primary"
        assert row["notes"] == (PRIVATE if revision == 2 else None)
        title = ("", "Phone ", "Core Phone ")[revision] + case["summary"]
        assert event["SUMMARY"] == title == row["title"]
        start, end = when(case["start"]), when(case["end"])
        assert event.decoded("DTSTART") == start
        assert event.decoded("DTEND") == end
        if "duration_seconds" in case:
            assert (end - start).total_seconds() == case["duration_seconds"]
        if case.get("all_day"):
            assert row["kind"] == "all_day"
            assert (row["start"], row["end"]) == (case["start"], case["end"])
        else:
            assert row["kind"] == "timed"
            assert row["uid"] == case["uid"]
            assert (when(row["start_time"]), when(row["end_time"])) == (start, end)
            assert event.get("SEQUENCE", 0) == case.get("sequence", 0) + revision == row["sequence"]
        if "tzid" in case:
            assert event["DTSTART"].params["TZID"] == case["tzid"] == row["time_zone"]
            assert case["tzid"] in {str(zone["TZID"]) for zone in calendar.walk("VTIMEZONE")}
        for key in ("location", "description"):
            assert event.get(key) == case.get(key) == row[key]
        props = row["properties"] or {}
        for key, field in (
            ("status", "status"),
            ("transp", "transparency"),
            ("class", "visibility"),
            ("priority", "priority"),
        ):
            assert event.get(key) == case.get(key) == props.get(field)
        check_people(event, row, case)
        check_alarms(event, props, case)
        check_series(event, moves, row, [e for e in stage.agenda if e["id"] == identity], case)
