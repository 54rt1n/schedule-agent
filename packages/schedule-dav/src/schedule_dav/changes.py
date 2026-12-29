"""Map one complete resource to session-level commands; never commit here."""

from datetime import timedelta
from itertools import pairwise
from uuid import UUID

from schedule_core import calendar_service as service
from schedule_core.commands import execute
from schedule_core.contracts import EventCreateRequest
from schedule_core.participation import Participation
from schedule_core.resource_contracts import DeleteEvent, EventPatch, UpdateEvent
from sqlalchemy.ext.asyncio import AsyncSession

from .incoming import Definition


def preserve_links(
    stored: tuple[Participation, ...], guests: tuple[Participation, ...]
) -> list[Participation]:
    """Carry only existing bindings for the exact same saved mailbox; never look up contacts."""
    links = {
        p.attendee.address: p.contact_id
        for p in stored
        if p.attendee is not None and p.contact_id is not None
    }
    merged = [
        Participation(attendee=p.attendee, contact_id=links.pop(p.attendee.address, None))
        for p in guests
        if p.attendee is not None
    ]
    if links:
        raise service.ApplicationError("conflict", "Cannot detach a trusted guest")
    for position, person in enumerate(stored):
        if person.attendee is None:
            merged.insert(position, person)
    return merged


async def replace(session: AsyncSession, key: UUID, old: Definition, new: Definition) -> None:
    if old.uid != new.uid or old.event.anniversary != new.event.anniversary:
        raise service.ApplicationError(
            "identity", "Cannot replace identity or anniversary semantics"
        )
    if old.event.all_day != new.event.all_day:
        if (
            old.event.date_exclusions
            or old.skipped
            or old.moves
            or old.event.rdates
            or (old.event.description and not new.event.description)
            or (old.event.location and not new.event.location)
            or (old.event.rrule and old.event.rrule != new.event.rrule)
            or (old.event.organizer and old.event.organizer != new.event.organizer)
        ):
            raise service.ApplicationError(
                "conflict", "Cannot discard metadata or convert exceptions"
            )
    fields = new.event.model_dump(exclude={"kind", "calendar_id"})
    prior = old.event.model_dump()
    patch = {k: v for k, v in fields.items() if prior[k] != v}
    if "participants" in patch:
        current = service.detail(await service.get_event(session, key))
        patch["participants"] = preserve_links(current.participants, new.event.participants)
    if old.event.rrule and not new.event.rrule:
        raise ValueError("Series collapse is not supported")
    missing = (old.skipped | old.moves.keys()) - (new.skipped | new.moves.keys())
    if patch.keys() - {"date_exclusions"} and set(old.event.date_exclusions) - set(
        new.event.date_exclusions
    ):
        raise service.ApplicationError("conflict", "Restore date exclusions separately")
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
        fields = new.event.model_dump(exclude={"kind"})
        created = await service.create_event(
            session,
            EventCreateRequest(
                uid=new.uid,
                sequence=new.initial_sequence
                if new.event.all_day or new.event.end_time is None or not new.event.rrule
                else 0,
                **fields,
            ),
            # Check the complete effective series below, after cancellations and moves.
            allow_overlap=bool(new.event.rrule),
        )
        key = created.id

    elif old is not None:
        await replace(session, key, old, new)
    else:
        raise ValueError("Missing prior definition")
    if not new.event.rrule or new.event.all_day or new.event.end_time is None:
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
                "rdates",
                "date_exclusions",
                "all_day",
                "anniversary",
                "repeat",
                "participants",
                "organizer",
                "calendar_id",
                "description",
                "properties",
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
    if old is None:
        # Installing exceptions is part of the initial PUT, not separate revisions.
        row.sequence = new.initial_sequence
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
