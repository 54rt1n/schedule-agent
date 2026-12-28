"""External resource names, never a second copy of an event."""

from dataclasses import dataclass
from uuid import UUID

from schedule_core.db.models.event import Event
from schedule_core.items import ItemDetail
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class External:
    row: Event | ItemDetail
    name: str
    uid: str


async def identities(
    session: AsyncSession, calendar: str, *, required: bool
) -> dict[UUID, tuple[str, str]]:
    # verify_database already required the exact all-or-none lab schema in this transaction.
    if not await session.scalar(
        text("SELECT 1 FROM main.sqlite_schema WHERE name='dav_disposable_v2'")
    ):
        if required:
            raise ValueError("Missing disposable schema")
        return {}
    owner = (await session.execute(text("SELECT calendar FROM dav_disposable_v2"))).scalar_one()
    if required and (calendar == "primary" or calendar != owner):
        raise ValueError("Not the disposable calendar")
    rows = await session.execute(
        text(
            "SELECT d.event_id,d.name,d.uid,CASE WHEN i.id IS NULL THEN e.calendar_id WHEN e.id IS NULL AND i.kind!='task' THEN json_extract(i.body,'$.calendar_id') END FROM dav_identity d LEFT JOIN event e ON e.id=d.event_id LEFT JOIN schedule_item i ON i.id=d.event_id"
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
