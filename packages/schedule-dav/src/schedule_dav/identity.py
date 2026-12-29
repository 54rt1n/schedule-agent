"""External resource names, never a second copy of an event."""

from dataclasses import dataclass
from uuid import UUID

from schedule_core.db.models.event import Event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class External:
    row: Event
    name: str
    uid: str


async def identities(
    session: AsyncSession, calendar: str, *, required: bool
) -> dict[UUID, tuple[str, str]]:
    # verify_database already required the exact all-or-none DAV schema in this transaction.
    if not await session.scalar(
        text("SELECT 1 FROM main.sqlite_schema WHERE name='dav_collection'")
    ):
        if required:
            raise ValueError("Missing DAV identities")
        return {}
    owner = (await session.execute(text("SELECT calendar FROM dav_collection"))).scalar_one()
    if required and (calendar != owner):
        raise ValueError("Wrong DAV collection")
    rows = await session.execute(
        text(
            "SELECT d.event_id,d.name,d.uid,e.calendar_id FROM dav_identity d LEFT JOIN event e ON e.id=d.event_id AND e.uid=d.uid"
        )
    )
    result = {}
    for key, name, uid, actual in rows:
        if actual != owner:
            raise ValueError("Invalid external identity")
        if actual == calendar:
            result[UUID(key)] = (name, uid)
    return result


async def assign(session: AsyncSession, key: UUID, name: str, uid: str) -> None:
    await session.execute(
        text("INSERT INTO dav_identity(event_id,name,uid) VALUES (:key,:name,:uid)"),
        {"key": key.hex, "name": name, "uid": uid},
    )
