"""Prove public edits by reloading SQLite, not counting SQL calls."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from schedule_core import calendar_service as core
from schedule_core.db.dao import EventCreate, EventUpdate, TimeRange
from schedule_core.db.strategies.get_events_in_range import GetEventsInRangeStrategy
from schedule_core.db.strategies.update_event import UpdateEventStrategy
from schedule_core.event.date_utils import DateUtils

pytestmark = pytest.mark.asyncio
RULE = "FREQ=WEEKLY;COUNT=4"
SECOND = datetime(2024, 10, 14, 10)


async def seed(db, rule=RULE):
    async with db.get_session(writer=True) as session:
        event = await core.create_event(
            session,
            EventCreate(
                title="Meeting",
                notes="Standard",
                start_time="2024-10-07T10:00Z",
                end_time="2024-10-07T11:00Z",
                rrule=rule,
                participants=[{"attendee": {"address": "mailto:a@example.org"}}],
            ),
        )
        await session.commit()
        return event


@pytest.mark.parametrize("rule", [None, RULE])
async def test_edit_fields(db_service, rule):
    old = await seed(db_service, rule)
    fields = {"title": "New", "location": "Room Y"}
    if not rule:
        fields["notes"] = "New Notes"
    updated = await UpdateEventStrategy(db_service).execute(EventUpdate(id=old.id, **fields))
    async with db_service.get_session() as session:
        saved = core.detail(await core.get_event(session, old.id))
    assert updated == saved
    assert saved.title == "New"
    assert saved.location == "Room Y"
    assert saved.notes == ("Standard" if rule else "New Notes")
    assert saved.rrule == rule
    assert saved.sequence == 1
    assert saved.updated_at > old.updated_at
    for key in ("uid", "participants", "start_time", "end_time", "time_zone"):
        assert getattr(saved, key) == getattr(old, key)


@pytest.mark.parametrize("existing", [True, False])
async def test_move_occurrence(db_service, existing):
    old = await seed(db_service)
    strategy = UpdateEventStrategy(db_service)
    fields = dict(id=old.id, original_start_time=SECOND)
    if existing:
        first = await strategy.execute(EventUpdate(**fields, location="Room Z"))
        assert first.start_time == SECOND.replace(tzinfo=UTC)
        async with db_service.get_session() as session:
            previous = (await core.get_event(session, old.id)).modified_instances[0].id
    else:
        fields["location"] = "Room Z"
    changed = await strategy.execute(
        EventUpdate(
            **fields,
            title="Moved",
            start_time="2024-10-14T10:30",
            end_time="2024-10-14T11:30",
            time_zone="America/New_York",
        )
    )
    assert changed.occurrence.original_start == SECOND.replace(tzinfo=UTC)
    assert changed.uid == old.uid
    async with db_service.get_session() as session:
        row = await core.get_event(session, old.id)
        assert row.sequence == changed.sequence == (2 if existing else 1)
        [item] = row.modified_instances
        if existing:
            assert item.id == previous
        assert item.event_id == old.id
        assert item.title == "Moved"
        assert item.original_date == SECOND
        assert item.location == "Room Z"
        assert item.start_time == datetime(2024, 10, 14, 14, 30)
        assert item.end_time == datetime(2024, 10, 14, 15, 30)
        assert item.time_zone == "America/New_York"


async def test_update_event_not_found(db_service):
    assert (
        await UpdateEventStrategy(db_service).execute(EventUpdate(id=uuid4(), title="Absent"))
        is None
    )


async def test_change_series_time_without_exceptions(db_service):
    old = await seed(db_service)
    updated = await UpdateEventStrategy(db_service).execute(
        EventUpdate(id=old.id, start_time="2024-10-07T09:30Z", end_time="2024-10-07T10:30Z")
    )
    async with db_service.get_session() as session:
        saved = core.detail(await core.get_event(session, old.id))
    assert saved == updated
    assert (saved.uid, saved.participants, saved.rrule) == (old.uid, old.participants, RULE)
    assert saved.sequence == old.sequence + 1
    rows = await GetEventsInRangeStrategy(db_service, DateUtils()).execute(
        TimeRange(start_time="2024-10-01T00:00Z", end_time="2024-11-01T00:00Z")
    )
    assert [(row.start_time, row.end_time) for row in rows] == [
        (datetime(2024, 10, day, 9, 30), datetime(2024, 10, day, 10, 30))
        for day in (7, 14, 21, 28)
    ]


async def test_anchor_with_exceptions_rejected(db_service):
    old = await seed(db_service)
    strategy = UpdateEventStrategy(db_service)
    await strategy.execute(EventUpdate(id=old.id, original_start_time=SECOND, title="Exception"))
    with pytest.raises(ValueError, match="Restore series exceptions"):
        await strategy.execute(EventUpdate(id=old.id, start_time="2024-10-07T09:30Z"))
    async with db_service.get_session() as session:
        row = await core.get_event(session, old.id)
        assert row.sequence == 1
        assert core.utc(row.start_time) == old.start_time
        assert row.modified_instances[0].title == "Exception"


async def test_instance_on_non_recurring(db_service):
    old = await seed(db_service, None)
    with pytest.raises(ValueError, match="requires a recurring event"):
        await UpdateEventStrategy(db_service).execute(
            EventUpdate(id=old.id, original_start_time=SECOND, title="Invalid")
        )


async def test_range_keeps_roster(db_service):
    old = await seed(db_service)
    events = await GetEventsInRangeStrategy(db_service, DateUtils()).execute(
        TimeRange(start_time=old.start_time, end_time="2024-11-01T00:00Z")
    )
    assert len(events) == 4
    for event in events:
        assert core.detail(event).participants == old.participants
        assert event.uid == old.uid
    async with db_service.get_session() as session:
        assert core.detail(await core.get_event(session, old.id)) == old
