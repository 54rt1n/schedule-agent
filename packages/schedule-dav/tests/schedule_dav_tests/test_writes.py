"""M4: disposable databases and authenticated TLS socket pairs only."""

import asyncio
import secrets
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import pytest
from aiohttp import web
from mcp import ClientSession, StdioServerParameters, stdio_client
from schedule_dav.binding import Binding, database_id
from schedule_dav.service import application

from .test_checkpoint import certificates, cli, event, request
from .test_mount import exchange, running
from .test_protocol import NS, PROPS, C, D, find, properties, query, responses
from .test_series import change, create, restart

ROOT = "/lab/"
NAME = "phone-1.ics"
PATH = ROOT + NAME
NEW = "If-None-Match: *\r\n"
BODY = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Lab//EN
BEGIN:VEVENT
UID:external@example.org
DTSTAMP:20310101T010000Z
DTSTART:20310108T120000Z
DTEND:20310108T130000Z
SUMMARY:Lunch
DESCRIPTION:Notes
X-SCHEDULE-DESCRIPTION:Separate
LOCATION:Café
END:VEVENT
END:VCALENDAR
""".replace("\n", "\r\n")


def match(tag):
    return f"If-Match: {tag}\r\n"


@pytest.fixture
def lab(tmp_path):
    data = tmp_path / "data"
    cli(data, "init", "--timezone", "America/Chicago")
    cli(data, "calendars", "create", "--id", "lab", "--name", "Lab")
    before = event(data, "Backup", "lab", 3)
    copy = tmp_path / "backup"
    assert cli(data, "backup", "create", str(copy))["integrity"] == "ok"
    restored = tmp_path / "restored"
    assert cli(restored, "backup", "restore", str(copy), "--apply")["integrity"] == "ok"
    assert cli(restored, "events", "get", before) == cli(data, "events", "get", before)
    cli(restored, "events", "delete", before)
    return restored


@asynccontextmanager
async def server(data, *, enable=True, binding=None):
    db = data / "schedule-agent.db"
    if binding is None:
        binding = await Binding.open(data, database_id(db), "lab", disposable_writes=enable)
    secret = data / "test-token"
    secret.touch(mode=0o600)
    password = secrets.token_urlsafe(32)
    secret.write_text(password)
    contexts = certificates(data)
    runner = web.AppRunner(application(binding, secret), access_log=None)
    await runner.setup()

    async def call(method="PUT", path=PATH, body=None, condition="", *, status=None, auth=True):
        if body is None:
            body = BODY if method == "PUT" else ""
        raw = await request(
            runner.server,
            contexts,
            method,
            path,
            password if auth else "wrong",
            body=body,
            extra=condition,
        )
        fields, payload = raw.split(b"\r\n\r\n", 1)
        line, *headers = fields.decode().split("\r\n")
        code = int(line.split()[1])
        if status is None:
            return code
        assert code == status, line
        values = {k.lower(): v.strip() for k, v in (h.split(":", 1) for h in headers)}
        if method == "PUT" and code in (201, 204):
            assert not {"etag", "last-modified"} & values.keys()
        return values.get("etag"), payload.decode()

    try:
        yield call
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_private_rejection_log(prepared, caplog):
    async with server(prepared) as call:
        for key, expected in (("ORGANIZER", "ORGANIZER"), ("X-PRIVATE-MARKER", "other")):
            caplog.clear()
            body = BODY.replace("SUMMARY:Lunch", f"SUMMARY:Lunch\r\n{key}:mailto:secret@example.org")
            await call(body=body, condition=NEW, status=422)
            assert f"PUT 422 Unsupported content line field={expected}" in caplog.text
            assert "fields=" in caplog.text
            assert "DESCRIPTION" in caplog.text
            for private in ("Lunch", "secret@example.org", "X-PRIVATE-MARKER", NAME):
                assert private not in caplog.text
        await call("GET", status=404)


@pytest.mark.asyncio
async def test_opt_in(lab):
    db = lab / "schedule-agent.db"
    for calendar in ("primary", "lab"):
        with pytest.raises(ValueError, match="disposable"):
            await Binding.open(lab, database_id(db), calendar, disposable_writes=True)


@pytest.mark.asyncio
async def test_cli_restart(prepared):
    token = prepared / "keyfile"
    token.touch(mode=0o600)
    token.write_text(secrets.token_urlsafe(32))
    _, trust = certificates(prepared)
    args = [
        sys.executable,
        "-I",
        "-m",
        "schedule_dav",
        "--data-dir",
        str(prepared),
        "--database-id",
        database_id(prepared / "schedule-agent.db"),
        "--calendar",
        "lab",
        "--credential-file",
        str(token),
        "--certificate",
        str(prepared / "cert.pem"),
        "--key",
        str(prepared / "key.pem"),
    ]
    url = "/nested" + PATH
    password = token.read_text()
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "lab.sock"
        async with running(path, [*args, "--disposable-writes"], "/nested/", tls=trust):
            await exchange(path, trust, password, "PUT", url, condition=NEW, body=BODY, status=201)
            body = await exchange(path, trust, password, "GET", url, status=200)
        async with running(path, args, "/nested/", tls=trust):
            projected = await exchange(path, trust, password, "GET", url, status=200)
            assert b"DESCRIPTION:Notes" in body
            assert projected == body.replace(b"DESCRIPTION:Notes\r\n", b"").replace(
                b"X-SCHEDULE-DESCRIPTION:Separate\r\n", b""
            )
            await exchange(path, trust, password, "DELETE", url, status=405)
        assert not path.exists()


@pytest.mark.asyncio
async def test_roundtrip(prepared):
    async with server(prepared) as call:
        _, xml = await call("PROPFIND", ROOT, find("<d:current-user-privilege-set/>"), status=207)
        privileges = properties(responses(xml)[ROOT])[D + "current-user-privilege-set"]
        assert {p[0].tag for p in privileges} == {
            D + "read",
            D + "bind",
            D + "unbind",
            D + "write-content",
        }
        await call(condition=NEW, status=401, auth=False)
        await call(status=428)
        await call(condition=NEW, status=201)
        await call(condition=NEW, status=412)
        await call(path=ROOT + "other.ics", condition=NEW, status=409)
        tag, body = await call("GET", status=200)
        assert "UID:external@example.org" in body
        multi = f"<c:calendar-multiget {NS}>{PROPS}<d:href>{PATH}</d:href></c:calendar-multiget>"
        _, xml = await call("REPORT", ROOT, multi, status=207)
        props = properties(responses(xml)[PATH])
        assert props[D + "getetag"].text == tag
        assert props[C + "calendar-data"].text.replace("\r\n", "\n") == body.replace("\r\n", "\n")
        assert set(responses((await call("REPORT", ROOT, query(), status=207))[1])) == {PATH}
        await call("DELETE", status=428)
        for invalid in [match("*"), match("W/" + tag), match(tag) + match(tag), match(tag) + NEW]:
            await call(condition=invalid, status=400)
        await call("DELETE", ROOT, condition=match(tag), status=405)
        await call(path="/primary/" + NAME, condition=NEW, status=404)
        await call(
            body=body.replace("Lunch", "Dinner").replace("X-SCHEDULE-DESCRIPTION:Separate\r\n", ""),
            condition=match(tag),
            status=204,
        )
        await call("DELETE", condition=match(tag), status=412)
        fresh, edited = await call("GET", status=200)
        assert tag != fresh
        assert "X-SCHEDULE-DESCRIPTION:Separate" in edited
    assert restart(prepared, "lab") == {NAME: (fresh, edited.encode())}
    with sqlite3.connect(prepared / "schedule-agent.db") as conn:
        uid = conn.execute("select id from event").fetchone()[0]
    record = cli(prepared, "events", "get", uid)["event"]
    assert (record["title"], record["notes"], record["description"], record["location"]) == (
        "Dinner",
        "Notes",
        "Separate",
        "Café",
    )
    async with server(prepared, enable=False) as call:
        public_tag, public_body = await call("GET", status=200)
        assert public_tag != fresh
        assert public_body == edited.replace("DESCRIPTION:Notes\r\n", "").replace(
            "X-SCHEDULE-DESCRIPTION:Separate\r\n", ""
        )
        await call("DELETE", condition=match(fresh), status=405)
    async with server(prepared) as call:
        await call("DELETE", condition=match(fresh), status=204)
        await call("DELETE", condition=match(fresh), status=412)
        await call("GET", status=404)
    assert restart(prepared, "lab") == {}
    with sqlite3.connect(prepared / "schedule-agent.db") as conn:
        assert conn.execute("select count(*) from event").fetchone() == (0,)
        assert conn.execute("select count(*) from dav_identity").fetchone() == (0,)


@pytest.mark.asyncio
async def test_loss_and_rollback(prepared):
    db = prepared / "schedule-agent.db"
    binding = await Binding.open(prepared, database_id(db), "lab", disposable_writes=True)
    # Exercise an actual late SQLite abort without installing unknown persistent DDL.
    async with binding.engine.begin() as writer:
        await writer.exec_driver_sql(
            "CREATE TEMP TRIGGER fail_write BEFORE INSERT ON main.dav_identity "
            "WHEN EXISTS (SELECT 1 FROM event WHERE id=NEW.event_id) "
            "BEGIN SELECT RAISE(ABORT,'forced'); END"
        )
    with sqlite3.connect(db) as conn:
        async with server(prepared, binding=binding) as call:
            await call(condition=NEW, status=503)
            assert conn.execute("select count(*) from event").fetchone() == (0,)
            assert conn.execute("select count(*) from dav_identity").fetchone() == (0,)
            async with binding.engine.begin() as writer:
                await writer.exec_driver_sql("DROP TRIGGER temp.fail_write")
            await call(condition=NEW, status=201)
            tag, body = await call("GET", status=200)
            for field in (
                "BEGIN:VALARM\r\nACTION:DISPLAY\r\nEND:VALARM",
                "RRULE:FREQ=DAILY",
                "X-UNKNOWN:1",
                "ATTENDEE;CN=Test:mailto:test@example.org",
                "SUMMARY:Duplicate",
                "X-SCHEDULE-CALENDAR:other",
                "DTSTART;VALUE=DATE:20310101",
            ):
                await call(
                    body=BODY.replace("END:VEVENT", field + "\r\nEND:VEVENT"),
                    condition=match(tag),
                    status=422,
                )
            await call(body=BODY.replace("external", "changed"), condition=match(tag), status=409)
            await call(body=BODY.replace("T120000Z", "T140000Z"), condition=match(tag), status=422)
            assert await call("GET", status=200) == (tag, body)
            await call("DELETE", condition=match(tag), status=204)
            await call(condition=NEW, status=201)
            await call("DELETE", condition=match(tag), status=412)


@pytest.mark.asyncio
async def test_independent_writers(prepared):
    async with server(prepared) as call:
        uid = event(prepared, "Native", "lab", 10)
        path = ROOT + uid + ".ics"
        tag, body = await call("GET", path, status=200)
        assert "VTIMEZONE" in body
        await call(
            path=path,
            body=body.replace("BEGIN:VTIMEZONE", "BEGIN:VTIMEZONE\r\nX-UNKNOWN:test"),
            condition=match(tag),
            status=422,
        )
        assert await call("GET", path, status=200) == (tag, body)
        await call(
            path=path, body=body.replace("Native", "Updated"), condition=match(tag), status=204
        )
        assert cli(prepared, "events", "get", uid)["event"]["title"] == "Updated"
        cli(prepared, "events", "delete", uid)
        await call("GET", path, status=404)
        await call(condition=NEW, status=201)
        old, offline = await call("GET", status=200)
        with sqlite3.connect(prepared / "schedule-agent.db") as conn:
            uid = conn.execute("select event_id from dav_identity").fetchone()[0]
        params = StdioServerParameters(
            command=sys.executable,
            args=["-I", str(Path(__file__).with_name("mcp_worker.py")), str(prepared)],
            cwd=prepared,
        )
        with tempfile.TemporaryFile(mode="w+") as errors:
            async with (
                stdio_client(params, errlog=errors) as streams,
                ClientSession(*streams) as client,
            ):
                await client.initialize()
                result = await client.call_tool(
                    "update_event", {"id": uid, "patch": {"title": "Server"}}
                )
                assert "Server" in result.model_dump_json()
                await call(
                    body=offline.replace("Lunch", "Offline"), condition=match(old), status=412
                )
                await call("DELETE", condition=match(old), status=412)
                tag, body = await call("GET", status=200)
                assert "SUMMARY:Server" in body
                assert "Offline" not in body
                update, code = await asyncio.gather(
                    client.call_tool("update_event", {"id": uid, "patch": {"location": "Room"}}),
                    call(body=body.replace("Server", "Concurrent"), condition=match(tag)),
                )
                assert "Room" in update.model_dump_json()
                assert code in (204, 412)
                _, final = await call("GET", status=200)
                assert "LOCATION:Room" in final
                assert ("SUMMARY:Concurrent" if code == 204 else "SUMMARY:Server") in final
        cli(prepared, "events", "delete", uid)
        await call("GET", status=404)
        await call(condition=NEW, status=201)


@pytest.mark.asyncio
async def test_races(prepared):
    async with server(prepared) as call:
        twin = ROOT + "two.ics"
        for path, body, loser in [
            (PATH, BODY, 412),
            (twin, BODY.replace("20310108", "20310109"), 409),
            (twin, BODY.replace("external", "other"), 409),
        ]:
            assert sorted(
                await asyncio.gather(call(condition=NEW), call(path=path, body=body, condition=NEW))
            ) == [201, loser]
            [winner] = restart(prepared, "lab")
            href = ROOT + winner
            tag, _ = await call("GET", href, status=200)
            await call("DELETE", href, condition=match(tag), status=204)
        await call(condition=NEW, status=201)
        tag, body = await call("GET", status=200)
        assert sorted(
            await asyncio.gather(
                *(
                    call(body=body.replace("Lunch", title), condition=match(tag))
                    for title in ("First", "Second")
                )
            )
        ) == [204, 412]
        tag, body = await call("GET", status=200)
        put, delete = await asyncio.gather(
            call(body=body.replace("Café", "Room"), condition=match(tag)),
            call("DELETE", condition=match(tag)),
        )
        assert sorted([put, delete]) == [204, 412]
        if put == 204:
            assert "LOCATION:Room" in (await call("GET", status=200))[1]
        else:
            await call("GET", status=404)


@pytest.mark.asyncio
async def test_reserved_writer_and_extras(prepared):
    series = create(
        prepared,
        "Weekly",
        calendar_id="lab",
        start_time="2031-01-08T15:00:00Z",
        end_time="2031-01-08T16:00:00Z",
        rrule="FREQ=WEEKLY;COUNT=2",
    )
    original = "2031-01-08T15:00:00Z"
    change(prepared, series, original)
    source = prepared / "other.org"
    source.write_text("* Imported\n<2031-01-09 Thu 12:00-13:00>\n")
    async with server(prepared) as call:
        await call(condition=NEW, status=201)
        tag, body = await call("GET", status=200)
        # Hold an independent SQLite writer across an actual HTTP request.
        with sqlite3.connect(prepared / "schedule-agent.db") as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE event SET title='Held' WHERE id IN (SELECT event_id FROM dav_identity)"
            )
            waiting = asyncio.create_task(
                call(body=body.replace("Lunch", "Lost"), condition=match(tag))
            )
            await asyncio.sleep(0.15)
            assert not waiting.done()
            conn.commit()
            assert await waiting == 412
        tag, body = await call("GET", status=200)
        assert "SUMMARY:Held" in body
        href = ROOT + series + ".ics"
        stale, _ = await call("GET", href, status=200)
        # Whole-series deletion is supported in M5, never a blind DELETE.
        await call("DELETE", href, status=428)
        restored, imported, code = await asyncio.gather(
            asyncio.to_thread(
                cli, prepared, "events", "exceptions", "restore", series, "--occurrence", original
            ),
            asyncio.to_thread(cli, prepared, "import", str(source), "--apply"),
            call(body=body.replace("Held", "Final"), condition=match(tag)),
        )
        assert restored["success"]
        assert imported["success"]
        assert code == 204
        await call("DELETE", href, condition=match(stale), status=412)
        assert "EXDATE" not in (await call("GET", href, status=200))[1]
        assert "SUMMARY:Final" in (await call("GET", status=200))[1]
        # Import replaces a row via DELETE/INSERT. It must not strip external identity.
        with sqlite3.connect(prepared / "schedule-agent.db") as conn:
            key = UUID(conn.execute("SELECT event_id FROM dav_identity").fetchone()[0])
        source.write_text(
            f"* Collision\n:PROPERTIES:\n:ID: {key}\n:END:\n<2031-01-11 Sat 12:00-13:00>\n"
        )
        with pytest.raises(subprocess.CalledProcessError):
            cli(prepared, "import", str(source), "--apply")
        assert "SUMMARY:Final" in (await call("GET", status=200))[1]


@pytest.mark.asyncio
async def test_competing_cli_slots(prepared):
    series = create(
        prepared,
        "Weekly",
        calendar_id="lab",
        start_time="2031-01-08T12:00:00Z",
        end_time="2031-01-08T13:00:00Z",
        rrule="FREQ=WEEKLY;COUNT=2",
    )
    original = "2031-01-08T12:00:00Z"
    change(prepared, series, original)
    source = prepared / "booking.org"
    source.write_text("* Competing\n<2031-01-09 Thu 06:00-07:00>\n")
    async with server(prepared) as call:
        for day, args in [
            ("08", ("events", "exceptions", "restore", series, "--occurrence", original)),
            (
                "09",
                (
                    "import",
                    str(source),
                    "--apply",
                    "--conflicts",
                    "reject",
                    "--timezone",
                    "America/Chicago",
                ),
            ),
        ]:
            href = ROOT + day + ".ics"
            body = BODY.replace("20310108", "203101" + day).replace("external", "external" + day)
            # Both contenders queue behind a third, independent connection.
            with sqlite3.connect(prepared / "schedule-agent.db") as conn:
                conn.execute("BEGIN IMMEDIATE")
                local = asyncio.create_task(asyncio.to_thread(cli, prepared, *args))
                remote = asyncio.create_task(call(path=href, body=body, condition=NEW))
                await asyncio.sleep(1)
                assert not remote.done()
                conn.commit()
            result, code = await asyncio.gather(local, remote, return_exceptions=True)
            if isinstance(result, subprocess.CalledProcessError):
                assert b"conflict" in result.output.lower()
                assert code == 201
                await call("GET", href, status=200)
            else:
                assert isinstance(result, dict), result
                assert result["success"]
                assert code == 409
                await call("GET", href, status=404)
