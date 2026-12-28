"""One account, two collection types, disposable Unix sockets only."""

import json
import tempfile
from pathlib import Path

import pytest
import vobject
from icalendar import Calendar
from schedule_dav.binding import Binding, database_id
from schedule_dav.cards import BookBinding
from schedule_dav.service import application

from .test_cards import PERSON, A, find, multi, person, search
from .test_checkpoint import cli
from .test_mount import exchange, running, sample  # noqa: F401
from .test_protocol import APPLE, NS, PROPS, C, D, properties, query, responses


def calendars(*paths):
    links = "".join(f"<d:href>{p}</d:href>" for p in paths)
    return f"<c:calendar-multiget {NS}>{PROPS}{links}</c:calendar-multiget>"


async def discover(call, base, dual):
    headers = await call("OPTIONS", base, status=200, headers=True)
    assert b"addressbook" in headers
    assert (b"calendar-access" in headers) == dual
    root = responses(await call("PROPFIND", base, find("<d:current-user-principal/>")))
    principal = properties(root[base])[D + "current-user-principal"].findtext(D + "href")
    assert principal == base + "@principal/"
    reply = responses(
        await call("PROPFIND", principal, find("<a:addressbook-home-set/><c:calendar-home-set/>"))
    )
    props = properties(reply[principal])
    home = props[A + "addressbook-home-set"].findtext(D + "href")
    assert home == base
    if dual:
        assert props[C + "calendar-home-set"].findtext(D + "href") == home
    else:
        assert C + "calendar-home-set" not in props
    listing = responses(
        await call(
            "PROPFIND",
            home,
            find("<d:resourcetype/><d:supported-report-set/><d:current-user-privilege-set/>"),
        )
    )
    roots = {}
    for path in set(listing) - {home}:
        props = properties(listing[path])
        assert [x[0].tag for x in props[D + "current-user-privilege-set"]] == [D + "read"]
        [kind] = [el.tag for el in props[D + "resourcetype"] if el.tag != D + "collection"]
        assert {x[0][0].tag for x in props[D + "supported-report-set"]} == {
            kind + "-query",
            kind + "-multiget",
        }
        roots[kind] = path
    assert set(listing) == {home, *roots.values()}
    assert roots[A + "addressbook"] == base + "contacts/"
    assert roots.get(C + "calendar") == (base + "primary/" if dual else None)
    return roots


async def isolation(call, cal, book, ics, vcf):
    for root, member, own, other, batch, foreign, field in [
        (cal, ics, query(), search(), calendars, vcf, C + "calendar-data"),
        (book, vcf, search(), query(), multi, ics, A + "address-data"),
    ]:
        data = await call("GET", member, status=200)
        assert (b"BEGIN:VCARD" in data) == (root == book)
        assert (b"SUMMARY:Meeting" in data) == (root == cal)
        for report in (own, batch(member)):
            result = responses(await call("REPORT", root, report))
            assert set(result) == {member}
            assert properties(result[member])[field].text.encode() == data
        await call("REPORT", root, other, 403)
        await call("REPORT", root, (multi if root == cal else calendars)(foreign), 403)
        await call("REPORT", root, batch(member, foreign), 400)
        await call("GET", root + foreign.split("/")[-1], status=404)
        for method in ("PUT", "DELETE"):
            await call(method, member, status=405)


def meeting(data, key, hour, address):
    fields = {
        "title": "Meeting",
        "calendar_id": "primary",
        "start_time": f"2031-01-08T{hour}:00:00Z",
        "end_time": f"2031-01-08T{hour + 1}:00:00Z",
        "participants": [{"contact_id": key, "attendee": {"address": "MAILTO:" + address}}],
    }
    return cli(data, "events", "create", "--data", json.dumps(fields))["event_id"]


async def participant_snapshot(call, data, key, roots, ics):
    book = roots[A + "addressbook"]
    cal = roots[C + "calendar"]

    async def verify_card(preferred):
        cards = responses(await call("REPORT", book, search()))
        [path] = cards
        assert path == book + key + ".vcf"
        card = vobject.readOne(properties(cards[path])[A + "address-data"].text)
        assert card.uid.value == key
        assert "note" not in card.contents
        assert {e.value for e in card.contents["email"]} == {"main@example.org", "alt@example.org"}
        assert [e.value for e in card.contents["email"] if "PREF" in e.params["TYPE"]] == [
            preferred
        ]

    async def event_bytes(path, address):
        payload = await call("GET", path, status=200)
        [component] = Calendar.from_ical(payload).walk("VEVENT")
        assert str(component["ATTENDEE"]) == "MAILTO:" + address
        return payload

    await verify_card("main@example.org")
    original = await event_bytes(ics, "main@example.org")
    promoted = [
        {"value": "alt@example.org", "preferred": True, "label": "Studio, east"},
        {"value": "main@example.org", "label": "Work"},
    ]
    cli(data, "contacts", "update", key, "--emails", json.dumps(promoted))
    await verify_card("alt@example.org")
    new = meeting(data, key, 13, "alt@example.org")
    await event_bytes(cal + new + ".ics", "alt@example.org")
    assert await event_bytes(ics, "main@example.org") == original
    contacts = cli(data, "contacts", "list")["contacts"]
    assert len(contacts) == 2  # one selected, one intentionally hidden
    assert [c["id"] for c in contacts if c["email"] == "alt@example.org"] == [key]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base", "proxy", "dual"),
    [("/nested/account/", True, True), ("/", False, True), ("/nested/account/", True, False)],
)
async def test_account(sample, tmp_path, base, proxy, dual):  # noqa: F811
    common, tls, trust, secret, _ = sample
    cli(tmp_path, "init")
    key = person(tmp_path, PERSON)
    uid = meeting(tmp_path, key, 10, "main@example.org")
    hidden = person(tmp_path, {"name": "NotSelected"})
    args = common.copy()
    args[args.index("--data-dir") + 1] = str(tmp_path)
    args[args.index("--database-id") + 1] = database_id(tmp_path / "schedule-agent.db")
    if not dual:
        i = args.index("--calendar")
        del args[i : i + 2]
    args += ["--contact-id", key] + (["--proxy-unix"] if proxy else tls)
    context = None if proxy else trust
    token = secret.read_text()
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "private"
        folder.mkdir()
        folder.chmod(0o2710 if proxy else 0o700)
        path = folder / "dav.sock"

        async def call(method, url, body="", status=207, **kwargs):
            out = await exchange(
                path, context, token, method, url, body=body, status=status, **kwargs
            )
            assert not any(
                word in out for word in (b"PRIVATE", b"MyOrg", b"NotSelected", hidden.encode())
            )
            return out

        async def tags(root, member):
            rows = responses(await call("PROPFIND", root, find("<s:getctag/><d:getetag/>")))
            assert set(rows) == {root, member}
            return properties(rows[root])[APPLE + "getctag"].text, properties(rows[member])[
                D + "getetag"
            ].text

        async with running(path, args, base, tls=context):
            roots = await discover(call, base, dual)
            book = roots[A + "addressbook"]
            vcf = book + key + ".vcf"
            await exchange(path, context, "wrong", "GET", vcf, status=401)
            assert b"private, no-store" in await call("GET", vcf, status=200, headers=True)
            await call("GET", book + hidden + ".vcf", status=404)
            if proxy:
                await call("GET", "/contacts/" + key + ".vcf", status=404)
                folder.chmod(0o710)
                await call("GET", vcf, status=403)
                folder.chmod(0o2710)
            if dual:
                cal = roots[C + "calendar"]
                ics = cal + uid + ".ics"
                await isolation(call, cal, book, ics, vcf)
                before = await tags(cal, ics)
                original = await tags(book, vcf)
                cli(tmp_path, "contacts", "update", key, "--name", "New")
                changed = await tags(book, vcf)
                assert changed[0] != original[0]
                assert changed[1] != original[1]
                assert await tags(cal, ics) == before
                cli(tmp_path, "events", "update", uid, "--data", '{"title":"Later"}')
                after = await tags(cal, ics)
                assert after[0] != before[0]
                assert after[1] != before[1]
                assert await tags(book, vcf) == changed
                if proxy:
                    await participant_snapshot(call, tmp_path, key, roots, ics)
                events = await call("REPORT", cal, query())
                cli(tmp_path, "contacts", "update", key, "--name", "Bad\r\nNOTE:PRIVATE")
                await call("GET", vcf, status=503)
                assert await call("REPORT", cal, query()) == events
        assert not path.exists()


@pytest.mark.asyncio
async def test_mixed_profiles_rejected(sample, tmp_path):  # noqa: F811
    args, _, _, secret, _ = sample
    data = Path(args[args.index("--data-dir") + 1])
    cli(tmp_path, "init")
    key = person(tmp_path, PERSON)
    calendar = await Binding.open(data, database_id(data / "schedule-agent.db"), "primary")
    book = await BookBinding.open(tmp_path, database_id(tmp_path / "schedule-agent.db"), [key])
    try:
        with pytest.raises(ValueError, match="one read-only profile"):
            application(calendar, secret, book=book)
    finally:
        await calendar.engine.dispose()
        await book.engine.dispose()
