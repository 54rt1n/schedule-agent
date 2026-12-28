"""Real CLI, MCP and DAV processes; synthetic private data only."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

import pytest
import vobject
from aiohttp import web
from mcp import ClientSession, StdioServerParameters, stdio_client
from schedule_dav.binding import database_id
from schedule_dav.cards import BookBinding
from schedule_dav.service import application

from .test_checkpoint import certificates, cli, event, request
from .test_mount import exchange, running, sample  # noqa: F401
from .test_protocol import APPLE, D, dav, properties, query, responses  # noqa: F401

A = "{urn:ietf:params:xml:ns:carddav}"
NS = 'xmlns:d="DAV:" xmlns:a="urn:ietf:params:xml:ns:carddav" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:s="http://calendarserver.org/ns/"'
PROPS = "<d:prop><d:getetag/><a:address-data/></d:prop>"
NAME = "Alex, 家; " + ("ÉÙ🙂" * 18)
PERSON = {
    "name": NAME,
    "notes": "PRIVATE MyOrg /private/notes.org",
    "emails": [
        {"value": "alt@example.org", "label": "Studio, east"},
        {"value": "main@example.org", "label": "Work", "preferred": True},
    ],
    "phones": [{"value": "+123", "label": "mobile"}, {"value": "567", "label": "desk; east"}],
}


def find(props):
    return f"<d:propfind {NS}><d:prop>{props}</d:prop></d:propfind>"


def search(filters=""):
    return f"<a:addressbook-query {NS}>{PROPS}<a:filter>{filters}</a:filter></a:addressbook-query>"


def multi(*paths):
    return (
        f"<a:addressbook-multiget {NS}>{PROPS}"
        + "".join(f"<d:href>{p}</d:href>" for p in paths)
        + "</a:addressbook-multiget>"
    )


def person(data, fields):
    return cli(data, "contacts", "create", "--data", json.dumps(fields))["contact_id"]


def check(body, key):
    assert body.endswith(b"END:VCARD\r\n")
    assert max(map(len, body.split(b"\r\n"))) <= 75
    card = vobject.readOne(body.decode())
    assert card.validate()
    assert card.fn.value == NAME
    assert card.uid.value == key
    assert card.version.value == "3.0"
    assert "note" not in card.contents
    labels = {item.group: item.value for item in card.contents["x-ablabel"]}
    for field, expected in [
        ("email", [("main@example.org", "Work"), ("alt@example.org", "Studio, east")]),
        ("tel", [("+123", "mobile"), ("567", "desk; east")]),
    ]:
        entries = card.contents[field]
        assert [(e.value, labels[e.group]) for e in entries] == expected
        assert ["PREF" in e.params.get("TYPE", []) for e in entries] == [True, False]
    assert "CELL" in card.tel.params["TYPE"]


@pytest.mark.asyncio
async def test_default(dav):  # noqa: F811 - shared fixture
    data, call = dav
    key = person(data, PERSON)
    _, body = await call("PROPFIND", "/", find("<d:resourcetype/>"))
    assert b"addressbook" not in body
    await call("GET", f"/contacts/{key}.vcf", status=404)
    await call("REPORT", "/primary/", multi(f"/contacts/{key}.vcf"), status=403)
    _, body = await call("PROPFIND", "/@principal/", find("<a:addressbook-home-set/>"))
    assert A + "addressbook-home-set" not in properties(responses(body)["/@principal/"])


@pytest.mark.asyncio
@pytest.mark.parametrize("base", ["/", "/nested/dav/"])
async def test_cards(sample, base, tmp_path):  # noqa: F811 - shared fixture
    common, tls, trust, secret, _ = sample
    data = tmp_path / "a"
    other = tmp_path / "b"
    for profile in (data, other):
        cli(profile, "init")
    key = person(data, PERSON)
    second = person(data, {"name": "Sibling"})
    hidden = person(data, {"name": "HIDDEN", "email": "hidden@example.org"})
    foreign = person(other, {"name": "FOREIGN"})
    calendar_key = event(data, "SECRET_EVENT", "primary", 9)
    path = tmp_path / "same-id.json"
    path.write_text(json.dumps([{"id": key, "name": "FOREIGN"}]))
    cli(other, "contacts", "import", str(path), "--format", "json", "--apply")
    with pytest.raises(ValueError, match="profile binding"):
        await BookBinding.open(other, database_id(data / "schedule-agent.db"), [key])
    args = common.copy()
    args[args.index("--data-dir") + 1] = str(data)

    args[args.index("--database-id") + 1] = database_id(data / "schedule-agent.db")
    index = args.index("--calendar")
    args[index : index + 2] = ["--contact-id", key, "--contact-id", second]
    password = secret.read_text()
    with tempfile.TemporaryDirectory() as tmp:
        sock = Path(tmp) / "dav.sock"

        async def call(method, path, body="", status=207):
            raw = await exchange(sock, trust, password, method, path, body=body, status=status)
            for private in (
                b"PRIVATE",
                b"MyOrg",
                b"HIDDEN",
                b"FOREIGN",
                b"SECRET_EVENT",
                b"hidden@example.org",
            ):
                assert private not in raw
            return raw

        async def booktag(book):
            listing = responses(await call("PROPFIND", book, find("<s:getctag/><d:getetag/>")))
            return properties(listing[book])[APPLE + "getctag"].text

        async with running(sock, args + tls, base, tls=trust):
            root = responses(await call("PROPFIND", base, find("<d:current-user-principal/>")))
            principal = properties(root[base])[D + "current-user-principal"].findtext(D + "href")
            props = properties(
                responses(
                    await call(
                        "PROPFIND",
                        principal,
                        find("<a:addressbook-home-set/><c:calendar-home-set/>"),
                    )
                )[principal]
            )
            home = props[A + "addressbook-home-set"].findtext(D + "href")
            assert home == base
            assert len(props) == 1
            books = responses(
                await call(
                    "PROPFIND",
                    home,
                    find(
                        "<d:resourcetype/><a:supported-address-data/><d:supported-report-set/><d:current-user-privilege-set/>"
                    ),
                )
            )
            [book] = set(books) - {home}
            assert book == base + "contacts/"
            caps = properties(books[book])
            assert caps[D + "resourcetype"].find(A + "addressbook") is not None
            assert (
                caps[A + "supported-address-data"].find(A + "address-data-type").get("version")
                == "3.0"
            )
            assert {x[0][0].tag for x in caps[D + "supported-report-set"]} == {
                A + "addressbook-query",
                A + "addressbook-multiget",
            }
            assert [x[0].tag for x in caps[D + "current-user-privilege-set"]] == [D + "read"]
            href = book + key + ".vcf"
            sibling = book + second + ".vcf"
            for method, path in [
                ("OPTIONS", base),
                ("PROPFIND", book),
                ("REPORT", book),
                ("GET", href),
            ]:
                await exchange(sock, trust, "wrong", method, path, status=401)
            for method in ["PUT", "DELETE", "PATCH", "PROPPATCH", "COPY", "MOVE", "POST"]:
                await call(method, href, status=405)
            await call("REPORT", book, query(), 403)
            await call("GET", base + "primary/" + calendar_key + ".ics", status=404)
            for bad in [
                base + "primary/" + calendar_key + ".ics",
                book + "../private.vcf",
                "https://invalid/" + key + ".vcf",
                book + "%2e%2e/card.vcf",
                base + "@principal/",
            ]:
                await call("REPORT", book, multi(href, bad), 400)
            for uid in (hidden, foreign):
                await call("GET", book + uid + ".vcf", status=404)
            before = await booktag(book)
            result = responses(await call("REPORT", book, search()))
            assert set(result) == {href, sibling}
            [href] = set(result) - {sibling}
            tag = properties(result[href])[D + "getetag"].text
            original = await call("GET", href, status=200)
            check(original, key)
            assert properties(result[href])[A + "address-data"].text.encode() == original
            await exchange(
                sock,
                trust,
                password,
                "GET",
                href,
                condition=f"If-None-Match: {tag}\r\n",
                status=304,
            )
            missing = book + hidden + ".vcf"
            batch = responses(await call("REPORT", book, multi(href, missing)))
            assert "404" in batch[missing].findtext(D + "status")
            assert properties(batch[href])[A + "address-data"].text.encode() == original
            assert properties(batch[href])[D + "getetag"].text == tag
            filter_xml = (
                '<a:prop-filter name="EMAIL"><a:text-match>ALT@</a:text-match></a:prop-filter>'
            )
            assert set(responses(await call("REPORT", book, search(filter_xml)))) == {href}
            await call("REPORT", book, search('<a:prop-filter name="NOTE"/>'), 403)
            await call(
                "REPORT",
                book,
                multi(href).replace("<a:address-data/>", '<a:address-data version="4.0"/>'),
                403,
            )
            await call(
                "REPORT",
                book,
                search().replace(
                    "<a:address-data/>", '<a:address-data><a:prop name="FN"/></a:address-data>'
                ),
                403,
            )
            await call("REPORT", book, search().replace("<a:filter></a:filter>", "<a:limit/>"), 403)
            cli(data, "contacts", "update", key, "--notes", "SECRET_EVENT")
            cli(data, "contacts", "update", hidden, "--name", "HIDDEN2")
            assert await booktag(book) == before
            assert await call("GET", href, status=200) == original
        assert not sock.exists()
        async with running(sock, args + tls, base, tls=trust):
            assert await booktag(book) == before
            assert await call("GET", href, status=200) == original
            cli(data, "contacts", "update", key, "--name", "Renamed")
            changed = await booktag(book)
            assert changed != before
            assert b"FN:Renamed" in await call("GET", href, status=200)
            await update_mcp(data, key)
            assert await booktag(book) != changed
            current = responses(await call("REPORT", book, search()))
            assert properties(current[href])[D + "getetag"].text != tag
            assert "999" in properties(current[href])[A + "address-data"].text
            assert (
                properties(current[sibling])[D + "getetag"].text
                == properties(result[sibling])[D + "getetag"].text
            )
            cli(data, "contacts", "delete", key)
            await call("GET", href, status=404)
            assert set(responses(await call("REPORT", book, search()))) == {sibling}


@pytest.mark.asyncio
async def test_card_headers(tmp_path):
    cli(tmp_path, "init")
    key = person(tmp_path, PERSON)
    pin = database_id(tmp_path / "schedule-agent.db")
    for ids in ([], [key, key], ["*"], [key.replace("-", "")]):
        with pytest.raises(ValueError, match=r"canonical contact IDs|UUID"):
            await BookBinding.open(tmp_path, pin, ids)
    book = await BookBinding.open(tmp_path, pin, [key])
    secret = tmp_path / "token"
    secret.touch(mode=0o600)
    password = "x" * 40
    secret.write_text(password)
    contexts = certificates(tmp_path)
    runner = web.AppRunner(application(book, secret), access_log=None)
    await runner.setup()
    href = f"/contacts/{key}.vcf"
    try:

        async def call(method, path, body="", status=200):
            raw = await request(
                runner.server, contexts, method, path, password, body=body, depth="1"
            )
            headers, content = raw.split(b"\r\n\r\n", 1)
            assert int(headers.split()[1]) == status
            return dict(line.split(": ", 1) for line in headers.decode().split("\r\n")[1:]), content

        headers, _ = await call("OPTIONS", "/")
        assert set(headers["DAV"].split(", ")) == {"1", "addressbook"}
        headers, body = await call("GET", href)
        assert headers["Content-Type"] == "text/vcard"
        assert headers["Cache-Control"] == "private, no-store"
        _, listing = await call(
            "PROPFIND", "/contacts/", find("<d:getcontenttype/><d:getetag/>"), 207
        )
        props = properties(responses(listing)[href])
        assert props[D + "getcontenttype"].text == "text/vcard"
        assert props[D + "getetag"].text == headers["ETag"]
        assert body.startswith(b"BEGIN:VCARD")
        cli(tmp_path, "contacts", "update", key, "--name", "Line\r\nNOTE:PRIVATE")
        _, rejected = await call("REPORT", "/contacts/", search(), 503)
        assert b"PRIVATE" not in rejected
        secret.unlink()
        _, denied = await call("GET", href, status=401)
        assert key.encode() not in denied
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_invalid_modes(sample, tmp_path):  # noqa: F811 - shared fixture
    common, tls, _, _, key = sample
    args = common.copy()
    pos = args.index("--calendar")
    del args[pos : pos + 2]
    path = tmp_path / "forbidden.sock"
    for options in (
        [],
        ["--calendar", "contacts", "--contact-id", key],
        ["--calendar", "Contacts", "--contact-id", key],
        ["--calendar", "lab", "--contact-id", key, "--disposable-writes"],
        ["--contact-id", key, "--disposable-writes"],
        ["--contact-id", key, "--proxy-unix"],
    ):
        process = await asyncio.create_subprocess_exec(
            *args, *tls, "--socket", str(path), *options, stderr=asyncio.subprocess.PIPE
        )
        try:
            _, errors = await asyncio.wait_for(process.communicate(), timeout=10)
            assert process.returncode == 2, errors
            assert not path.exists()
        finally:
            if process.returncode is None:
                process.terminate()
                await process.wait()


async def update_mcp(data, key):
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
            reply = await client.call_tool("update_contact", {"id": key, "patch": {"phone": "999"}})
            assert not reply.is_error
            assert reply.content[0].type == "text"
            assert json.loads(reply.content[0].text)["contact"]["phone"] == "999"
