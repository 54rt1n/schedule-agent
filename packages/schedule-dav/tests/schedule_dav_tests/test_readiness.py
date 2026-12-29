"""Offline inspection across real profile producers; no listener or shared profile."""

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client
from schedule_core.readiness import inspect_schema
from schedule_dav.binding import Binding, database_id
from schedule_dav.cards import BookBinding

from .test_checkpoint import cli

DB = "schedule-agent.db"


def files(root):
    return {
        p.relative_to(root): (
            p.lstat().st_ino,
            p.lstat().st_mtime_ns,
            p.read_bytes() if p.is_file() else None,
        )
        for p in root.rglob("*")
    }


def check(data, state, version):
    before = files(data.parent)
    for _ in range(2):
        result = inspect_schema(data / DB)
        assert result.state == state, result
        assert result.version == version
        assert result.ready is (state == "current")
        assert files(data.parent) == before
    return result


@pytest.fixture(scope="module")
def fresh(tmp_path_factory):
    data = tmp_path_factory.mktemp("cli")
    cli(data, "init", "--timezone", "America/Chicago")
    return data


@pytest.fixture
def profile(tmp_path, fresh):
    return shutil.copytree(fresh, tmp_path / "profile")


def alter(data, sql):
    with closing(sqlite3.connect(data / DB)) as conn:
        conn.executescript(sql)


@pytest.mark.asyncio
async def test_cli_and_dav(profile):
    check(profile, "current", 5)
    pin = database_id(profile / DB)
    calendar = await Binding.open(profile, pin, "primary")
    await calendar.engine.dispose()
    key = cli(profile, "contacts", "create", "--name", "Fixture")["contact_id"]
    book = await BookBinding.open(profile, pin, [key])
    await book.engine.dispose()
    assert cli(profile, "doctor")["integrity"] == "ok"
    assert cli(profile, "db", "migrations", "upgrade")["schema_version"] == 5
    check(profile, "current", 5)


@pytest.mark.asyncio
async def test_current_profile_survives_mcp_initialization(profile):
    data = profile
    check(data, "current", 5)
    worker = Path(__file__).with_name("mcp_worker.py")
    params = StdioServerParameters(
        command=sys.executable, args=["-I", str(worker), str(data)], cwd=data
    )
    with tempfile.TemporaryFile(mode="w+") as errors:
        async with (
            asyncio.timeout(25),
            stdio_client(params, errlog=errors) as streams,
            ClientSession(*streams) as client,
        ):
            await client.initialize()
            reply = await client.call_tool("query_contacts", {})
            assert not reply.is_error
            assert reply.content[0].type == "text"
            payload = json.loads(reply.content[0].text)
            assert payload["success"] is True
            assert payload["contacts"] == []
    check(data, "current", 5)


def test_absent_empty_invalid_and_indirect(tmp_path):
    data = tmp_path / "never-created"
    check(data, "absent", None)
    data.mkdir()
    db = data / DB
    db.touch()
    check(data, "empty", 0)
    db.write_bytes(b"not a database")
    check(data, "unknown", None)
    db.unlink()
    db.symlink_to(tmp_path / "missing")
    check(data, "unknown", None)


@pytest.mark.parametrize(
    ("sql", "state", "version"),
    [
        ("PRAGMA user_version=0", "unversioned", 0),
        ("PRAGMA user_version=1", "incompatible", 1),
        ("PRAGMA user_version=3", "incompatible", 3),
        ("PRAGMA user_version=4", "incompatible", 4),
        ("PRAGMA user_version=6", "newer", 6),
        ("ALTER TABLE event DROP COLUMN properties", "incompatible", 5),
        ("DROP TABLE schedule_source_identity", "incompatible", 5),
        (
            "DROP TABLE participant; CREATE TABLE participant(id CHAR(32) NOT NULL PRIMARY KEY, event_id CHAR(32) NOT NULL REFERENCES event, position INTEGER NOT NULL, contact_id CHAR(32) REFERENCES contact(id), attendee JSON)",
            "unknown",
            5,
        ),
        (
            "DROP TABLE participant; CREATE TABLE participant(id CHAR(32) NOT NULL PRIMARY KEY, event_id CHAR(32) NOT NULL, position INTEGER NOT NULL, contact_id CHAR(32) REFERENCES contact(id), attendee JSON)",
            "incompatible",
            5,
        ),
        ("ALTER TABLE contact DROP COLUMN phone_label", "incompatible", 5),
        ("DROP INDEX ix_contact_email", "incompatible", 5),
        (
            "DROP INDEX ix_contact_email;CREATE INDEX ix_contact_email ON contact(email)",
            "incompatible",
            5,
        ),
        ("DROP TRIGGER contact_unique_email_update", "incompatible", 5),
        (
            "DROP TRIGGER contact_unique_email_insert; CREATE TRIGGER contact_unique_email_insert AFTER INSERT ON contact BEGIN SELECT 1; END",
            "unknown",
            5,
        ),
        ("CREATE TABLE alembic_version(version_num TEXT)", "unknown", 5),
        ("CREATE TABLE dav_disposable_v2(calendar TEXT)", "unknown", 5),
        (
            "INSERT INTO participant VALUES ('abc','missing',0,NULL,json_object('address','mailto:private@example.org'))",
            "incompatible",
            5,
        ),
    ],
)
def test_shapes(profile, sql, state, version):
    alter(profile, sql)
    result = check(profile, state, version)
    assert "private@example.org" not in repr(result)


def test_missing_roster_revision(profile):
    alter(profile, "ALTER TABLE event DROP COLUMN dtstamp")
    check(profile, "incompatible", 5)


def test_unrecognized_database(tmp_path):
    data = tmp_path / "unrelated"
    data.mkdir()
    alter(data, "CREATE TABLE unrelated(k INTEGER)")
    check(data, "unknown", 0)


def test_wal_must_not_report_stale_schema(profile):
    with closing(sqlite3.connect(profile / DB)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA user_version=6")
        assert (profile / (DB + "-wal")).stat().st_size > 0
        check(profile, "unknown", None)
    check(profile, "newer", 6)


def test_rollback_journal(profile):
    sidecar = profile / (DB + "-journal")
    sidecar.write_bytes(b"pending")
    check(profile, "unknown", None)


def test_first_read_does_not_depend_on_access_time(profile):
    db = profile / DB
    os.utime(db, (1, db.stat().st_mtime))
    assert inspect_schema(db).ready


def test_empty_sqlite_and_special_path(tmp_path):
    data = tmp_path / "a ?#%"
    data.mkdir()
    alter(data, "VACUUM")
    check(data, "empty", 0)
