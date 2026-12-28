"""A2A creation, conflicts and refusals on disposable SQLite."""

from datetime import datetime
from uuid import uuid4

import pytest
from schedule_a2a.command.structured_create import handle_structured_create
from schedule_a2a.dto import Message, TaskSendParams, TaskState
from schedule_a2a.exceptions import InternalError, InvalidParamsError
from schedule_core.calendar_service import list_events
from sqlalchemy import text

pytestmark = pytest.mark.asyncio
EVENT = {
    "title": "Meeting",
    "start_time": "2030-01-01T10:00:00Z",
    "end_time": "2030-01-01T11:00:00Z",
    "participants": [{"attendee": {"address": "mailto:alex@example.org"}}],
}


@pytest.fixture
def create(task_manager, db_service, conflict_resolver, date_utils):
    async def send(payload):
        key = str(uuid4())
        await task_manager.create_task(
            TaskSendParams(id=key, message=Message(role="user", parts=[]))
        )
        return await handle_structured_create(
            key, payload, task_manager, db_service, conflict_resolver, date_utils
        )

    return send


async def test_success(create, db_service):
    task = await create(EVENT)
    assert task.status.state == TaskState.COMPLETED
    assert task.status.message.parts[0].text == "Event 'Meeting' created successfully."
    [artifact] = task.artifacts
    assert artifact.name == "created_event"
    assert artifact.parts[0].type == "data"
    data = artifact.parts[0].data
    async with db_service.get_session() as session:
        [saved] = await list_events(session, definitions=True)
    assert data["id"] == str(saved.id)
    assert (
        datetime.fromisoformat(data["start_time"])
        == datetime.fromisoformat(EVENT["start_time"])
        == saved.start_time
    )
    assert data["participants"][0]["attendee"]["address"] == "mailto:alex@example.org"
    assert "contact_id" not in data["participants"][0]


async def test_conflict(create, db_service):
    first = await create(EVENT)
    blocked = await create(EVENT)
    assert blocked.status.state == TaskState.INPUT_REQUIRED
    assert "modify your request" in blocked.status.message.parts[0].text
    [artifact] = blocked.artifacts
    assert artifact.name == "conflict_info"
    [row] = artifact.parts[0].data["conflicts"]
    assert row == {
        k: first.artifacts[0].parts[0].data[k] for k in ("title", "start_time", "end_time", "id")
    }
    async with db_service.get_session() as session:
        assert len(await list_events(session, definitions=True)) == 1


async def test_reporting_failure(create, db_service):
    await create(EVENT)
    async with db_service.get_session(writer=True) as session:
        await session.execute(
            text(
                "CREATE TRIGGER refuse BEFORE UPDATE ON a2a_task BEGIN SELECT RAISE(ABORT, 'private error'); END"
            )
        )
        await session.commit()
    with pytest.raises(InternalError, match="report.*conflict") as caught:
        await create(EVENT)
    assert "private error" not in str(caught.value)
    async with db_service.get_session() as session:
        assert len(await list_events(session, definitions=True)) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"title": "Missing time"},
        dict(EVENT, start_time="Jan 1st 10am"),
        dict(EVENT, participants=[{"contact_id": str(uuid4())}]),
        dict(EVENT, uid="forged"),
        dict(EVENT, participants=["obsolete"]),
    ],
)
async def test_invalid(create, payload, db_service):
    with pytest.raises(InvalidParamsError) as caught:
        await create(payload)
    assert caught.value.data is None
    async with db_service.get_session() as session:
        assert await list_events(session, definitions=True) == []
