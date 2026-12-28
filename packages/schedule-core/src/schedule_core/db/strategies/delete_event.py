"""Delete the loaded aggregate, including its roster and recurrence exceptions."""

from schedule_core import calendar_service as core
from schedule_core.db.dao import EventDelete
from schedule_core.db.strategies.base import DatabaseExecutionStrategy
from sqlalchemy.ext.asyncio import AsyncSession


class DeleteEventStrategy(DatabaseExecutionStrategy[EventDelete, bool]):
    writer = True

    async def _run(self, session: AsyncSession, data: EventDelete) -> bool:
        try:
            await core.delete_event(session, data.id)
        except core.ApplicationError as error:
            if error.code == "not_found":
                return False
            raise
        return True
