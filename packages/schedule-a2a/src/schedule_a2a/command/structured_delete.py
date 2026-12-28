"""Structured whole-event deletion. Never coerce an occurrence delete into a series delete."""

from typing import Any

from pydantic import ValidationError
from schedule_core.core.exceptions import DatabaseError
from schedule_core.db.dao import EventDelete
from schedule_core.db.service import DatabaseService
from schedule_core.db.strategies.delete_event import DeleteEventStrategy

from schedule_a2a.dto import Message, Part, Task
from schedule_a2a.exceptions import InternalError, InvalidParamsError
from schedule_a2a.task_manager import SchedulingTaskManager


async def handle_structured_delete(
    task_id: str,
    payload: dict[str, Any],
    task_manager: SchedulingTaskManager,
    db_service: DatabaseService,
) -> Task:
    try:
        request = EventDelete.model_validate(payload)
        deleted = await DeleteEventStrategy(db_service).execute(request)
    except ValidationError as error:
        # Keep machine-readable diagnostics, never user input or arbitrary property names.
        details = [
            {"type": e["type"], "loc": ("id",) if e["loc"] == ("id",) else ()}
            for e in error.errors(include_input=False, include_context=False)
        ]
        raise InvalidParamsError(
            message="Invalid delete parameters in payload. Expected only an event ID for whole-event deletion.",
            data=details,
        ) from None
    except DatabaseError:
        raise InternalError(message="Event deletion failed.") from None
    if deleted:
        message = Message(
            role="agent",
            parts=[Part(type="text", text=f"Successfully deleted event {request.id}.")],
        )
        return await task_manager.complete_task(task_id, message)
    message = Message(
        role="agent",
        parts=[Part(type="text", text=f"Event with ID {request.id} not found for deletion.")],
    )
    return await task_manager.fail_task(task_id, message)
