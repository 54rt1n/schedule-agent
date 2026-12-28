"""Existing-only SQLite opens for CLI/MCP, with explicit first-run ownership."""

import os
from dataclasses import dataclass
from functools import cache
from importlib.metadata import entry_points
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import URL, Connection
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .contracts import CalendarConfig
from .core.settings import Settings
from .db.service import DatabaseService
from .readiness import Objects, require_current
from .storage import initialize_schema, read_config


async def open_store(settings: Settings) -> DatabaseService:
    """Shared server startup: file-backed SQLite must be a current profile."""
    url = make_url(settings.database_url)
    if url.get_backend_name() != "sqlite":
        db = DatabaseService.from_settings(settings)
        await db.initialize()
        return db
    if (
        any(value is not None for value in (url.host, url.port, url.username, url.password))
        or "?" in settings.database_url
        or (url.database and url.database.startswith("file:"))
    ):
        raise ValueError("Expected a plain SQLite profile path")
    if url.database in (None, "", ":memory:"):
        db = DatabaseService.from_settings(settings)
        await initialize_schema(db)
        return db
    config = CalendarConfig(default_timezone=settings.default_timezone)
    return await open_profile(Path(url.database), create=config)


@cache
def _extension() -> Objects | None:
    # Only installed code supplies declarations. Never import a name read from a profile.
    providers = entry_points(group="schedule_core.sqlite_schema")
    if not providers:
        return None
    if len(providers) != 1:
        raise ValueError("Ambiguous installed profile schema declarations")
    (provider,) = providers
    return provider.load()


def _engine(path: Path, mode: str) -> AsyncEngine:
    url = URL.create(
        "sqlite+aiosqlite", database=path.as_uri(), query={"mode": mode, "uri": "true"}
    )
    return create_async_engine(url, hide_parameters=True)


@dataclass(frozen=True)
class _Profile:
    path: Path
    identity: os.stat_result

    def check(self, conn: Connection) -> None:
        self.pin(conn)
        require_current(conn, extension=_extension())

    def pin(self, conn: Connection) -> None:
        actual = conn.exec_driver_sql("PRAGMA database_list").first()
        if (
            actual is None
            or actual.file != str(self.path)
            or self.path.is_symlink()
            or not os.path.samestat(self.identity, self.path.stat())
        ):
            raise ValueError("SQLite profile replaced")

    async def preflight(self) -> None:
        # Native read-only opening observes committed WAL pages, never switches journaling.
        engine = _engine(self.path, "ro")
        try:
            async with engine.connect() as conn:
                await conn.exec_driver_sql("BEGIN")
                await conn.run_sync(self.check)
        finally:
            await engine.dispose()


def _check_absence(path: Path) -> None:
    if any(os.path.lexists(str(path) + suffix) for suffix in ("", "-wal", "-shm", "-journal")):
        raise ValueError("Profile is not absent or has orphan journals")


async def _create(path: Path, config: CalendarConfig) -> None:
    _check_absence(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    config_path = path.parent / "config.json"
    publish_config = False
    if path.name == "schedule-agent.db":
        if config_path.is_symlink():
            raise ValueError("Invalid profile config")
        if config_path.exists():
            read_config(path.parent)
        else:
            publish_config = True
    # Build privately; atomic exclusive publication cannot overwrite a racing creator.
    with TemporaryDirectory(dir=path.parent) as directory:
        fresh = Path(directory) / "new.db"
        fresh.touch(mode=0o600, exist_ok=False)
        engine = _engine(fresh, "rw")
        db = DatabaseService.from_engine(engine)
        try:
            async with engine.connect() as conn:
                await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await initialize_schema(db)
            async with engine.connect() as conn:
                await conn.exec_driver_sql("BEGIN")
                await conn.run_sync(require_current, extension=_extension())
        finally:
            await db.close()
        if publish_config:
            candidate = Path(directory) / "config.json"
            candidate.write_text(config.model_dump_json(indent=2) + "\n")
        _check_absence(path)
        if publish_config:
            os.link(candidate, config_path)
        # Publish the database last. Never unlink a database another process may use.
        os.link(fresh, path)


async def open_profile(path: Path, *, create: CalendarConfig | None = None) -> DatabaseService:
    """Validate before ordinary open, then check each protected transaction again."""
    path = path.absolute()
    if path.resolve() != path:
        raise ValueError("Invalid SQLite profile path or mode")
    if not path.exists() and create is not None:
        await _create(path, create)
    if not path.is_file():
        raise ValueError("Missing SQLite profile")
    profile = _Profile(path, path.stat())
    await profile.preflight()
    engine = _engine(path, "rw")
    return DatabaseService.from_engine(engine, profile_check=profile.check)
