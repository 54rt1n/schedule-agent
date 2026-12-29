"""Installed CLI and production MCP against disposable SQLite profiles."""

import asyncio
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager, closing
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client
from schedule_core.core.settings import Settings
from schedule_core.profile import open_profile
from schedule_dav.binding import Binding, database_id
from schedule_dav.cards import BookBinding
from schedule_mcp.server import open_store
from sqlalchemy.exc import OperationalError

from .test_checkpoint import cli

DB = "schedule-agent.db"
WORKER = Path(__file__).with_name("mcp_worker.py")


@asynccontextmanager
async def mcp(data):
    params = StdioServerParameters(
        command=sys.executable, args=["-I", str(WORKER), str(data)], cwd=data.parent
    )
    with tempfile.TemporaryFile(mode="w+") as errors:
        async with (
            asyncio.timeout(45),
            stdio_client(params, errlog=errors) as streams,
            ClientSession(*streams) as client,
        ):
            await client.initialize()

            async def invoke(tool, **kwargs):
                reply = await client.call_tool(tool, kwargs)
                assert not reply.is_error
                assert reply.content[0].type == "text"
                return json.loads(reply.content[0].text)

            yield invoke


def reject(data, *args):
    p = subprocess.run(
        [sys.executable, "-I", "-m", "schedule_cli", "--data-dir", str(data), "--json", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=25,
        cwd=data.parent,
    )
    assert p.returncode == 1, p.stdout
    body = json.loads(p.stdout)
    assert body["success"] is False
    assert body["problem"]["code"] != "internal"
    return body["error"]


def reject_start(data):
    p = subprocess.run(
        [sys.executable, "-I", str(WORKER), str(data)],
        check=False,
        capture_output=True,
        text=True,
        input="",
        timeout=25,
        cwd=data.parent,
    )
    assert p.returncode == 1, p.stdout
    assert "profile" in p.stderr.lower()


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    path = tmp_path_factory.mktemp("startup")
    cli(path, "init", "--timezone", "America/Chicago")
    cli(path, "contacts", "create", "--name", "One")
    with closing(sqlite3.connect(path / DB)) as db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    return path


@pytest.fixture
def data(source, tmp_path):
    return shutil.copytree(source, tmp_path / "profile")


def snapshot(data):
    return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()) for p in data.iterdir()}


@pytest.mark.parametrize(
    "change",
    [
        "PRAGMA user_version=6",
        "PRAGMA user_version=0",
        "DROP TRIGGER contact_unique_email_insert",
        "DROP TRIGGER contact_unique_email_update; CREATE TRIGGER contact_unique_email_update AFTER UPDATE ON contact BEGIN SELECT 1; END",
        "ALTER TABLE contact DROP COLUMN phone_label",
        "DROP TABLE schedule_source_identity",
        "CREATE TABLE other(x TEXT)",
        "PRAGMA user_version=2",
    ],
)
def test_invalid_existing(data, change):
    with closing(sqlite3.connect(data / DB)) as db:
        db.executescript(change)
    before = snapshot(data)
    for args in [
        ("contacts", "list"),
        ("tasks", "create", "--title", "Forbidden"),
        ("calendars", "create", "--id", "other", "--name", "Forbidden"),
        ("config", "set", "--timezone", "UTC"),
        ("init",),
    ]:
        assert "schema" in reject(data, *args).lower()
        assert snapshot(data) == before
    reject_start(data)
    assert snapshot(data) == before
    reject(data, "db", "migrations", "upgrade", "--apply")
    assert snapshot(data) == before


@pytest.mark.asyncio
async def test_first_run(tmp_path):
    data = tmp_path / "first"
    data.mkdir()
    async with mcp(data) as call:
        key = (await call("create_contact", name="MCP"))["contact_id"]
        assert (await call("create_task", title="Task"))["success"]
    assert cli(data, "doctor")["schema_version"] == 5
    assert cli(data, "contacts", "get", key)["contact"]["name"] == "MCP"
    pin = database_id(data / DB)
    calendar = await Binding.open(data, pin, "primary")
    book = await BookBinding.open(data, pin, [key])
    try:
        assert await calendar.snapshot() == []
        assert (await book.snapshot())[0].name == "MCP"
    finally:
        await book.engine.dispose()
        await calendar.engine.dispose()
    async with mcp(data) as call:
        assert (await call("query_contacts"))["count"] == 1
    assert database_id(data / DB) == pin


@pytest.mark.asyncio
async def test_current_no_bootstrap(data):
    before = snapshot(data)
    async with mcp(data) as call:
        assert (await call("query_contacts"))["count"] == 1
    assert cli(data, "contacts", "list")["count"] == 1
    assert cli(data, "init")["timezone"] == "America/Chicago"
    assert snapshot(data) == before


@pytest.mark.asyncio
async def test_wal_and_command_recheck(data):
    with closing(sqlite3.connect(data / DB)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("UPDATE contact SET name='Visible'")
        writer.commit()
        assert (data / (DB + "-wal")).stat().st_size > 0
        async with mcp(data) as call:
            assert (await call("query_contacts"))["contacts"][0]["name"] == "Visible"
            assert cli(data, "contacts", "list")["contacts"][0]["name"] == "Visible"
            assert (await call("create_task", title="Allowed"))["success"]
            writer.execute("DROP TRIGGER contact_unique_email_insert")
            for name, vals in [
                ("query_contacts", {}),
                ("create_contact", {"name": "Denied"}),
                ("create_task", {"title": "Denied"}),
            ]:
                result = await call(name, **vals)
                assert result["success"] is False
                assert "schema" in result["error"].lower()
            reject(data, "tasks", "create", "--title", "Denied")
            reject_start(data)
            assert writer.execute("SELECT count(*) FROM schedule_item").fetchone() == (1,)
            assert writer.execute("SELECT count(*) FROM contact").fetchone() == (1,)


def test_absence_and_failed_opens(tmp_path):
    data = tmp_path / "missing"
    reject(data, "contacts", "list")
    assert not data.exists()
    data.mkdir()
    db = data / DB
    for suffix in ["-wal", "-shm", "-journal"]:
        orphan = data / (DB + suffix)
        orphan.write_bytes(b"orphan")
        reject_start(data)
        assert not db.exists()
        assert orphan.read_bytes() == b"orphan"
        orphan.unlink()
    db.touch()
    reject_start(data)
    assert db.read_bytes() == b""
    db.unlink()
    db.symlink_to(tmp_path / "nonexistent")
    reject_start(data)
    assert not db.exists()


@pytest.mark.asyncio
async def test_missing_after_preflight(data):
    path = data / DB
    service = await open_profile(path)
    try:
        path.rename(data / "away.db")
        with pytest.raises(OperationalError, match="unable to open"):
            async with service.get_session(writer=True):
                pytest.fail("missing database accepted")
        assert not path.exists()
        shutil.copyfile(data / "away.db", path)
        before = snapshot(data)
        with pytest.raises(ValueError, match="replaced"):
            async with service.get_session(writer=True):
                pytest.fail("replacement accepted")
        assert snapshot(data) == before
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["host", "config"])
async def test_invalid_first_run_destination(tmp_path, bad):
    if bad == "config":
        (tmp_path / "config.json").write_text("not JSON")
    prefix = "sqlite+aiosqlite://" + ("host" if bad == "host" else "") + "/"
    settings = Settings(_env_file=None, database_url=prefix + str(tmp_path / DB))
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match=r"profile|JSON"):
        await open_store(settings)
    assert snapshot(tmp_path) == before
