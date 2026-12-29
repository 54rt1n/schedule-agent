"""Compare against the committed representation under the Core writer reservation."""

import logging
import re
from collections import Counter
from traceback import walk_tb

from aiohttp import web
from schedule_core.calendar_service import ApplicationError
from schedule_core.commands import execute, reserve_writer
from schedule_core.db.models.event import Event
from schedule_core.items import SourceIdentity
from schedule_core.resource_contracts import DeleteEvent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .binding import Binding
from .changes import apply_definition
from .engine import CalendarObject, Collection
from .identity import assign
from .incoming import Definition, InvalidCalendarError, decode, device_calendar, field_inventory

logger = logging.getLogger(__name__)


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


async def editable(
    session: AsyncSession, obj: CalendarObject, *, device_put: bool = False
) -> Event:
    row = obj.row
    if isinstance(row, Event):
        skipped = {x.excluded_date for x in row.excluded_dates}
        if (
            (row.participants and not obj.instance)
            or (not device_put and any(p.contact_id is not None for p in row.participants))
            or (row.organizer is not None and not obj.instance)
            or row.repeat
            or (row.start_time and row.start_time.microsecond)
            or (row.end_time and row.end_time.microsecond)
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

    if (
        await session.scalar(
            select(SourceIdentity.source_key).where(SourceIdentity.record_id == row.id)
        )
        is not None
    ):
        raise web.HTTPConflict()
    return row


def protect_replacement(old: Definition, new: Definition, instance: str | None) -> None:
    if old.event.properties:
        before = old.event.properties
        after = new.event.properties
        if (
            before.visibility in {"PRIVATE", "CONFIDENTIAL"} and (not after or not after.visibility)
        ) or (before.priority and (not after or after.priority is None)):
            raise web.HTTPConflict()
        prior_alarms = old.event.properties.alarms
        alarms = new.event.properties.alarms if new.event.properties else ()
        # Android can flatten absolute and end-relative alarms to start offsets.
        if Counter(a.related for a in prior_alarms) - Counter(a.related for a in alarms) or Counter(
            a.related for a in prior_alarms if a.repeat is not None
        ) - Counter(a.related for a in alarms if a.repeat is not None):
            raise web.HTTPConflict()
    if (
        old.event.participants
        or new.event.participants
        or old.event.organizer
        or new.event.organizer
    ):
        # A stripped roster must not be interpreted as permission to drop guests.
        prior = {p.attendee.address for p in old.event.participants}
        current = {p.attendee.address for p in new.event.participants}
        if prior - current or (old.event.organizer and not new.event.organizer):
            raise web.HTTPConflict()
        if not instance and (current or new.event.organizer):
            raise web.HTTPConflict()


async def apply(
    session: AsyncSession, binding: Binding, name: str, expected: str, body: bytes | None
) -> int:
    collection = Collection(
        binding.calendar, await binding.load(session), omit_notes=binding.calendar_writes
    )
    obj = collection.resources.get(name)
    if expected != ("*" if obj is None else obj.etag):
        raise web.HTTPPreconditionFailed()
    row = None
    if obj is not None:
        row = await editable(session, obj, device_put=binding.calendar_writes and body is not None)
    # Do not let a projected device edit clear hidden fields or delete private data.
    if (
        binding.calendar_writes
        and row is not None
        and (
            (row.notes and (body is None or not obj.instance))
            or ((row.rrule or row.description) and not obj.instance)
            or (isinstance(row, Event) and any(m.notes for m in row.modified_instances))
            or (body is None and obj.instance is None)
        )
    ):
        raise web.HTTPConflict()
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
            device=binding.calendar_writes,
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
        device_calendar(body) if binding.calendar_writes else body,
        binding.calendar,
        row.time_zone if row is not None and row.all_day else binding.timezone,
        instance=instance,
        description=description,
        previous=previous,
        device=binding.calendar_writes,
        prior_created=old.event.properties.created if old and old.event.properties else None,
    )
    if old is not None:
        if binding.calendar_writes and row.notes and old.event.all_day == new.event.all_day:
            raise web.HTTPConflict()
        protect_replacement(old, new, instance)
    if binding.calendar_writes and (
        new.event.notes
        or (row is not None and not instance and getattr(new.event, "description", None))
        or (row is not None and not instance and new.event.rrule)
    ):
        logger.warning("DAV PUT 409 protected notes, description or recurrence")
        raise web.HTTPConflict()
    if row is None and any(other.uid == new.uid for other in collection.resources.values()):
        raise web.HTTPConflict()
    key = await apply_definition(session, row.id if row else None, old, new)
    if row is None:
        await assign(session, key, name, new.uid)
    # A successful normalized PUT must be readable and semantically reversible.
    await session.flush()
    session.expire_all()
    [saved] = await binding.load(session, name)
    encoded = CalendarObject(saved, omit_notes=binding.calendar_writes)
    if (
        decode(
            encoded.body,
            binding.calendar,
            binding.timezone,
            instance=encoded.instance,
            description=None,
            previous=encoded.body,
            device=binding.calendar_writes,
        )
        != new
    ):
        raise web.HTTPConflict()
    return 201 if row is None else 204


async def mutate(request: web.Request, binding: Binding, name: str) -> web.Response:
    if not binding.writable or (binding.disposable_writes and not request.secure):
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
        except InvalidCalendarError as exc:
            logger.warning(
                "DAV %s 422 %s field=%s fields=%s",
                request.method,
                exc,
                exc.field,
                field_inventory(body),
            )
            raise web.HTTPUnprocessableEntity() from None
        except (ValueError, KeyError, OverflowError, TypeError, IndexError) as exc:
            # External parsers can embed private values in exception messages.
            site = "apply"
            for frame, line in walk_tb(exc.__traceback__):
                if frame.f_globals.get("__package__") == __package__:
                    site = f"{frame.f_code.co_name}:{line}"
            logger.warning(
                "DAV %s 422 parser=%s at=%s fields=%s",
                request.method,
                type(exc).__name__,
                site,
                field_inventory(body),
            )
            raise web.HTTPUnprocessableEntity() from None
        await session.commit()
    return web.Response(status=status)
