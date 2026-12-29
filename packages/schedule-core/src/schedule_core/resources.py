"""Calendar event and task operations shared by transports."""

from datetime import datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from schedule_core import calendar_service as service
from schedule_core.agenda import agenda_window
from schedule_core.agenda_contracts import AgendaRequest
from schedule_core.contracts import EventCreateRequest, EventPatchRequest
from schedule_core.items import (
    ItemRecord,
    ItemRequest,
    complete,
    item_agenda,
    item_get,
    item_list,
    item_write,
)
from schedule_core.resource_contracts import (
    ContactReference,
    EventRecord,
    EventResult,
    ScheduleResult,
    TaskRecord,
    TaskResult,
    event_keys,
)


def event_record(value):
    start = value.start_time
    if isinstance(start, datetime):
        start = start.astimezone(ZoneInfo(value.time_zone))
    return EventRecord(
        **value.model_dump(),
        kind=value.event_kind,
        start=start,
        end=value.end_time,
        occurrence_start=value.occurrence.original_start if value.occurrence else None,
    )


async def resolve_roster(session, participants):
    rows = []
    for person in participants:
        row = person.model_dump()
        if isinstance(person, ContactReference):
            row["contact_id"] = await service.resolve_contact(session, row.pop("contact"))
        rows.append(row)
    return rows


async def create_event(session, request, timezone):
    body = request.event.model_dump(exclude={"kind"})
    body["time_zone"] = body["time_zone"] or timezone
    body["participants"] = await resolve_roster(session, request.event.participants)
    value = await service.create_event(session, EventCreateRequest.model_validate(body))
    record = event_record(value)
    return EventResult(event_id=record.id, event=record)


async def update_event(session, request):
    patch = request.patch.model_dump(exclude_unset=True)
    if not patch:
        raise ValueError("Provide at least one patch field")
    if request.patch.participants is not None:
        patch["participants"] = await resolve_roster(session, request.patch.participants)
    value = await service.update_event(
        session,
        request.id,
        EventPatchRequest.model_validate(event_keys(patch)),
        scope=request.scope,
        occurrence=request.occurrence,
    )
    record = event_record(value)
    return EventResult(event_id=record.id, event=record)


async def delete_event(session, request):
    await service.delete_event(
        session, request.id, scope=request.scope, occurrence=request.occurrence
    )
    return EventResult(event_id=request.id)


async def task_operation(session, action, request, timezone):
    if action == "create":
        body = request.model_dump()
        body["time_zone"] = body["time_zone"] or timezone
        item = await item_write(session, ItemRequest(kind="task", **body))
    else:
        item = await item_get(session, request.id)
        if item.kind != "task":
            raise ValueError("Task operations require a task ID")
        if action == "delete":
            await session.delete(await session.get(ItemRecord, item.id))
            return TaskResult(task_id=item.id)
        if action == "complete":
            if item.state in {"DONE", "CANCELLED"}:
                raise ValueError("Only TODO or BLOCKED tasks can be completed")
            item = await complete(session, item.id, request.completed_at)
        elif action == "update":
            patch = request.patch.model_dump(exclude_unset=True)
            if not patch:
                raise ValueError("Provide at least one patch field")
            if item.state == "DONE" and patch.get("state", "DONE") not in {"DONE", "TODO"}:
                raise ValueError("Reopen a completed task to TODO before changing its state")
            merged = {**item.model_dump(exclude={"id", "completed_at"}), **patch}
            item = await item_write(session, ItemRequest.model_validate(merged), item.id)
        else:
            raise ValueError(f"Unknown task operation: {action}")
    return TaskResult(task_id=item.id, task=TaskRecord.model_validate(item))


def item_matches(item, request):
    if request.id and item.id != request.id:
        return False
    for field, expected in [("calendar_id", request.calendar), ("kind", request.kind)]:
        if expected and getattr(item, field) != expected:
            return False
    for field, expected in [("title", request.title), ("location", request.location)]:
        if expected and expected.casefold() not in (getattr(item, field) or "").casefold():
            return False

    if request.participant:
        return False
    if request.state and item.state != request.state:
        return False
    if request.scheduled and (not item.start or str(item.start)[:10] != str(request.scheduled)):
        return False
    return not request.due_before or bool(
        item.deadline and str(item.deadline)[:10] <= str(request.due_before)
    )


async def query_schedule(session, request, timezone):
    start = end = None
    if request.occurrence is not None:
        event = await service.get_event(session, request.id)
        original = service.occurrence_start(event, request.occurrence)
        modified = next(
            (m for m in event.modified_instances if service.utc(m.original_date) == original), None
        )
        start = service.utc(modified.start_time) if modified else original
        end = start + timedelta(microseconds=1)
    elif request.view == "occurrences":
        window = AgendaRequest.model_validate(
            {k: getattr(request, k) for k in AgendaRequest.model_fields}
        )
        start, end = agenda_window(window, timezone)
    events, tasks = [], []
    if request.resource != "tasks" and not any(
        (request.state, request.scheduled, request.due_before)
    ):
        participant = request.participant
        if participant and participant.startswith("contact:"):
            reference = participant.removeprefix("contact:")
            try:
                key = UUID(reference)
            except ValueError:
                key = await service.resolve_contact(session, reference)
            participant = f"contact:{key}"
        values = await service.list_events(
            session,
            start,
            end,
            definitions=request.view == "definitions",
            title=request.title,
            calendar=request.calendar,
            participant=participant,
            location=request.location,
        )
        events = [
            event_record(e)
            for e in values
            if (not request.id or e.id == request.id)
            and (not request.kind or request.kind == e.event_kind)
            and (
                request.occurrence is None
                or e.occurrence.original_start == service.utc(request.occurrence)
            )
        ]
    if start is not None:
        for event in events:
            if event.kind != "timed" and not event.occurrence:
                event.occurrence_start = service.anchor(event)
    for item in await item_list(session) if request.resource != "events" else ():
        if not item_matches(item, request):
            continue
        rows = item_agenda(item, start, end) if start is not None else [item.model_dump()]
        tasks.extend(
            TaskRecord.model_validate(
                {k: v for k, v in row.items() if k in TaskRecord.model_fields}
            )
            for row in rows
        )

    # Stable ordering independent of the backing table or insertion order.
    def key(row):
        occurrence = getattr(row, "occurrence_start", None)
        point = occurrence or getattr(row, "start_time", None) or getattr(row, "start", None)
        if isinstance(point, datetime):
            point = point.replace(tzinfo=ZoneInfo(row.time_zone)) if point.tzinfo is None else point
            return (point.timestamp(), str(row.id))
        if point is not None:
            return (
                datetime.combine(point, datetime.min.time(), ZoneInfo(row.time_zone)).timestamp(),
                str(row.id),
            )
        return (float("inf"), str(row.id))

    return ScheduleResult(
        count=len(events) + len(tasks), events=sorted(events, key=key), tasks=sorted(tasks, key=key)
    )
