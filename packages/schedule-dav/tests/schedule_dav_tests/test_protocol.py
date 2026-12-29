"""CalDAV over authenticated TLS on connected sockets, not a listening port."""

import secrets
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
import pytest_asyncio
from aiohttp import web
from mcp import ClientSession, StdioServerParameters, stdio_client
from schedule_dav.binding import Binding, database_id
from schedule_dav.service import application

from .test_checkpoint import ZONE, certificates, cli, request
from .test_series import change, create

D = "{DAV:}"
C = "{urn:ietf:params:xml:ns:caldav}"
APPLE = "{http://calendarserver.org/ns/}"
NS = (
    'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:s="http://calendarserver.org/ns/"'
)
ROOT = "/primary/"
PROPS = "<d:prop><d:getetag/><c:calendar-data/></d:prop>"


def find(properties):
    return f"<d:propfind {NS}><d:prop>{properties}</d:prop></d:propfind>"


def query(interval=""):
    return (
        f'<c:calendar-query {NS}>{PROPS}<c:filter><c:comp-filter name="VCALENDAR">'
        f'<c:comp-filter name="VEVENT">{interval}</c:comp-filter>'
        "</c:comp-filter></c:filter></c:calendar-query>"
    )


def responses(body):
    root = ET.fromstring(body)
    assert root.tag == D + "multistatus"
    elements = root.findall(D + "response")
    result = {el.findtext(D + "href"): el for el in elements}
    assert len(result) == len(elements)
    return result


def properties(response):
    return {
        prop.tag: prop
        for item in response.findall(D + "propstat")
        if item.findtext(D + "status") == "HTTP/1.1 200 OK"
        for prop in item.find(D + "prop")
    }


@pytest_asyncio.fixture
async def dav(tmp_path):
    data = tmp_path / "calendar"
    cli(data, "init", "--timezone", ZONE)
    secret = tmp_path / "credential"
    secret.touch(mode=0o600)
    password = secrets.token_urlsafe(32)
    secret.write_text(password)
    contexts = certificates(tmp_path)
    binding = await Binding.open(data, database_id(data / "schedule-agent.db"), "primary")
    runner = web.AppRunner(application(binding, secret), access_log=None)
    await runner.setup()

    async def call(method, path, body="", *, status=207, depth="1", auth=True):
        raw = await request(
            runner.server,
            contexts,
            method,
            path,
            password if auth else "wrong",
            body=body,
            depth=depth,
        )
        headers, payload = raw.split(b"\r\n\r\n", 1)
        line, *fields = headers.decode().split("\r\n")
        assert int(line.split()[1]) == status, line
        return {k.lower(): v.strip() for k, v in (line.split(":", 1) for line in fields)}, payload

    try:
        yield data, call
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_read_only_privacy(dav):
    data, call = dav
    person = cli(data, "contacts", "create", "--name", "PRIVATE-person")["contact_id"]
    uid = create(
        data,
        "Weekly",
        start_time="2030-03-04T09:00:00-06:00",
        end_time="2030-03-04T10:00:00-06:00",
        rrule="FREQ=WEEKLY;COUNT=5",
        participants=[{"contact": "PRIVATE-person"}],
        notes="PRIVATE-master",
        description="PRIVATE-description",
    )
    change(
        data,
        uid,
        "2030-03-18T14:00:00Z",
        title="Moved",
        start_time="2030-03-19T12:00:00-05:00",
        end_time="2030-03-19T13:00:00-05:00",
        notes="PRIVATE-exception",
    )
    day = create(data, "Day", kind="all_day", start="2030-05-01", notes="PRIVATE-item")
    _, report = await call("REPORT", ROOT, query())
    members = responses(report)
    for key, count in [(uid, 2), (day, 1)]:
        path = f"{ROOT}{key}.ics"
        headers, body = await call("GET", path, status=200)
        props = properties(members[path])
        assert headers["etag"] == props[D + "getetag"].text
        assert body.decode().splitlines() == props[C + "calendar-data"].text.splitlines()
        assert body.count(b"BEGIN:VEVENT") == count
        assert b"PRIVATE-" not in body and b"DESCRIPTION" not in body
        assert person.encode() not in body and b"ATTENDEE" not in body
    master = cli(data, "events", "get", uid)["event"]
    assert master["participants"] == [{"contact_id": person, "attendee": None}]
    assert master["notes"] == "PRIVATE-master"
    assert master["description"] == "PRIVATE-description"
    assert cli(data, "events", "get", day)["event"]["notes"] == "PRIVATE-item"


@pytest.mark.asyncio
async def test_discovery_and_access(dav):
    data, call = dav
    uid = create(data, "Read only", kind="all_day", start="2030-05-01")
    href = f"{ROOT}{uid}.ics"
    for method in ["OPTIONS", "PROPFIND", "REPORT"]:
        headers, body = await call(method, ROOT, status=401, auth=False)
        assert "Basic" in headers["www-authenticate"]
        assert uid.encode() not in body
    headers, _ = await call("OPTIONS", "/", status=200)
    assert set(headers["dav"].split(", ")) == {"1", "calendar-access"}
    assert set(headers["allow"].split(", ")) == {"OPTIONS", "PROPFIND"}
    _, body = await call("PROPFIND", "/", find("<d:current-user-principal/>"), depth="0")
    principal = properties(responses(body)["/"])[D + "current-user-principal"].findtext(D + "href")
    _, body = await call(
        "PROPFIND", principal, find("<c:calendar-home-set/><d:resourcetype/>"), depth="0"
    )
    props = properties(responses(body)[principal])
    assert props[D + "resourcetype"].find(D + "principal") is not None
    home = props[C + "calendar-home-set"].findtext(D + "href")
    _, body = await call(
        "PROPFIND",
        home,
        find(
            "<d:resourcetype/><d:displayname/><d:current-user-privilege-set/><d:supported-report-set/><c:supported-calendar-component-set/><s:getctag/><d:sync-token/>"
        ),
    )
    listing = responses(body)
    assert set(listing) == {home, ROOT}
    props = properties(listing[ROOT])
    assert props[D + "displayname"].text
    assert props[D + "resourcetype"].find(C + "calendar") is not None
    assert props[APPLE + "getctag"].text
    assert D + "sync-token" not in props
    assert [el.get("name") for el in props[C + "supported-calendar-component-set"]] == ["VEVENT"]
    assert [
        el.tag for el in props[D + "current-user-privilege-set"].findall(f"{D}privilege/*")
    ] == [D + "read"]
    assert {el.tag for el in props[D + "supported-report-set"].findall(f".//{D}report/*")} == {
        C + "calendar-query",
        C + "calendar-multiget",
    }
    for path, allowed in [
        (ROOT, {"OPTIONS", "PROPFIND", "REPORT"}),
        (href, {"OPTIONS", "PROPFIND", "GET"}),
    ]:
        headers, _ = await call("OPTIONS", path, status=200)
        assert set(headers["allow"].split(", ")) == allowed
        for method in (
            "PUT",
            "DELETE",
            "POST",
            "MOVE",
            "COPY",
            "PROPPATCH",
            "MKCOL",
            "MKCALENDAR",
            "LOCK",
            "UNLOCK",
            "ACL",
        ):
            headers, _ = await call(method, path, status=405)
            assert {m.strip() for m in headers["allow"].split(",")} == allowed
    _, body = await call("PROPFIND", ROOT, find("<d:getetag/>"))
    assert properties(responses(body)[href])[D + "getetag"].text
    await call("REPORT", ROOT, f"<d:sync-collection {NS}/>", status=403)


@pytest.mark.asyncio
async def test_query_windows_and_multiget(dav):
    data, call = dav
    uid = create(
        data,
        "Weekly & <example>",
        start_time="2020-01-06T15:00:00Z",
        end_time="2020-01-06T16:00:00Z",
        rrule="FREQ=WEEKLY",
    )
    href = f"{ROOT}{uid}.ics"
    hidden = create(data, "Private", kind="all_day", start="2030-03-12", calendar_id="other")
    interval = '<c:time-range start="20300311T140000Z" end="20300311T150000Z"/>'
    _, body = await call("REPORT", ROOT, query(interval))
    assert set(responses(body)) == {href}
    _, listing = await call("PROPFIND", ROOT, find("<s:getctag/>"), depth="0")
    initial_tag = properties(responses(listing)[ROOT])[APPLE + "getctag"].text
    change(
        data,
        uid,
        "2030-03-11T14:00:00Z",
        start_time="2030-03-12T16:00:00Z",
        end_time="2030-03-12T17:00:00Z",
    )
    _, body = await call("REPORT", ROOT, query(interval))
    assert not responses(body)
    _, listing = await call("PROPFIND", ROOT, find("<s:getctag/>"), depth="0")
    assert properties(responses(listing)[ROOT])[APPLE + "getctag"].text != initial_tag
    change(
        data,
        uid,
        "2030-03-18T14:00:00Z",
        start_time="2030-03-11T14:30:00Z",
        end_time="2030-03-11T15:30:00Z",
    )
    _, body = await call("REPORT", ROOT, query(interval))
    assert set(responses(body)) == {href}
    _, body = await call("REPORT", ROOT, query('<c:time-range start="20300321T000000Z"/>'))
    assert set(responses(body)) == {href}
    headers, data_bytes = await call("GET", href, status=200)
    assert properties(responses(body)[href])[D + "getetag"].text == headers["etag"]
    absent = [f"/other/{hidden}.ics", f"/primary/{hidden}.ics", "/primary/missing.ics"]
    hrefs = "".join(f"<d:href>{path}</d:href>" for path in [href, *absent])
    _, body = await call(
        "REPORT", ROOT, f"<c:calendar-multiget {NS}>{PROPS}{hrefs}</c:calendar-multiget>", depth="0"
    )
    listing = responses(body)
    assert set(listing) == {href, *absent}
    assert b"Private" not in body
    for missing in absent:
        assert listing[missing].findtext(D + "status") == "HTTP/1.1 404 Not Found"
    props = properties(listing[href])
    assert props[D + "getetag"].text == headers["etag"]
    assert props[C + "calendar-data"].text.encode() == data_bytes
    change(data, uid, "2030-03-18T14:00:00Z")
    _, body = await call("REPORT", ROOT, query(interval))
    assert not responses(body)
    await call("REPORT", ROOT, query('<c:time-range start="bad"/>'), status=400)
    await call("REPORT", ROOT, query('<c:prop-filter name="SUMMARY"/>'), status=403)
    await call("REPORT", ROOT, "<broken>", status=400)
    await call(
        "REPORT",
        ROOT,
        f"<c:calendar-multiget {NS}>{PROPS}<d:href>https://foreign.invalid{href}</d:href></c:calendar-multiget>",
        status=400,
    )


@pytest.mark.asyncio
async def test_item_windows_and_incomplete_query_failure(dav):
    data, call = dav
    anniversary = create(data, "Yearly", kind="anniversary", start="2001-03-10")
    stay = create(data, "Stay", kind="all_day", start="2030-03-09", end="2030-03-11")
    point = create(data, "Point", kind="point", start="2030-03-11T00:00:00-05:00")
    cli(data, "tasks", "create", "--title", "No tasks")
    _, body = await call(
        "REPORT", ROOT, query('<c:time-range start="20300310T220000Z" end="20300311T050000Z"/>')
    )
    assert set(responses(body)) == {f"{ROOT}{uid}.ics" for uid in [anniversary, stay]}
    _, body = await call(
        "REPORT", ROOT, query('<c:time-range start="20300311T050000Z" end="20300311T050001Z"/>')
    )
    assert set(responses(body)) == {f"{ROOT}{point}.ics"}
    _, body = await call("REPORT", ROOT, query())
    assert len(responses(body)) == 3
    create(
        data,
        "Exceeds Core expansion limit",
        kind="point",
        start="2030-03-10T07:30:00Z",
        rrule="FREQ=SECONDLY;COUNT=10001",
    )
    _, body = await call(
        "REPORT",
        ROOT,
        query('<c:time-range start="20300309T000000Z" end="20300312T000000Z"/>'),
        status=503,
    )
    assert b"multistatus" not in body
    assert stay.encode() not in body


@pytest.mark.asyncio
async def test_ctag_observes_independent_writers(dav):
    data, call = dav

    async def ctag():
        _, body = await call("PROPFIND", ROOT, find("<s:getctag/>"), depth="0")
        return properties(responses(body)[ROOT])[APPLE + "getctag"].text

    empty = await ctag()
    uid = create(data, "First", kind="point", start="2031-01-07T10:00:00-06:00")
    created = await ctag()
    assert empty != created
    create(data, "Private", kind="all_day", start="2031-01-07", calendar_id="other")
    assert await ctag() == created
    params = StdioServerParameters(
        command=sys.executable,
        args=["-I", str(Path(__file__).with_name("mcp_worker.py")), str(data)],
        cwd=data,
    )
    with tempfile.TemporaryFile(mode="w+") as errors:
        async with (
            stdio_client(params, errlog=errors) as streams,
            ClientSession(*streams) as client,
        ):
            await client.initialize()
            result = await client.call_tool(
                "update_event", {"id": uid, "patch": {"title": "Changed by MCP"}}
            )
            assert "Changed by MCP" in result.model_dump_json()
    changed = await ctag()
    assert changed not in {empty, created}
    assert await ctag() == changed
    cli(data, "events", "delete", uid)
    assert await ctag() == empty
    source = data / "import.org"
    source.write_text("* Imported\n<2031-01-08 Wed 12:00-13:00>\n")
    cli(data, "import", str(source), "--apply")
    assert await ctag() not in {empty, created, changed}
