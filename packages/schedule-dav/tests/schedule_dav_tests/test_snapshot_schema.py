"""Real SQLite snapshots; no service, credentials, or shared profiles."""

import shutil
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest
from schedule_dav.binding import Binding, database_id, verify_database
from schedule_dav.cards import BookBinding
from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .test_checkpoint import cli, event

DB = "schedule-agent.db"
pytestmark = pytest.mark.asyncio


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    data = tmp_path_factory.mktemp("active")
    cli(data, "init")
    event(data, "Before", "primary", 3)
    key = cli(data, "contacts", "create", "--name", "Before")["contact_id"]
    return data, key


@pytest.fixture
def profile(source, tmp_path):
    data, key = source
    return shutil.copytree(data, tmp_path / "data"), key


async def both(data, key):
    pin = database_id(data / DB)
    return await Binding.open(data, pin, "primary"), await BookBinding.open(data, pin, [key])


async def denied(data, key, pin):
    with pytest.raises(ValueError, match=r"profile binding|schema"):
        await Binding.open(data, pin, "primary")
    with pytest.raises(ValueError, match=r"profile binding|schema"):
        await BookBinding.open(data, pin, [key])


async def test_wal(profile):
    data, key = profile
    db = data / DB
    with closing(sqlite3.connect(db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.executescript(
            "BEGIN; UPDATE event SET title='First'; UPDATE contact SET name='First'; COMMIT;"
        )
        assert (data / (DB + "-wal")).stat().st_size > 0
        calendar, book = await both(data, key)
        statements = []

        def trace(_conn, _cursor, statement, *_args):
            statements.append(statement.lower())

        try:
            for binding in [calendar, book]:
                sa_event.listen(binding.engine.sync_engine, "before_cursor_execute", trace)
            async with AsyncSession(calendar.engine) as cs, AsyncSession(book.engine) as bs:
                for session in [cs, bs]:
                    await session.execute(text("BEGIN"))
                    await verify_database(session, db, calendar.identity)
                writer.executescript(
                    "BEGIN; UPDATE event SET title='Second'; UPDATE contact SET name='Second'; COMMIT;"
                )
                assert (await calendar.load(cs))[0].title == "First"
                assert (await book.load(bs))[0].name == "First"
                assert (await calendar.snapshot())[0].title == "Second"
                assert (await book.snapshot())[0].name == "Second"
                writer.execute("DROP TRIGGER contact_unique_email_insert")
                assert (await calendar.load(cs))[0].title == "First"
                assert (await book.load(bs))[0].name == "First"
                for binding in [calendar, book]:
                    with pytest.raises(ValueError, match="schema"):
                        await binding.snapshot()
            assert any("sqlite_schema" in s for s in statements)
            assert not any(
                op in s
                for s in statements
                for op in ("integrity_check", "quick_check", "foreign_key_check")
            )
            await denied(data, key, calendar.identity)
        finally:
            await calendar.engine.dispose()
            await book.engine.dispose()


@pytest.mark.parametrize(
    "change",
    [
        "DROP TRIGGER contact_unique_email_update",
        "DROP TRIGGER contact_unique_email_insert; CREATE TRIGGER contact_unique_email_insert AFTER INSERT ON contact BEGIN SELECT 1; END",
        "ALTER TABLE contact DROP COLUMN phone_label",
        "PRAGMA user_version=6",
        "PRAGMA user_version=0",
        "CREATE TABLE dav_identity(fake TEXT)",
        "CREATE TABLE unrelated(k INTEGER)",
        "DROP INDEX ix_contact_email",
    ],
)
async def test_drift(profile, change):
    data, key = profile
    calendar, book = await both(data, key)
    try:
        with closing(sqlite3.connect(data / DB)) as writer:
            writer.executescript(change)
            before = writer.execute("SELECT * FROM sqlite_schema").fetchall()
            for binding in (calendar, book):
                with pytest.raises(ValueError, match="schema"):
                    await binding.snapshot()
            await denied(data, key, calendar.identity)
            assert writer.execute("SELECT * FROM sqlite_schema").fetchall() == before
    finally:
        await calendar.engine.dispose()
        await book.engine.dispose()


async def test_transaction_required(profile):
    data, key = profile
    for binding in await both(data, key):
        try:
            async with AsyncSession(binding.engine) as session:
                await session.execute(text("SELECT 1"))
                with pytest.raises(ValueError, match="transaction"):
                    await verify_database(session, data / DB, binding.identity)
                await session.execute(text("BEGIN"))
                await session.execute(text("CREATE TEMP VIEW contact AS SELECT 1"))
                with pytest.raises(ValueError, match="temporary schema"):
                    await binding.load(session)
        finally:
            await binding.engine.dispose()


async def test_missing_wrong_replaced(profile, tmp_path):
    data, key = profile
    db = data / DB
    pin = database_id(db)
    absent = tmp_path / "missing"
    await denied(absent, key, pin)
    assert not absent.exists()
    other = shutil.copytree(data, tmp_path / "other")
    await denied(other, key, pin)
    calendar, book = await both(data, key)
    try:
        wrong = await Binding.open(other, database_id(other / DB), "primary")
        try:
            async with AsyncSession(wrong.engine) as session:
                await session.execute(text("BEGIN"))
                for binding in (calendar, book):
                    with pytest.raises(ValueError, match="replaced"):
                        await binding.load(session)
        finally:
            await wrong.engine.dispose()
        db.rename(data / "previous")
        (other / DB).replace(db)
        for binding in (calendar, book):
            with pytest.raises(ValueError, match="replaced"):
                await binding.snapshot()
        db.unlink()
        await denied(data, key, pin)
        assert not db.exists()
    finally:
        await calendar.engine.dispose()
        await book.engine.dispose()


async def test_lab(prepared):
    db = prepared / DB
    pin = database_id(db)
    key = str(uuid4())
    calendar = await Binding.open(prepared, pin, "lab", disposable_writes=True)
    book = await BookBinding.open(prepared, pin, [key])
    try:
        assert await calendar.snapshot() == []
        assert await book.snapshot() == []
        with closing(sqlite3.connect(db)) as writer:
            writer.executescript(
                "DROP TRIGGER dav_cleanup; CREATE TRIGGER dav_cleanup AFTER DELETE ON event BEGIN SELECT 1; END;"
            )
        for binding in (calendar, book):
            with pytest.raises(ValueError, match="schema"):
                await binding.snapshot()
        with pytest.raises(ValueError, match="disposable"):
            await Binding.open(prepared, pin, "lab", disposable_writes=True)
    finally:
        await calendar.engine.dispose()
        await book.engine.dispose()
