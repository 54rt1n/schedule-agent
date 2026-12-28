"""Deletion must remove the aggregate or roll back the entire operation."""

from uuid import uuid4

import pytest
from schedule_core import calendar_service as core
from schedule_core.core.exceptions import DatabaseError
from schedule_core.db.dao import EventCreate, EventDelete
from schedule_core.db.strategies.delete_event import DeleteEventStrategy
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.asyncio


async def seed(db):
    async with db.get_session(writer=True) as session:
        saved = await core.create_event(
            session,
            EventCreate(
                title="Original",
                start_time="2032-01-01T10:00Z",
                end_time="2032-01-01T11:00Z",
                participants=[{"attendee": {"address": "mailto:guest@example.org"}}],
            ),
        )
        await session.commit()
        return saved


async def test_delete_event_success(db_service):
    saved = await seed(db_service)
    with pytest.raises(IntegrityError):
        async with db_service.get_session(writer=True) as session:
            await session.execute(text("delete from event"))
    assert await DeleteEventStrategy(db_service).execute(EventDelete(id=saved.id)) is True
    async with db_service.get_session() as session:
        assert await session.scalar(text("select count(*) from event")) == 0
        assert await session.scalar(text("select count(*) from participant")) == 0


async def test_delete_event_not_found(db_service):
    assert await DeleteEventStrategy(db_service).execute(EventDelete(id=uuid4())) is False


async def test_delete_event_db_error(db_service):
    saved = await seed(db_service)
    engine = db_service.engine.sync_engine

    def reject(conn):
        assert conn.exec_driver_sql("select count(*) from participant").scalar() == 0
        raise RuntimeError("Rejected commit")

    event.listen(engine, "commit", reject)
    try:
        with pytest.raises(DatabaseError, match="Strategy DeleteEventStrategy failed") as caught:
            await DeleteEventStrategy(db_service).execute(EventDelete(id=saved.id))
        assert str(caught.value.__cause__) == "Rejected commit"
    finally:
        event.remove(engine, "commit", reject)
    async with db_service.get_session() as session:
        assert core.detail(await core.get_event(session, saved.id)) == saved
