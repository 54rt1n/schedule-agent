import asyncio
import base64
import json
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from aiohttp import web
from mcp import ClientSession, StdioServerParameters, stdio_client
from schedule_dav.binding import Binding, database_id
from schedule_dav.service import application, tls_context
from sqlalchemy.exc import OperationalError

ZONE = "America/Chicago"


def cli(data: Path, *args: str) -> dict:
    output = subprocess.check_output(
        [sys.executable, "-I", "-m", "schedule_cli", "--data-dir", str(data), "--json", *args],
        cwd=data.parent,
        timeout=30,
    )
    return json.loads(output)


def event(data: Path, title: str, calendar: str, hour: int) -> str:
    fields = {
        "title": title,
        "calendar_id": calendar,
        "start_time": f"2031-01-08T{hour:02}:00:00Z",
        "end_time": f"2031-01-08T{hour + 1:02}:00:00Z",
    }
    return cli(data, "events", "create", "--data", json.dumps(fields))["event_id"]


@pytest.fixture(scope="module")
def profiles(tmp_path_factory):
    root = tmp_path_factory.mktemp("profiles")
    a, b = root / "alpha", root / "beta"
    cli(a, "init", "--timezone", ZONE)
    cli(b, "init", "--timezone", "UTC")
    return (
        a,
        b,
        event(a, "Fixture", "primary", 3),
        event(a, "Hidden", "other", 6),
        event(b, "Private", "primary", 3),
    )


@pytest.mark.asyncio
async def test_fail_closed(tmp_path, profiles):
    a, b, *_ = profiles
    identity = database_id(a / "schedule-agent.db")
    for data, calendar in [
        (a, "unknown"),
        (b, "primary"),
        (a, ""),
        (Path(), "primary"),
        (tmp_path / "absent", "primary"),
    ]:
        with pytest.raises(ValueError, match=r"calendar|profile binding"):
            await Binding.open(data, identity, calendar)
    assert not list(tmp_path.iterdir())
    db = tmp_path / "schedule-agent.db"
    db.touch()
    pin = database_id(db)
    with pytest.raises(ValueError, match="profile binding"):
        await Binding.open(tmp_path, pin, "primary")
    config = tmp_path / "config.json"
    config.write_text((a / "config.json").read_text())
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA user_version=1")
    original = db.read_bytes()
    with pytest.raises(ValueError, match="profile binding"):
        await Binding.open(tmp_path, pin, "primary")
    assert db.read_bytes() == original


@pytest.mark.asyncio
async def test_storage_identity_and_read_only(tmp_path):
    status = cli(tmp_path, "init", "--timezone", ZONE)
    db = Path(status["database"])
    pin = database_id(db)
    config = tmp_path / "config.json"
    original = config.read_bytes()
    for invalid in ("{}", '{"default_timezone":"UTC","default_timezone":"America/Chicago"}', "bad"):
        config.write_text(invalid)
        with pytest.raises(ValueError, match="profile binding"):
            await Binding.open(tmp_path, pin, "primary")
    config.write_bytes(original)
    binding = await Binding.open(tmp_path, pin, "primary")
    try:
        async with binding.engine.connect() as conn:
            with pytest.raises(OperationalError, match="readonly"):
                await conn.exec_driver_sql("CREATE TABLE forbidden(id INTEGER)")
        db.rename(tmp_path / "previous.db")
        db.touch()
        with pytest.raises(ValueError, match="replaced"):
            await binding.snapshot()
    finally:
        await binding.engine.dispose()


def test_repeated_profile_argument_rejected():
    result = subprocess.run(
        [sys.executable, "-I", "-m", "schedule_dav", "--data-dir", "a", "--data-dir", "b"],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2
    assert b"Repeated --data-dir" in result.stderr


async def check_mcp(data: Path, uid: str, errors) -> str:
    worker = Path(__file__).with_name("mcp_worker.py")
    params = StdioServerParameters(
        command=sys.executable, args=["-I", str(worker), str(data)], cwd=data
    )
    async with (
        asyncio.timeout(30),
        stdio_client(params, errlog=errors) as streams,
        ClientSession(*streams) as client,
    ):
        await client.initialize()
        # 03:00 UTC on the 8th belongs to the 7th only in the chosen profile zone.
        result = await client.call_tool(
            "query_schedule", {"date": "2031-01-07", "view": "occurrences"}
        )
        assert uid in result.model_dump_json()
        assert "Fixture" in result.model_dump_json()
        marker = await client.call_tool("create_contact", {"name": "Profile marker"})
        assert not marker.is_error
        assert marker.content[0].type == "text"
        return json.loads(marker.content[0].text)["contact_id"]


async def request(server, contexts, method, path, token, *, extra="", body="", depth="1") -> bytes:
    # Real TLS and HTTP parsing, but no listening socket, DNS or external network.
    loop = asyncio.get_running_loop()
    left, right = socket.socketpair()
    with left, right:
        (transport, _), (reader, writer) = await asyncio.gather(
            loop.connect_accepted_socket(server, left, ssl=contexts[0]),
            asyncio.open_connection(sock=right, ssl=contexts[1], server_hostname="localhost"),
        )
        try:
            key = base64.b64encode(f"casey@example.org:{token}".encode()).decode()
            if body:
                media = "text/calendar" if method == "PUT" else "application/xml"
                extra += f"Content-Type: {media}; charset=utf-8\r\nContent-Length: {len(body.encode())}\r\n"
            writer.write(
                (
                    f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
                    f"Authorization: Basic {key}\r\nDepth: {depth}\r\n{extra}\r\n{body}"
                ).encode()
            )
            await writer.drain()
            return await asyncio.wait_for(reader.read(), 5)
        finally:
            writer.close()
            await writer.wait_closed()
            transport.close()


def certificates(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
            "-keyout",
            key,
            "-out",
            cert,
        ],
        capture_output=True,
        check=True,
    )
    return tls_context(cert, key), ssl.create_default_context(cafile=str(cert))


@pytest.mark.asyncio
async def test_cli_mcp_then_dav(tmp_path, profiles, caplog, record_property):
    a, b, uid, hidden, private = profiles
    status = cli(a, "status")
    db = Path(status["database"])
    assert db.samefile(a / "schedule-agent.db")
    assert not db.samefile(b / "schedule-agent.db")
    with tempfile.TemporaryFile(mode="w+") as errors:
        marker = await check_mcp(a, uid, errors)
    # Prove the worker used the selected store, not just a URL printed at startup.
    assert cli(a, "contacts", "get", marker)["contact"]["name"] == "Profile marker"
    assert cli(b, "contacts", "list")["count"] == 0
    binding = await Binding.open(a, database_id(db), "primary")
    assert binding.timezone == status["timezone"] == ZONE
    record_property("database_pin_prefix", binding.identity[:12])
    record_property("timezone", binding.timezone)
    token = secrets.token_urlsafe(32)
    secret = tmp_path / "token"
    secret.touch(mode=0o600)
    secret.write_text(token)
    contexts = certificates(tmp_path)
    runner = web.AppRunner(application(binding, secret), access_log=None)
    await runner.setup()
    try:

        async def call(method, path, code, password=token, extra=""):
            reply = await request(runner.server, contexts, method, path, password, extra=extra)
            assert reply.split()[1] == str(code).encode(), reply[:200]
            for denied in (hidden, private, "Hidden", "Private"):
                assert denied.encode() not in reply
            return reply

        path = f"/primary/{uid}.ics"
        listing = await call("PROPFIND", "/primary/", 207)
        assert b"urn:ietf:params:xml:ns:caldav" in listing
        assert path.encode() in listing
        assert b"Fixture" not in await call("GET", path, 401, "wrong")
        assert uid.encode() not in await call("PROPFIND", "/primary/", 401, "wrong")
        await call("PROPFIND", "/other/", 404)
        await call("GET", f"/primary/{hidden}.ics", 404)
        await call("GET", f"/primary/{private}.ics", 404)
        await call("GET", f"/beta/primary/{private}.ics", 404)
        for method in ("PUT", "DELETE", "MOVE", "POST", "PROPPATCH"):
            await call(method, path, 405)
        reply = await call("GET", path, 200)
        assert b"SUMMARY:Fixture" in reply
        assert f"UID:{uid}".encode() in reply
        assert ZONE.encode() in reply
        tag = next(line for line in reply.splitlines() if line.lower().startswith(b"etag:"))
        await call("GET", path, 304, extra=f"If-None-Match: {tag.split()[1].decode()}\r\n")
        secret.chmod(0o644)
        await call("GET", path, 401)
        secret.chmod(0o600)
        rotated = secrets.token_urlsafe(32)
        secret.write_text(rotated)
        await call("GET", path, 401)
        await call("GET", path, 200, rotated)
        # No cached copy: changes by another writer are visible on the next request.
        cli(a, "events", "update", uid, "--data", '{"title":"Changed"}')
        changed = await call("GET", path, 200, rotated)
        assert b"SUMMARY:Changed" in changed
        assert tag not in changed
        cli(a, "events", "update", uid, "--data", '{"rrule":"FREQ=DAILY;COUNT=2"}')
        assert uid.encode() in await call("PROPFIND", "/primary/", 207, rotated)
        assert b"RRULE:FREQ=DAILY;COUNT=2" in await call("GET", path, 200, rotated)
        # The second 01:30 in a fall-back cannot anchor a local RFC recurrence.
        # Its failed serialization must not block a different individual GET.
        point = cli(
            a,
            "events",
            "create",
            "--data",
            json.dumps(
                {"kind": "point", "title": "Second fold", "start": "2030-11-03T01:30:00-06:00"}
            ),
        )["event_id"]
        point_path = f"/primary/{point}.ics"
        assert b"DTSTART:20301103T073000Z" in await call("GET", point_path, 200, rotated)
        cli(a, "events", "update", point, "--data", '{"rrule":"FREQ=WEEKLY;COUNT=2"}')
        await call("GET", point_path, 503, rotated)
        assert uid.encode() not in await call("PROPFIND", "/primary/", 503, rotated)
        assert uid.encode() in await call("GET", path, 200, rotated)
        secret.unlink()
        await call("GET", path, 401, rotated)
        assert token not in caplog.text
        assert base64.b64encode(f"casey@example.org:{token}".encode()).decode() not in caplog.text
        assert "SUMMARY:Fixture" not in caplog.text
    finally:
        await runner.cleanup()
