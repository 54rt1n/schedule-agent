"""Map one complete resource to session-level commands; never commit here."""

from datetime import timedelta
from itertools import pairwise
from uuid import UUID

from schedule_core import calendar_service as service
from schedule_core.commands import execute
from schedule_core.contracts import EventCreateRequest
from schedule_core.resource_contracts import CreateEvent, DeleteEvent, EventPatch, UpdateEvent
from sqlalchemy.ext.asyncio import AsyncSession

from .incoming import Definition


async def replace(session: AsyncSession, key: UUID, old: Definition, new: Definition) -> None:
    if old.uid != new.uid or old.event.kind != new.event.kind:
        raise service.ApplicationError("identity", "Cannot replace identity or kind")
    fields = new.event.model_dump(exclude={"kind", "participants", "organizer", "calendar_id"})
    patch = {k: v for k, v in fields.items() if getattr(old.event, k) != v}
    if old.event.rrule and not new.event.rrule:
        raise ValueError("Series collapse is not supported")
    missing = (old.skipped | old.moves.keys()) - (new.skipped | new.moves.keys())
    if patch and missing:
        raise service.ApplicationError(
            "conflict", "Restore exceptions separately from master edits"
        )
    if patch:
        await execute(
            session, "events.update", UpdateEvent(id=key, patch=EventPatch.model_validate(patch))
        )


async def apply_definition(
    session: AsyncSession, key: UUID | None, old: Definition | None, new: Definition
) -> UUID:
    if key is None:
        result = await execute(session, "events.create", CreateEvent(event=new.event))
        key = result.event_id
    elif old is not None:
        await replace(session, key, old, new)
    else:
        raise ValueError("Missing prior definition")
    if not new.event.rrule:
        return key
    skipped = old.skipped if old else frozenset()
    moves = old.moves if old else {}
    for point in sorted((skipped - new.skipped) | (moves.keys() - new.moves.keys())):
        await service.restore_occurrence(session, key, point)
    for point in sorted(new.skipped - skipped):
        await execute(
            session, "events.delete", DeleteEvent(id=key, scope="occurrence", occurrence=point)
        )
    for point, move in sorted(new.moves.items()):
        if moves.get(point) == move:
            continue
        patch = move.model_dump(
            exclude={
                "rrule",
                "participants",
                "organizer",
                "calendar_id",
                "description",
                "uid",
                "dtstamp",
                "sequence",
            }
        )
        await execute(
            session,
            "events.update",
            UpdateEvent(
                id=key, scope="occurrence", occurrence=point, patch=EventPatch.model_validate(patch)
            ),
        )
    await session.flush()
    session.expire_all()
    row = await service.get_event(session, key)
    base = service.detail(row)
    proposed = EventCreateRequest.model_validate(
        base.model_dump(include=set(EventCreateRequest.model_fields))
    )
    if await service.check_series_conflicts(session, row, proposed):
        raise service.ApplicationError("conflict", "Series overlaps another event")
    # Core's cross-event check excludes the series itself. Check internal
    # collisions too, using the same wall-time expansion, not another RRULE engine.
    start = min([base.start_time, *[v.start_time for v in new.moves.values()]])
    end = max([base.start_time + timedelta(days=366), *[v.end_time for v in new.moves.values()]])
    effective = sorted(service.occurrences(row, start, end), key=lambda x: x.start_time)
    if any(a.end_time > b.start_time for a, b in pairwise(effective)):
        raise service.ApplicationError("conflict", "Series overlaps itself")
    return key
