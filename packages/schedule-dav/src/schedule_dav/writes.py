"""Compare against the committed representation under the Core writer reservation."""

import re
from datetime import datetime

from aiohttp import web
from schedule_core.calendar_service import ApplicationError
from schedule_core.commands import execute, reserve_writer
from schedule_core.db.models.event import Event
from schedule_core.items import ItemDetail, SourceIdentity
from schedule_core.resource_contracts import DeleteEvent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .binding import Binding
from .changes import apply_definition
from .engine import CalendarObject, Collection
from .identity import assign
from .incoming import decode


def condition(request: web.Request) -> str:
    matches = request.headers.getall("If-Match", [])
    create = request.headers.getall("If-None-Match", [])
    if (
        "If" in request.headers
        or "Content-Range" in request.headers
        or "If-Unmodified-Since" in request.headers
    ):
        raise web.HTTPBadRequest()
    if not matches and not create:
        raise web.HTTPPreconditionRequired()
    if not matches and create == ["*"] and request.method == "PUT":
        return "*"
    if create or len(matches) != 1 or not re.fullmatch(r'"[\x21\x23-\x7e]*"', matches[0]):
        raise web.HTTPBadRequest()
    return matches[0]


async def editable(session: AsyncSession, obj: CalendarObject) -> Event | ItemDetail:
    row = obj.row
    if isinstance(row, Event):
        skipped = {x.excluded_date for x in row.excluded_dates}
        if (
            row.participants
            or row.organizer is not None
            or row.start_time.microsecond
            or row.end_time.microsecond
            or len(skipped) != len(row.excluded_dates)
            or any(x.microsecond for x in skipped)
            or any(
                m.original_date in skipped
                or m.original_date.microsecond
                or m.start_time.microsecond
                or m.end_time.microsecond
                or not m.title
                for m in row.modified_instances
            )
        ):
            raise web.HTTPConflict()
    elif (
        row.repeat
        or row.rrule
        or row.deadline
        or row.completed_at
        or row.state != "TODO"
        or (isinstance(row.start, datetime) and row.start.microsecond)
        or (row.kind != "all_day" and row.end is not None)
    ):
        raise web.HTTPConflict()
    if (
        await session.scalar(
            select(SourceIdentity.source_key).where(SourceIdentity.record_id == row.id)
        )
        is not None
    ):
        raise web.HTTPConflict()
    return row


async def apply(
    session: AsyncSession, binding: Binding, name: str, expected: str, body: bytes | None
) -> int:
    collection = Collection(binding.calendar, await binding.load(session))
    obj = collection.resources.get(name)
    if expected != ("*" if obj is None else obj.etag):
        raise web.HTTPPreconditionFailed()
    row = await editable(session, obj) if obj else None
    previous = obj.body if obj else b""
    instance = obj.instance if obj else None
    description = row.description if isinstance(row, Event) else None
    old = (
        decode(
            previous,
            binding.calendar,
            binding.timezone,
            instance=instance,
            description=None,
            previous=previous,
        )
        if obj
        else None
    )
    if body is None:
        if row is None:
            raise web.HTTPPreconditionFailed()
        await execute(session, "events.delete", DeleteEvent(id=row.id))
        return 204
    new = decode(
        body,
        binding.calendar,
        row.time_zone if isinstance(row, ItemDetail) else binding.timezone,
        instance=instance,
        description=description,
        previous=previous,
    )
    if row is None and any(other.uid == new.uid for other in collection.resources.values()):
        raise web.HTTPConflict()
    key = await apply_definition(session, row.id if row else None, old, new)
    if row is None:
        await assign(session, key, name, new.uid)
    # A successful normalized PUT must be readable and semantically reversible.
    await session.flush()
    session.expire_all()
    [saved] = await binding.load(session, name)
    encoded = CalendarObject(saved)
    if (
        decode(
            encoded.body,
            binding.calendar,
            binding.timezone,
            instance=encoded.instance,
            description=None,
            previous=encoded.body,
        )
        != new
    ):
        raise web.HTTPConflict()
    return 201 if row is None else 204


async def mutate(request: web.Request, binding: Binding, name: str) -> web.Response:
    if not binding.disposable_writes or not request.secure:
        raise web.HTTPForbidden()
    expected = condition(request)
    if request.method == "PUT":
        if (
            len(request.headers.getall("Content-Type", [])) != 1
            or request.content_type != "text/calendar"
            or (request.charset or "utf-8").lower() != "utf-8"
        ):
            raise web.HTTPUnsupportedMediaType()
        body = await request.read()
    else:
        if request.body_exists:
            raise web.HTTPBadRequest()
        body = None
    async with AsyncSession(binding.engine, autoflush=False) as session:
        await reserve_writer(session)
        try:
            status = await apply(session, binding, name, expected, body)
        except ApplicationError:
            raise web.HTTPConflict() from None
        except (ValueError, KeyError, OverflowError, TypeError, IndexError):
            raise web.HTTPUnprocessableEntity() from None
        await session.commit()
    return web.Response(status=status)
