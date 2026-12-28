"""Create strategy and Core share one transactionally persisted roster."""

from datetime import datetime

import pytest
import pytest_asyncio
from schedule_core.calendar_service import detail, get_event, list_events
from schedule_core.contracts import CalendarConfig
from schedule_core.core.exceptions import ConflictError, DatabaseError
from schedule_core.db.dao import EventCreate
from schedule_core.db.strategies.create_event import CreateEventStrategy
from schedule_core.db.strategies.get_events_in_range import GetEventsInRangeStrategy
from schedule_core.event.conflict_resolver import ConflictResolver
from schedule_core.event.date_utils import DateUtils
from schedule_core.profile import open_profile
from sqlalchemy import event


@pytest_asyncio.fixture
async def strategy(tmp_path):
    db = await open_profile(tmp_path / "schedule-agent.db", create=CalendarConfig())
    dates = DateUtils()
    try:
        yield CreateEventStrategy(
            db, dates, ConflictResolver(dates), GetEventsInRangeStrategy(db, dates)
        )
    finally:
        await db.close()


def meeting(**fields):
    return EventCreate(
        title="Planning",
        start_time=datetime(2024, 6, 1, 10),
        end_time=datetime(2024, 6, 1, 11),
        time_zone="America/New_York",
        location="Strategy Conf Room",
        **fields,
    )


@pytest.mark.asyncio
async def test_create_event_simple(strategy):
    saved = await strategy.execute(meeting())
    assert saved.start_time == datetime(2024, 6, 1, 14)
    assert saved.end_time == datetime(2024, 6, 1, 15)
    assert saved.time_zone == "America/New_York"
    assert saved.location == "Strategy Conf Room"
    assert saved.rrule is None
    assert saved.notes is None
    assert saved.participants == []
    assert saved.created_at is not None
    assert saved.updated_at is not None
    async with strategy.db_service.get_session() as session:
        assert detail(await get_event(session, saved.id)) == detail(saved)


@pytest.mark.asyncio
async def test_create_event_with_participants(strategy):
    request = meeting(
        uid="external@example.org",
        sequence=7,
        dtstamp="2024-05-01T10:00:00Z",
        organizer={"address": "mailto:host@example.org"},
        participants=[
            {"attendee": {"address": "mailto:" + addr, "partstat": state}}
            for addr, state in [
                ("alice@example.com", "ACCEPTED"),
                ("bob@test.org", "DECLINED"),
                ("carol@sample.net", "TENTATIVE"),
            ]
        ],
    )
    saved = await strategy.execute(request)
    async with strategy.db_service.get_session() as session:
        loaded = detail(await get_event(session, saved.id))
    assert loaded.title == request.title
    assert loaded.participants == detail(saved).participants == request.participants
    assert loaded.organizer == request.organizer
    assert loaded.uid == request.uid
    assert loaded.sequence == 7
    assert loaded.dtstamp == request.dtstamp


@pytest.mark.asyncio
async def test_create_event_conflict_detected(strategy):
    saved = await strategy.execute(meeting())
    with pytest.raises(ConflictError) as caught:
        await strategy.execute(meeting())
    assert caught.value.data
    async with strategy.db_service.get_session() as session:
        assert [e.id for e in await list_events(session, definitions=True)] == [saved.id]


@pytest.mark.asyncio
async def test_create_event_db_error(strategy):
    engine = strategy.db_service.engine.sync_engine

    def reject_commit(conn):
        if conn.info.get("inserted"):
            raise RuntimeError("Rejected event commit")

    def notice_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO event "):
            conn.info["inserted"] = True

    event.listen(engine, "after_cursor_execute", notice_insert)
    event.listen(engine, "commit", reject_commit)
    try:
        with pytest.raises(DatabaseError, match="Strategy CreateEventStrategy failed") as caught:
            await strategy.execute(meeting())
        assert "Rejected event commit" in str(caught.value.__cause__)
    finally:
        event.remove(engine, "commit", reject_commit)
        event.remove(engine, "after_cursor_execute", notice_insert)
    async with strategy.db_service.get_session() as session:
        assert await list_events(session, definitions=True) == []
