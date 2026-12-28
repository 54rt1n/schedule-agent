"""Exercise the registered JSON-RPC route without network or a live profile."""

import base64
import json
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from schedule_api.__main__ import main
from schedule_core import calendar_service as core
from schedule_core.contracts import ContactCreateRequest, EventCreateRequest
from schedule_core.core.settings import Settings
from sqlalchemy import text

MEETING = dict(title="Meeting", start_time="2032-01-01T10:00:00Z", end_time="2032-01-01T11:00:00Z")
GUEST = {"attendee": {"address": "mailto:a@example.org", "partstat": "ACCEPTED"}}
HOST = {"address": "mailto:b@example.org"}


@pytest_asyncio.fixture
async def rpc(tmp_path):
    app = main(
        Settings(
            database_url="sqlite+aiosqlite:///" + str(tmp_path / "schedule-agent.db"),
            api_keys=[],
            llm_api_key=None,
            log_level="DEBUG",
            _env_file=None,
        )
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):

        async def send(intent, payload, task=None):
            params = {"id": task or str(uuid4())}
            if intent:
                params["message"] = {
                    "role": "user",
                    "parts": [{"type": "data", "data": {"intent": intent, "payload": payload}}],
                }
            reply = await client.post(
                "/api/rpc/",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tasks/send" if intent else "tasks/get",
                    "params": params,
                },
            )
            return reply.json()

        yield app.state.db_service, send


def artifact(reply):
    assert reply["result"]["status"]["state"] == "completed", reply
    return reply["result"]["artifacts"][0]["parts"][0]["data"]


async def linked(db):
    async with db.get_session(writer=True) as session:
        person = await core.contact_write(
            session, ContactCreateRequest(name="Personal", phone="5551234")
        )
        entry = await core.create_event(
            session,
            EventCreateRequest(
                **MEETING,
                rrule="FREQ=DAILY;COUNT=4",
                participants=[dict(GUEST, contact_id=person.id)],
            ),
        )
        await session.commit()
        return entry, person.id


@pytest.mark.asyncio
async def test_public_edit(rpc):
    db, send = rpc
    first = artifact(
        await send("create_event", dict(MEETING, participants=[GUEST], organizer=HOST))
    )
    key = first["id"]
    second = artifact(
        await send("update_event", dict(id=key, title="Changed", participants=[], organizer=None))
    )
    assert second["sequence"] == first["sequence"] + 1
    assert second["uid"] == first["uid"]
    assert first["participants"][0]["attendee"]["partstat"] == "ACCEPTED"
    assert second["participants"] == []
    assert second["organizer"] is None
    async with db.get_session() as session:
        [saved] = await core.list_events(session, definitions=True)
        assert saved.participants == ()
        assert saved.sequence == 1
        assert saved.organizer is None
        assert await session.scalar(text("pragma foreign_keys")) == 1


@pytest.mark.asyncio
async def test_delete_reuse(rpc):
    db, send = rpc
    before, person = await linked(db)
    key = str(before.id)
    reply = await send("delete_event", {"id": key})
    assert reply["result"]["status"]["state"] == "completed"
    async with db.get_session(writer=True) as session:
        assert not (await session.execute(text("pragma foreign_key_check"))).all()
        assert await session.scalar(text("select count(*) from participant")) == 0
        await core.require_unlinked(session, person)
        await core.create_event(session, EventCreateRequest(**MEETING), event_id=before.id)
        await session.commit()
    async with db.get_session() as session:
        assert not (await core.get_event(session, before.id)).participants


def query_rows(reply):
    status = reply["result"]["status"]
    assert status["state"] == "completed", reply
    return json.loads(status["message"]["parts"][0]["text"])


@pytest.mark.asyncio
async def test_contact_commands_use_id(rpc):
    _, send = rpc
    person = artifact(await send("create_contact", {"name": "Alex", "phone": "5551234"}))
    key = person["id"]
    updated = artifact(await send("update_contact", {"id": key, "name": "Taylor"}))
    assert updated["id"] == key and updated["name"] == "Taylor"
    rows = query_rows(await send("query_contacts", {"name_contains": "Taylor"}))
    assert [(row["id"], row["phone"]) for row in rows] == [(key, "5551234")]
    deleted = await send("delete_contact", {"id": key})
    assert deleted["result"]["status"]["state"] == "completed"
    assert query_rows(await send("query_contacts", {})) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["query", "ics", "org"])
async def test_public_reads(rpc, kind, capfd, caplog):
    db, send = rpc
    entry, person = await linked(db)
    async with db.get_session(writer=True) as session:
        await core.create_event(
            session,
            EventCreateRequest(
                title="Private-only",
                start_time="2032-01-01T12:00Z",
                end_time="2032-01-01T13:00Z",
                participants=[{"contact_id": person}],
            ),
        )
        await session.commit()
    capfd.readouterr()
    caplog.clear()
    task = str(uuid4())
    dates = {"start_date": "2032-01-01", "end_date": "2032-01-05"}
    if kind == "query":
        reply = await send("query_events", dates, task)
        rows = query_rows(reply)
        assert [row["title"] for row in rows].count(entry.title) == 4
        assert any(row["title"] == "Private-only" for row in rows)
        content = json.dumps(rows)
    else:
        reply = await send("export_calendar", {"format": kind, "date_info": dates}, task)
        assert "result" in reply, reply
        file = reply["result"]["artifacts"][0]["parts"][0]["file"]
        assert file["mimeType"] == ("text/calendar" if kind == "ics" else "text/plain")
        assert file["name"] == f"calendar.{kind}"
        content = base64.b64decode(file["bytes"], validate=True).decode()
        assert content.count(entry.title) == 4 and "Private-only" in content
        assert content.count("a@example.org") == 4
    history = await send(None, None, task)
    assert history["result"]["status"]["state"] == "completed"
    out, err = capfd.readouterr()
    wire = content + json.dumps([reply, history]) + out + err + caplog.text
    for secret in (str(person), person.hex, "Personal", "5551234", "contact_id"):
        assert secret not in wire


@pytest.mark.asyncio
async def test_private_and_recurring(rpc, capfd, caplog):
    db, send = rpc
    entry, person = await linked(db)
    key = str(entry.id)
    capfd.readouterr()
    caplog.clear()
    task = str(uuid4())
    reply = await send("update_event", dict(id=key, title="Changed"), task)
    updated = artifact(reply)
    assert updated["sequence"] == 1
    assert updated["participants"][0]["attendee"]["address"] == GUEST["attendee"]["address"]
    assert "contact_id" not in json.dumps(updated)
    responses = [reply, await send(None, None, task)]
    original = "2032-01-02T10:00:00Z"
    moved = await send(
        "update_event",
        dict(
            id=key,
            original_start_time=original,
            start_time="2032-01-02T13:00:00Z",
            end_time="2032-01-02T14:00:00Z",
        ),
    )
    responses.append(moved)
    assert artifact(moved)["sequence"] == 2
    assert artifact(moved)["occurrence"]["series_id"] == key
    conflict = await send("create_event", MEETING)
    assert conflict["result"]["status"]["state"] == "input-required"
    responses.append(conflict)
    for intent, fields in [
        ("update_event", {"participants": []}),
        ("update_event", {"participants": [{"contact_id": str(person)}]}),
        ("update_event", {"original_start_time": original, "organizer": HOST}),
        ("update_event", {"title": "Invalid", "bogus": True}),
        ("delete_event", {"original_start_time": original}),
    ]:
        result = await send(intent, dict(id=key, **fields), task)
        assert result.get("error") or result["result"]["status"]["state"] == "failed", result
        responses.append(result)
    rejected = await send("create_event", dict(MEETING, participants=[{"contact_id": str(person)}]))
    assert rejected["error"]["code"] == -32602
    responses.append(rejected)
    responses.append(await send(None, None, task))
    async with db.get_session() as session:
        saved = await core.get_event(session, entry.id)
        assert saved.sequence == 2
        assert saved.participants[0].contact_id == person
        assert len(saved.modified_instances) == 1
    out, err = capfd.readouterr()
    assert "Executing strategy:" in out + err + caplog.text
    for secret in (str(person), person.hex, "Personal", "5551234"):
        assert secret not in json.dumps(responses)
        assert secret not in out + err + caplog.text
    assert (await send("delete_event", dict(id=key)))["result"]["status"]["state"] == "completed"
    async with db.get_session() as session:
        assert await session.scalar(text("select count(*) from modifiedinstance")) == 0
        assert not (await session.execute(text("pragma foreign_key_check"))).all()


@pytest.mark.asyncio
async def test_later_occurrence_conflict(rpc):
    db, send = rpc
    later = dict(MEETING, start_time="2032-01-02T10:00Z", end_time="2032-01-02T11:00Z")
    other = artifact(await send("create_event", later))
    reply = await send("create_event", dict(MEETING, rrule="FREQ=DAILY;COUNT=3"))
    assert reply["result"]["status"]["state"] == "input-required"
    async with db.get_session() as session:
        [saved] = await core.list_events(session, definitions=True)
        assert str(saved.id) == other["id"]


@pytest.mark.asyncio
async def test_refuse_invisible_occurrence(rpc):
    db, send = rpc
    entry, _ = await linked(db)
    async with db.get_session(writer=True) as session:
        await core.delete_event(session, entry.id, scope="occurrence", occurrence=entry.start_time)
        await session.commit()
    for original in (entry.start_time.isoformat(), None, "2032-01-10T10:00Z"):
        reply = await send(
            "update_event", dict(id=str(entry.id), original_start_time=original, title="Wrong")
        )
        assert reply["error"]["code"] == -32602
    async with db.get_session() as session:
        saved = await core.get_event(session, entry.id)
        assert saved.sequence == 1
        assert not saved.modified_instances
        assert saved.title == entry.title
