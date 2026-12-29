"""Explicitly provision calendar identities. Never run during server startup."""

import argparse
import asyncio
import sys
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from schedule_core.contracts import CalendarConfig
from schedule_core.db.dav_schema import DAV_SCHEMA
from schedule_core.db.service import DatabaseService
from schedule_core.items import CalendarRecord
from schedule_core.storage import initialize_schema, write_config
from sqlalchemy import URL, Connection, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from .binding import database_id, profile_engine, validate_profile, verify_database


def _bootstrap(conn: Connection, calendar: str = "lab") -> None:
    if calendar == "lab":
        conn.execute(CalendarRecord.__table__.insert().values(id="lab", name="Disposable lab"))
    for ddl in DAV_SCHEMA.values():
        conn.exec_driver_sql(ddl)
    conn.exec_driver_sql("INSERT INTO dav_collection VALUES (?)", (calendar,))


async def provision(data: Path, pin: str) -> None:
    validate_profile(data, pin)
    path = data / "schedule-agent.db"
    engine = profile_engine(path, writable=True)
    try:
        async with AsyncSession(engine) as session:
            conn = await session.connection()
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
            await verify_database(session, path, pin)
            if await conn.scalar(text("SELECT 1 FROM sqlite_schema WHERE name='dav_collection'")):
                raise ValueError("Already provisioned")
            await conn.run_sync(_bootstrap, "primary")
            await verify_database(session, path, pin)
            await session.commit()
    finally:
        await engine.dispose()


async def prepare(data: Path, timezone: str) -> str:
    config = CalendarConfig(default_timezone=timezone)
    if not data.is_absolute() or data.resolve() != data:
        raise ValueError("Require a canonical absolute path")
    data.mkdir(mode=0o700, parents=False, exist_ok=False)
    path = data / "schedule-agent.db"
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(path)))
    db = DatabaseService(engine, sessionmaker(engine, class_=AsyncSession))
    try:
        await initialize_schema(db)
        async with engine.begin() as conn:
            await conn.run_sync(_bootstrap)
    finally:
        await engine.dispose()
    # Publish config last: an interrupted bootstrap is not a bindable profile.
    write_config(data, config)
    return database_id(path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--new-disposable", type=Path)
    mode.add_argument("--prepare-primary", type=Path)
    parser.add_argument("--database-id")
    parser.add_argument("--timezone")
    args = parser.parse_args()
    try:
        if args.prepare_primary:
            if not args.database_id or args.timezone:
                parser.error("Primary requires --database-id and existing timezone")
            asyncio.run(provision(args.prepare_primary, args.database_id))
            return
        if not args.timezone or args.database_id:
            parser.error("New disposable requires --timezone only")
        pin = asyncio.run(prepare(args.new_disposable, args.timezone))
    except (ValueError, OSError, ZoneInfoNotFoundError) as exc:
        parser.error(str(exc))
    sys.stdout.write(f"calendar=lab database-id={pin}\n")


if __name__ == "__main__":
    main()
