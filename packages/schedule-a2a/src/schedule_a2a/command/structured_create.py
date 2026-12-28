"""Structured public event creation."""

from typing import Any

from schedule_core.calendar_service import detail
from schedule_core.core.exceptions import ConflictError, DatabaseError
from schedule_core.db.dao import EventCreate
from schedule_core.db.service import DatabaseService
from schedule_core.db.strategies.create_event import CreateEventStrategy
from schedule_core.db.strategies.get_events_in_range import GetEventsInRangeStrategy
from schedule_core.event.conflict_resolver import ConflictResolver
from schedule_core.event.date_utils import DateUtils

from schedule_a2a.dto import Artifact, Message, Part, Task
from schedule_a2a.exceptions import InternalError, InvalidParamsError
from schedule_a2a.task_manager import SchedulingTaskManager

from .event_artifacts import public_event, reject_links, report_conflict


async def handle_structured_create(
    task_id: str,
    payload: dict[str, Any],
    task_manager: SchedulingTaskManager,
    db_service: DatabaseService,
    conflict_resolver: ConflictResolver,
    date_utils: DateUtils,
) -> Task:
    reject_links(payload)
    if {"uid", "sequence", "dtstamp"} & payload.keys():
        raise InvalidParamsError(message="Event identity and revision are server-managed.")
    try:
        request = EventCreate.model_validate(payload)
        strategy = CreateEventStrategy(
            db_service,
            date_utils,
            conflict_resolver,
            GetEventsInRangeStrategy(db_service, date_utils),
        )
        created = detail(await strategy.execute(request))
    except ConflictError as error:
        return await report_conflict(task_manager, task_id, error, "conflict_info")
    except ValueError:
        raise InvalidParamsError(message="Invalid data provided for event creation.") from None
    except DatabaseError:
        raise InternalError(message="Event creation failed.") from None
    message = Message(
        role="agent",
        parts=[Part(type="text", text=f"Event '{created.title}' created successfully.")],
    )
    artifact = Artifact(name="created_event", parts=[Part(type="data", data=public_event(created))])
    return await task_manager.complete_task(task_id, message, artifact)
