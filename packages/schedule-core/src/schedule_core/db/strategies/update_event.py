"""Public event edits use the same transaction and revisions as local edits."""

from schedule_core import calendar_service as core
from schedule_core.contracts import EventDetail, EventPatchRequest
from schedule_core.core.exceptions import ConflictError
from schedule_core.db.dao import EventUpdate
from schedule_core.db.strategies.base import DatabaseExecutionStrategy
from sqlalchemy.ext.asyncio import AsyncSession


class UpdateEventStrategy(DatabaseExecutionStrategy[EventUpdate, EventDetail | None]):
    writer = True

    async def _run(self, session: AsyncSession, data: EventUpdate) -> EventDetail | None:
        if "original_start_time" in data.model_fields_set and data.original_start_time is None:
            raise ValueError("An explicit occurrence selector must be a timestamp")
        patch = EventPatchRequest.model_validate(
            data.model_dump(exclude_unset=True, exclude={"id"})
        )
        try:
            if "participants" in patch.model_fields_set:
                existing = await core.get_event(session, data.id)
                if any(p.contact_id is not None for p in existing.participants):
                    raise ValueError("Cannot replace a privately linked roster through A2A")
                if any(p.contact_id is not None for p in patch.participants or ()):
                    raise ValueError("Private links require a trusted command")
            return await core.update_event(session, data.id, patch)
        except core.ApplicationError as error:
            if error.code == "not_found":
                return None
            if error.code == "conflict":
                raise ConflictError(conflicts=[{"event": e} for e in error.conflicts]) from error
            raise
