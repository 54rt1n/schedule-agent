"""Structured public event and occurrence edits."""

from typing import Any

from schedule_core.core.exceptions import ConflictError, DatabaseError
from schedule_core.db.dao import EventUpdate
from schedule_core.db.service import DatabaseService
from schedule_core.db.strategies.update_event import UpdateEventStrategy

from schedule_a2a.dto import Artifact, Message, Part, Task
from schedule_a2a.exceptions import InternalError, InvalidParamsError
from schedule_a2a.task_manager import SchedulingTaskManager

from .event_artifacts import public_event, reject_links, report_conflict


async def handle_structured_update(
    task_id: str,
    payload: dict[str, Any],
    task_manager: SchedulingTaskManager,
    db_service: DatabaseService,
) -> Task:
    reject_links(payload)
    try:
        request = EventUpdate.model_validate(payload)
        updated = await UpdateEventStrategy(db_service).execute(request)
    except ConflictError as error:
        return await report_conflict(task_manager, task_id, error, "scheduling_conflicts")
    except ValueError:
        raise InvalidParamsError(
            message="Invalid data provided for event update. Occurrence edits cannot change series fields; linked rosters require a local command."
        ) from None
    except DatabaseError:
        raise InternalError(message="Event update failed.") from None
    if updated is None:
        message = Message(
            role="agent",
            parts=[
                Part(type="text", text=f"Could not find event with ID '{request.id}' to update.")
            ],
        )
        return await task_manager.fail_task(task_id, message)
    message = Message(
        role="agent", parts=[Part(type="text", text=f"Event '{request.id}' updated successfully.")]
    )
    artifact = Artifact(
        name="updated_event_details", parts=[Part(type="data", data=public_event(updated))]
    )
    return await task_manager.complete_task(task_id, message, artifact)
