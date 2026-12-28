import base64
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from icalendar import Calendar
from schedule_a2a.dto import Message, Part, TaskSendParams, TaskState
from schedule_core import calendar_service as core
from schedule_core.contracts import ContactCreateRequest, EventPatchRequest
from schedule_core.db.dao import EventCreate
from schedule_core.db.service import DatabaseService
from schedule_core.event.conflict_resolver import ConflictResolver
from schedule_core.event.date_utils import DateUtils
from schedule_core.exporting import ExportRequest, export_calendar
from schedule_core.items import ItemRequest, item_write
from sqlalchemy import text

from ..conftest import build_rpc_request, create_db_event


@pytest.fixture
def rpc_export(client, auth_headers_valid):
    def send(payload, task_id=None):
        data = {"intent": "export_calendar", "payload": payload}
        params = {
            "id": task_id or str(uuid.uuid4()),
            "message": {"role": "user", "parts": [{"type": "data", "data": data}]},
        }
        return client.post(
            "/api/rpc/", json=build_rpc_request("tasks/send", params), headers=auth_headers_valid
        ).json()

    return send


def decoded(reply):
    assert "result" in reply, reply
    assert reply["result"]["status"]["state"] == "completed"
    file = reply["result"]["artifacts"][0]["parts"][0]["file"]
    return base64.b64decode(file["bytes"], validate=True).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ics", "org"])
async def test_bounded_identity(rpc_export, app_db_service, kind):
    # Cross the Chicago spring transition. Move one occurrence into the window,
    # one out and exclude another; only the original start defines identity.
    async with app_db_service.get_session(writer=True) as session:
        person = await core.contact_write(
            session, ContactCreateRequest(name="Private", phone="5551234")
        )
        roster = dict(
            calendar_id="work",
            organizer={"address": "mailto:host@example.org"},
            participants=[
                {
                    "contact_id": person.id,
                    "attendee": {"address": "mailto:guest@example.org", "partstat": "ACCEPTED"},
                }
            ],
        )
        series = await core.create_event(
            session,
            EventCreate(
                title="Daily",
                start_time="2025-03-07T09:00",
                end_time="2025-03-07T10:00",
                time_zone="America/Chicago",
                rrule="FREQ=DAILY;COUNT=7",
                **roster,
            ),
        )
        for original, target in [(7, 10), (11, 15)]:
            await core.update_event(
                session,
                series.id,
                EventPatchRequest(
                    title="Moved",
                    start_time=f"2025-03-{target}T20:00Z",
                    end_time=f"2025-03-{target}T21:00Z",
                ),
                scope="occurrence",
                occurrence=datetime(
                    2025, 3, original, 15 if original == 7 else 14, tzinfo=timezone.utc
                ),
            )
        await core.delete_event(
            session,
            series.id,
            scope="occurrence",
            occurrence=datetime(2025, 3, 10, 14, tzinfo=timezone.utc),
        )
        single = await core.create_event(
            session,
            EventCreate(
                title="Single",
                uid="external@example.org",
                start_time="2025-03-11T22:00Z",
                end_time="2025-03-11T23:00Z",
                **roster,
            ),
        )
        await core.create_event(
            session,
            EventCreate(
                title="Unrelated",
                start_time="2025-03-09T23:00Z",
                end_time="2025-03-10T00:00Z",
            ),
        )
        await session.commit()
    async with app_db_service.get_session() as session:
        expected = await export_calendar(
            session,
            ExportRequest(
                format=kind,
                mode="occurrences",
                calendar="work",
                start="2025-03-08T00:00Z",
                end="2025-03-12T00:00Z",
            ),
        )
    assert expected.count == 4
    async with app_db_service.get_session(writer=True) as session:
        await item_write(
            session,
            ItemRequest(
                kind="task", title="Unrelated task", calendar_id="work", start="2025-03-08"
            ),
        )
        await session.commit()
    dates = {"start_date": "2025-03-08", "end_date": "2025-03-11"}
    payload = {"format": kind, "calendar": "work", "date_info": dates}
    content = decoded(rpc_export(payload))
    if kind == "ics":
        cal = Calendar.from_ical(content)
        events = cal.walk("VEVENT")
        assert len({str(e["UID"]) for e in events}) == len(events)
        assert not cal.walk("VTODO")
        assert all("RRULE" not in e and "RECURRENCE-ID" not in e for e in events)
        assert {
            str(e["UID"]): e.decoded("DTSTART").astimezone(timezone.utc).isoformat() for e in events
        } == {
            f"{series.id}/2025-03-07T15:00:00+00:00": "2025-03-10T20:00:00+00:00",
            f"{series.id}/2025-03-08T15:00:00+00:00": "2025-03-08T15:00:00+00:00",
            f"{series.id}/2025-03-09T14:00:00+00:00": "2025-03-09T14:00:00+00:00",
            single.uid: "2025-03-11T22:00:00+00:00",
        }
        for e in events:
            assert str(e["ATTENDEE"]) == "mailto:guest@example.org"
            assert e["ATTENDEE"].params["PARTSTAT"] == "ACCEPTED"
            assert str(e["ORGANIZER"]) == "mailto:host@example.org"
    else:
        ids = re.findall(r":EVENT_ID: (\S+)", content)
        assert len(ids) == len(set(ids)) == 4
        assert str(uuid.uuid5(series.id, "2025-03-07T15:00:00+00:00")) in ids
        assert str(single.id) in ids and ":RRULE:" not in content
        assert content.count("guest@example.org") == 4
    for secret in (str(person.id), person.id.hex, "contact_id", "Private", "5551234", "Unrelated"):
        assert secret not in content
    assert content == expected.content == decoded(rpc_export(payload))
    assert decoded(rpc_export({"format": kind, "calendar": "work", **dates})) == content


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ics", "org"])
async def test_failed_expansion_has_no_partial_artifact(
    rpc_export, app_db_service, kind, client, auth_headers_valid
):
    async with app_db_service.get_session(writer=True) as session:
        for hour in (10, 12):
            await core.create_event(
                session,
                EventCreate(
                    title=f"Event {hour}",
                    start_time=f"2025-03-08T{hour}:00Z",
                    end_time=f"2025-03-08T{hour + 1}:00Z",
                ),
            )
        await session.execute(text("UPDATE event SET rrule='FREQ=INVALID' WHERE title='Event 12'"))
        await session.commit()
    task = str(uuid.uuid4())
    reply = rpc_export(
        {"format": kind, "date_info": {"start_date": "2025-03-08", "end_date": "2025-03-08"}}, task
    )
    assert reply["error"]["code"] == -32603, reply
    saved = client.post(
        "/api/rpc/", json=build_rpc_request("tasks/get", {"id": task}), headers=auth_headers_valid
    ).json()["result"]
    assert saved["status"]["state"] == "failed" and not saved.get("artifacts")
    assert "FREQ=INVALID" not in str([reply, saved])


def test_invalid_export_selection(rpc_export):
    for fields in (
        {"calendar": ""},
        {"start_date": "2030-05-06", "end_date": "2030-05-01"},
        {"date_info": {"start_date": "not-a-date"}},
        {"format": "json"},
    ):
        reply = rpc_export(fields)
        assert reply["error"]["code"] == -32602, reply


@pytest.mark.asyncio
async def test_rpc_tasks_send_structured_export_success(
    client: TestClient,
    auth_headers_valid: dict,
    app_db_service: DatabaseService,
    date_utils: DateUtils,
    conflict_resolver: ConflictResolver,
):
    """Test tasks/send with structured data for export_calendar intent."""
    # 1. Create an event to export using the new DB helper
    days_offset = 6
    event_title = "Event To Export"
    start_time = (datetime.now(timezone.utc) + timedelta(days=days_offset)).replace(
        hour=14, minute=0, second=0, microsecond=0
    )
    end_time = start_time + timedelta(minutes=45)
    event_to_create = EventCreate(
        title=event_title, start_time=start_time, end_time=end_time, time_zone="UTC"
    )
    await create_db_event(
        event_create=event_to_create,
        app_db_service=app_db_service,
        date_utils=date_utils,
        conflict_resolver=conflict_resolver,
    )
    target_date = start_time.strftime("%Y-%m-%d")

    # 2. Prepare Export Request
    task_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    export_data = {"format": "ics", "start_date": target_date, "end_date": target_date}

    # Wrap the structured data
    structured_data_wrapper = {"intent": "export_calendar", "payload": export_data}

    send_params = TaskSendParams(
        id=task_id,
        sessionId=session_id,
        message=Message(role="user", parts=[Part(type="data", data=structured_data_wrapper)]),
    )
    rpc_export_payload = build_rpc_request("tasks/send", send_params.model_dump())

    # 3. Send Export Request
    response_export = client.post("/api/rpc", json=rpc_export_payload, headers=auth_headers_valid)

    # 4. Assertions
    assert response_export.status_code == 200
    response_export_data = response_export.json()
    assert "result" in response_export_data
    assert response_export_data.get("error") is None

    result_payload = response_export_data["result"]
    assert result_payload["id"] == task_id
    # Expect COMPLETED state if export is successful
    assert result_payload["status"]["state"] == TaskState.COMPLETED.value
    # Check artifact for exported calendar data
    assert len(result_payload["artifacts"]) > 0
    # Artifact name is dynamically generated based on format
    expected_artifact_name = "calendar.ics"
    export_artifact = next(
        (a for a in result_payload["artifacts"] if a["name"] == expected_artifact_name), None
    )
    assert export_artifact is not None, f"Artifact named '{expected_artifact_name}' not found"
    assert export_artifact["parts"][0]["type"] == "file"
    file_part = export_artifact["parts"][0]["file"]
    assert file_part["mimeType"] == "text/calendar"
    assert file_part["name"].endswith(".ics")
    # Decode base64 content and check for event title
    try:
        ics_content_bytes = base64.b64decode(file_part["bytes"])
        ics_content = ics_content_bytes.decode("utf-8")
        assert f"SUMMARY:{event_title}" in ics_content
    except Exception as e:
        pytest.fail(f"Failed to decode or validate ICS content: {e}")
