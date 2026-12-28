# sa/db/service.py
# Copyright (C) 2025 Martin Bukowski

"""Database service for the scheduling agent."""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from sqlalchemy import Connection, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from schedule_core.core.settings import Settings
from schedule_core.core.logging_config import get_logger

logger = get_logger(__name__)


def enforce_sqlite_keys(engine: AsyncEngine) -> None:
    """Check each pooled connection before a transaction can disable the pragma."""

    @event.listens_for(engine.sync_engine, "checkout")
    def enforce_keys(connection, record, proxy) -> None:
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA foreign_keys")
            if cursor.fetchone() != (1,):
                raise RuntimeError("SQLite foreign keys unavailable")
        finally:
            cursor.close()


class DatabaseService:
    """Manages database engine, session factory, and sessions."""

    def __init__(
        self,
        engine: AsyncEngine,
        session_factory: sessionmaker,
        *,
        profile_check: Callable[[Connection], None] | None = None,
    ):
        """Initialize with an existing engine and session factory."""
        if not engine:
            raise ValueError("DatabaseService requires an AsyncEngine.")
        if not session_factory:
            raise ValueError("DatabaseService requires a sessionmaker factory.")
        self.engine = engine
        if engine.dialect.name == "sqlite":
            enforce_sqlite_keys(engine)
        self.session_factory = session_factory
        self.profile_check = profile_check
        logger.info("DatabaseService initialized.")

    @classmethod
    def from_engine(
        cls, engine: AsyncEngine, *, profile_check: Callable[[Connection], None] | None = None
    ) -> "DatabaseService":
        return cls(engine, cls._create_session_factory(engine), profile_check=profile_check)

    @classmethod
    def from_settings(cls, settings: Settings) -> "DatabaseService":
        """Factory method to create a DatabaseService instance from Settings."""
        if not settings.database_url:
            raise ValueError("Database URL not found in settings.")

        engine = cls._create_engine(db_url=settings.database_url, log_level=settings.log_level)
        logger.info(f"DatabaseService created from settings for DB: {settings.database_url}")
        return cls.from_engine(engine)

    @staticmethod
    def _create_engine(db_url: str, log_level: str) -> AsyncEngine:
        """Creates the SQLAlchemy async engine."""
        url = make_url(db_url)
        if url.get_backend_name() == "sqlite" and url.database not in (None, "", ":memory:"):
            Path(url.database).parent.mkdir(parents=True, exist_ok=True)
        connect_args = {"check_same_thread": False} if db_url.startswith("sqlite") else {}
        echo = False
        try:
            engine = create_async_engine(
                db_url,
                echo=echo,
                hide_parameters=True,
                future=True,
                connect_args=connect_args,
                pool_pre_ping=True,
                pool_recycle=3600,  # Consider making pool settings configurable via Settings
            )
            logger.info("Async database engine configured", db_url=db_url, echo=echo)

            # --- SQLite WAL Mode Optimization ---
            if db_url.startswith("sqlite"):

                @event.listens_for(engine.sync_engine, "connect")
                def _enable_wal(dbapi_con, connection_record):
                    cursor = dbapi_con.cursor()
                    try:
                        cursor.execute("PRAGMA journal_mode=WAL;")
                        logger.debug("SQLite WAL mode enabled")
                    except Exception as e:
                        logger.warning("Failed to enable WAL mode for SQLite", error=str(e))
                    finally:
                        cursor.close()

            return engine
        except Exception as e:
            logger.exception("Failed to create database engine", error=str(e), db_url=db_url)
            raise RuntimeError(f"Failed to create database engine for {db_url}: {e}") from e

    @staticmethod
    def _create_session_factory(engine: AsyncEngine) -> sessionmaker:
        """Creates the SQLAlchemy session factory."""
        logger.debug("Creating session factory")
        return sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
            autocommit=False,
        )

    @asynccontextmanager
    async def get_session(self, *, writer: bool = False) -> AsyncGenerator[AsyncSession, None]:
        """Provide a transactional scope around a series of operations."""
        if self.session_factory is None:
            # This case should ideally not happen if constructed correctly
            logger.error("Session factory not available in DatabaseService")
            raise RuntimeError("Session factory not initialized.")

        session: AsyncSession = self.session_factory()
        logger.debug(f"Session {id(session)} acquired from factory.")
        try:
            if writer and session.get_bind().dialect.name == "sqlite":
                await session.execute(text("BEGIN IMMEDIATE"))
            elif self.profile_check is not None:
                await session.execute(text("BEGIN"))
            if self.profile_check is not None:
                connection = await session.connection()
                await connection.run_sync(self.profile_check)
            yield session
            # Commit is expected to be called by the user of the session
            # logger.debug(f"Session {id(session)} commit successful (if called).")
        except Exception as e:
            logger.debug(f"Rolling back session: {type(e).__name__}")
            await session.rollback()
            raise  # Re-raise the exception after rollback
        finally:
            await session.close()
            logger.debug(f"Session {id(session)} closed.")

    async def initialize(self):
        """Initialize the database by creating all tables based on SQLModel metadata."""
        logger.info("Initializing database tables (SQLModel.metadata.create_all)")
        async with self.engine.begin() as conn:
            try:
                # In a real app, consider Alembic migrations for production
                await conn.run_sync(SQLModel.metadata.create_all)
                logger.info("Database tables created/verified successfully.")
            except Exception as e:
                logger.exception("Failed during database table initialization", error=str(e))
                raise RuntimeError(f"Failed to initialize database tables: {e}") from e

    async def close(self):
        """Dispose of the database engine connections."""
        if self.engine:
            logger.info("Closing database connections (disposing engine)")
            await self.engine.dispose()
            logger.info("Database engine disposed.")
