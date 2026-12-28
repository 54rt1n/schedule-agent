"""Fail closed before opening an existing, explicitly pinned CLI database."""

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from schedule_core.calendar_service import event_statement
from schedule_core.contracts import CalendarConfig
from schedule_core.db.models.event import Event
from schedule_core.db.service import enforce_sqlite_keys
from schedule_core.items import CalendarRecord, ItemDetail, ItemRecord
from schedule_core.readiness import require_current
from sqlalchemy import URL, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from .identity import External, identities
from .lab_schema import LAB_SCHEMA


def database_id(path: Path) -> str:
    """Operator pin, not a credential. Re-confirm after restore or replacement."""
    info = path.stat()
    return hashlib.sha256(f"{info.st_dev}:{info.st_ino}".encode()).hexdigest()


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Ambiguous profile settings")
    return fields


def validate_profile(data: Path, expected: str) -> str:
    db, config = data / "schedule-agent.db", data / "config.json"
    if not data.is_absolute() or data.resolve() != data:
        raise ValueError("Use a canonical absolute data directory")
    if not all(p.is_file() and not p.is_symlink() for p in (db, config)):
        raise ValueError("Missing or indirect profile files")
    if database_id(db) != expected:
        raise ValueError("Unexpected database identity")
    profile = CalendarConfig.model_validate(
        json.loads(config.read_bytes(), object_pairs_hook=unique_fields)
    )
    if "default_timezone" not in profile.model_fields_set:
        raise ValueError("Explicit profile timezone required")
    return profile.default_timezone


@asynccontextmanager
async def initial_snapshot(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Keep the one-time integrity check on the snapshot used for binding."""
    async with AsyncSession(engine) as session:
        await session.execute(text("BEGIN"))
        yield session
        if await session.scalar(text("PRAGMA main.integrity_check(1)")) != "ok":
            raise ValueError("Invalid database")


async def verify_database(session: AsyncSession, database: Path, identity: str) -> None:
    actual = (await session.execute(text("PRAGMA database_list"))).first()
    if (
        actual is None
        or actual.file != str(database)
        or database.resolve() != database
        or database_id(database) != identity
    ):
        raise ValueError("Database replaced")
    connection = await session.connection()
    await connection.run_sync(require_current, extension=LAB_SCHEMA)
    if database.resolve() != database or database_id(database) != identity:
        raise ValueError("Database replaced")


def profile_engine(db: Path, *, writable: bool = False) -> AsyncEngine:
    # Never use initialize() or switch journal modes in a DAV reader.
    url = URL.create(
        "sqlite+aiosqlite",
        database=db.as_uri(),
        query={"mode": "rw" if writable else "ro", "uri": "true"},
    )
    engine = create_async_engine(url, hide_parameters=True)
    enforce_sqlite_keys(engine)
    return engine


@dataclass(frozen=True)
class Binding:
    database: Path
    identity: str
    calendar: str
    timezone: str
    engine: AsyncEngine
    disposable_writes: bool = False

    @classmethod
    async def open(
        cls, data: Path, identity: str, calendar: str, *, disposable_writes: bool = False
    ) -> "Binding":
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", calendar):
            raise ValueError("One calendar ID required")
        try:
            zone = await asyncio.to_thread(validate_profile, data, identity)
        except (OSError, ValueError):
            raise ValueError("Invalid profile binding") from None
        db = data / "schedule-agent.db"
        binding = cls(
            db,
            identity,
            calendar,
            zone,
            profile_engine(db, writable=disposable_writes),
            disposable_writes,
        )
        try:
            async with initial_snapshot(binding.engine) as session:
                await binding.load(session)
        except (SQLAlchemyError, OSError, ValueError):
            await binding.engine.dispose()
            raise ValueError(
                "Invalid disposable calendar or schema"
                if disposable_writes
                else "Invalid profile binding: calendar or schema"
            ) from None
        return binding

    async def snapshot(self, name: str | UUID | None = None) -> list[Event | ItemDetail | External]:
        """One read transaction, before handing off to synchronous DAV lookup."""
        async with AsyncSession(self.engine) as session:
            await session.execute(text("BEGIN"))
            return await self.load(session, f"{name}.ics" if isinstance(name, UUID) else name)

    async def load(
        self, session: AsyncSession, name: str | None = None
    ) -> list[Event | ItemDetail | External]:
        """Resolve hrefs inside the same snapshot as the actual rows."""
        await verify_database(session, self.database, self.identity)
        record = await session.get(CalendarRecord, self.calendar)
        if record is None and self.calendar != "primary":
            raise ValueError("Unknown calendar")
        mapping = await identities(session, self.calendar, required=self.disposable_writes)
        items = select(ItemRecord).where(ItemRecord.kind != "task")
        query = event_statement().where(
            Event.calendar_id == self.calendar, Event.deleted.is_(False)
        )
        if name is not None:
            record_id = next((k for k, v in mapping.items() if v[0] == name), None)
            if record_id is None:
                try:
                    record_id = UUID(name.removesuffix(".ics"))
                except ValueError:
                    return []
                if name != f"{record_id}.ics" or record_id in mapping:
                    return []
            query = query.where(Event.id == record_id)
            items = items.where(ItemRecord.id == record_id)
        rows: list[Event | ItemDetail | External] = [
            External(row, *mapping[row.id]) if row.id in mapping else row
            for row in await session.scalars(query)
        ]
        for item in await session.scalars(items):
            value = ItemDetail.model_validate_json(item.body)
            if value.id != item.id or value.kind != item.kind:
                raise ValueError("Inconsistent item identity")
            if value.calendar_id == self.calendar:
                rows.append(External(value, *mapping[value.id]) if value.id in mapping else value)
        return rows
