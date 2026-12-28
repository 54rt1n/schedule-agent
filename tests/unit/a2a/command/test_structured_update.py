"""Update through the real task manager, checking the stored artifact and event."""

from uuid import uuid4

import pytest
import pytest_asyncio
from schedule_a2a.command.structured_update import handle_structured_update
from schedule_a2a.dto import Message, TaskSendParams, TaskState
from schedule_a2a.exceptions import InternalError, InvalidParamsError
from schedule_core import calendar_service as core
from schedule_core.db.dao import EventCreate
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def edit(db_service, task_manager):
    task_id = str(uuid4())
    await task_manager.create_task(
        TaskSendParams(id=task_id, message=Message(role="user", parts=[]))
    )
    async with db_service.get_session(writer=True) as session:
        old = await core.create_event(
            session,
            EventCreate(
                title="Initial", start_time="2031-01-01T10:00Z", end_time="2031-01-01T11:00Z"
            ),
        )
        await session.commit()

    async def update(**fields):
        result = await handle_structured_update(
            task_id, {"id": str(old.id), **fields}, task_manager, db_service
        )
        stored = await task_manager.get_task(task_id)
        assert result.status.state == stored.status.state
        return stored

    return old, update


async def test_success(edit):
    old, update = edit
    task = await update(title="Updated", location="Room 2")
    assert task.status.state == TaskState.COMPLETED
    assert str(old.id) in task.status.message.parts[0].text
    [artifact] = task.artifacts
    assert artifact.name == "updated_event_details"
    data = artifact.parts[0].data
    assert data["id"] == str(old.id)
    assert data["title"] == "Updated"
    assert data["location"] == "Room 2"
    assert data["sequence"] == 1


async def test_missing(edit):
    _, update = edit
    key = str(uuid4())
    task = await update(id=key, title="Missing")
    assert task.status.state == TaskState.FAILED
    assert key in task.status.message.parts[0].text
    assert not task.artifacts


async def test_conflict(edit, db_service):
    old, update = edit
    async with db_service.get_session(writer=True) as session:
        other = await core.create_event(
            session,
            EventCreate(
                title="Other",
                start_time="2031-01-01T12:00Z",
                end_time="2031-01-01T13:00Z",
                notes="not public",
            ),
        )
        await session.commit()
    task = await update(start_time=other.start_time, end_time=other.end_time)
    assert task.status.state == TaskState.INPUT_REQUIRED
    assert "conflict" in task.status.message.parts[0].text.lower()
    [artifact] = task.artifacts
    assert artifact.name == "scheduling_conflicts"
    [conflict] = artifact.parts[0].data["conflicts"]
    assert conflict["id"] == str(other.id)
    assert set(conflict) == {"title", "id", "start_time", "end_time"}
    async with db_service.get_session() as session:
        assert core.detail(await core.get_event(session, old.id)) == old


@pytest.mark.parametrize(
    "fields",
    [
        {"scope": "future"},
        {"original_start_time": "2031-01-01T10:00Z"},
        {"start_time": "invalid-date"},
        {"participants": None},
        {"sequence": 7},
    ],
)
async def test_invalid(edit, fields, db_service):
    old, update = edit
    with pytest.raises(
        InvalidParamsError, match="Invalid data provided for event update"
    ) as caught:
        await update(title="Must not persist", **fields)
    assert caught.value.data is None
    async with db_service.get_session() as session:
        assert core.detail(await core.get_event(session, old.id)) == old


async def test_internal_error(edit, db_service):
    old, update = edit
    async with db_service.get_session(writer=True) as session:
        await session.execute(
            text(
                "CREATE TRIGGER block BEFORE UPDATE ON event BEGIN SELECT RAISE(ABORT,'private failure'); END"
            )
        )
        await session.commit()
    with pytest.raises(InternalError, match="Event update failed") as caught:
        await update(title="Rejected")
    assert "private failure" not in str(caught.value)
    async with db_service.get_session() as session:
        assert core.detail(await core.get_event(session, old.id)) == old
