"""Exercise deletion through the task manager and verify persisted results."""

from uuid import uuid4

import pytest
import pytest_asyncio
from schedule_a2a.command.structured_delete import handle_structured_delete
from schedule_a2a.dto import Message, TaskSendParams, TaskState
from schedule_a2a.exceptions import InternalError, InvalidParamsError
from schedule_core import calendar_service as core
from schedule_core.db.dao import EventCreate
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def deletion(task_manager, db_service):
    async with db_service.get_session(writer=True) as session:
        saved = await core.create_event(
            session,
            EventCreate(
                title="Original", start_time="2031-01-01T10:00Z", end_time="2031-01-01T11:00Z"
            ),
        )
        await session.commit()

    async def send(payload):
        key = str(uuid4())
        await task_manager.create_task(
            TaskSendParams(id=key, message=Message(role="user", parts=[]))
        )
        result = await handle_structured_delete(key, payload, task_manager, db_service)
        assert (await task_manager.get_task(key)).status.state == result.status.state
        return result

    return saved, send


async def test_success(deletion, db_service):
    old, send = deletion
    task = await send({"id": str(old.id)})
    assert task.status.state == TaskState.COMPLETED
    assert task.status.message.parts[0].text == f"Successfully deleted event {old.id}."
    async with db_service.get_session() as session:
        assert await core.list_events(session, definitions=True) == []


async def test_not_found(deletion):
    _, send = deletion
    key = str(uuid4())
    task = await send({"id": key})
    assert task.status.state == TaskState.FAILED
    assert task.status.message.parts[0].text == f"Event with ID {key} not found for deletion."


@pytest.mark.parametrize(
    "fields", [{"scope": "occurrence"}, {"original_start_time": "2031-01-01T10:00Z"}, {}]
)
async def test_invalid(deletion, db_service, fields):
    old, send = deletion
    with pytest.raises(InvalidParamsError, match="Invalid delete parameters") as caught:
        await send(dict(fields, id=str(old.id)) if fields else {})
    assert caught.value.data == [
        {"type": "extra_forbidden", "loc": ()} if fields else {"type": "missing", "loc": ("id",)}
    ]
    async with db_service.get_session() as session:
        assert core.detail(await core.get_event(session, old.id)) == old


async def test_db_exception(deletion, db_service):
    old, send = deletion
    async with db_service.get_session(writer=True) as session:
        await session.execute(
            text(
                "CREATE TRIGGER refuse BEFORE DELETE ON event BEGIN SELECT RAISE(ABORT,'private error'); END"
            )
        )
        await session.commit()
    with pytest.raises(InternalError, match="Event deletion failed") as caught:
        await send({"id": str(old.id)})
    assert "private error" not in str(caught.value)
    async with db_service.get_session() as session:
        assert core.detail(await core.get_event(session, old.id)) == old
