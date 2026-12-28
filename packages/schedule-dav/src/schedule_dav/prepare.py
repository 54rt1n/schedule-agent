"""Create a new private, disposable lab. Never called during server startup."""

import argparse
import asyncio
import sys
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from alembic.migration import MigrationContext
from alembic.operations import Operations
from schedule_core.contracts import CalendarConfig
from schedule_core.db.service import DatabaseService
from schedule_core.items import CalendarRecord
from schedule_core.storage import initialize_schema, write_config
from sqlalchemy import URL, Connection
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from .binding import database_id
from .lab_schema import LAB_SCHEMA, lab_columns


def _bootstrap(conn: Connection) -> None:
    op = Operations(MigrationContext.configure(conn))
    conn.execute(CalendarRecord.__table__.insert().values(id="lab", name="Disposable lab"))
    columns = lab_columns()
    op.create_table("dav_disposable_v2", *columns["dav_disposable_v2"])
    op.execute("INSERT INTO dav_disposable_v2 VALUES ('lab')")
    op.create_table("dav_identity", *columns["dav_identity"])
    # CLI and MCP may delete without enabling SQLite foreign keys.
    # Import claims a source identity before replacing a row. Disallow
    # takeover, including the case where an existing heading changes ID.
    for (kind, _), ddl in LAB_SCHEMA.items():
        if kind == "trigger":
            op.execute(ddl)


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
    parser.add_argument("--new-disposable", required=True, type=Path)
    parser.add_argument("--timezone", required=True)
    args = parser.parse_args()
    try:
        pin = asyncio.run(prepare(args.new_disposable, args.timezone))
    except (ValueError, OSError, ZoneInfoNotFoundError) as exc:
        parser.error(str(exc))
    sys.stdout.write(f"calendar=lab database-id={pin}\n")


if __name__ == "__main__":
    main()
