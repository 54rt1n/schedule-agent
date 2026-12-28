"""The remote command surface cannot read or assign private contact links."""

from typing import Any

from schedule_core.contracts import EventDetail
from schedule_core.core.exceptions import ConflictError, DatabaseError

from schedule_a2a.dto import Artifact, Message, Part, Task
from schedule_a2a.exceptions import InternalError, InvalidParamsError
from schedule_a2a.task_manager import SchedulingTaskManager


def public_event(event: EventDetail) -> dict[str, Any]:
    data = event.model_dump(mode="json", exclude={"participants"})
    data["participants"] = [
        {"attendee": p.attendee.model_dump(mode="json")}
        for p in event.participants
        if p.attendee is not None
    ]
    return data


def reject_links(data: Any) -> None:
    if isinstance(data, dict):
        if "contact_id" in data:
            raise InvalidParamsError(message="Private contact links require a local command.")
        for value in data.values():
            reject_links(value)
    elif isinstance(data, list):
        for value in data:
            reject_links(value)


async def report_conflict(
    manager: SchedulingTaskManager, task_id: str, error: ConflictError, name: str
) -> Task:
    conflicts = [
        c["event"].model_dump(mode="json", include={"id", "title", "start_time", "end_time"})
        for c in error.data
    ]
    message = Message(
        role="agent",
        parts=[
            Part(type="text", text="Scheduling conflict. Please modify your request or cancel.")
        ],
    )
    artifact = Artifact(name=name, parts=[Part(type="data", data={"conflicts": conflicts})])
    try:
        return await manager.require_input_task(task_id, message, artifact)
    except (DatabaseError, ValueError, RuntimeError):
        raise InternalError(message="Could not report scheduling conflict.") from None
