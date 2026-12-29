"""Real primary profile over an authenticated nested proxy socket."""

import secrets
import sys
import tempfile
from pathlib import Path

import pytest
from schedule_dav.binding import Binding, database_id
from schedule_dav.prepare import provision

from .test_checkpoint import cli
from .test_mount import exchange, running
from .test_protocol import D, find, properties, responses
from .test_series import create
from .test_writes import BODY, NEW, match


@pytest.mark.asyncio
async def test_primary(tmp_path):
    data = tmp_path / "data"
    cli(data, "init", "--timezone", "America/Chicago")
    private = create(
        data,
        "Private",
        start_time="2030-01-04T09:00:00Z",
        end_time="2030-01-04T10:00:00Z",
        notes="SECRET",
        description="PRIVATE TEXT",
    )
    pin = database_id(data / "schedule-agent.db")
    with pytest.raises(ValueError, match="Invalid profile binding"):
        await Binding.open(data, pin, "primary", calendar_writes=True)
    with pytest.raises(ValueError, match="identity"):
        await provision(data, "wrong")
    await provision(data, pin)
    with pytest.raises(ValueError, match="Already provisioned"):
        await provision(data, pin)
    token = secrets.token_urlsafe(32)
    secret = tmp_path / "key"
    secret.touch(mode=0o600)
    secret.write_text(token)
    base = "/nested/"
    root = base + "primary/"
    href = root + "device.ics"
    args = [
        sys.executable,
        "-I",
        "-m",
        "schedule_dav",
        "--data-dir",
        str(data),
        "--database-id",
        pin,
        "--calendar",
        "primary",
        "--credential-file",
        str(secret),
        "--proxy-unix",
    ]
    payload = BODY.replace("DESCRIPTION:Notes\r\nX-SCHEDULE-DESCRIPTION:Separate\r\n", "")
    payload = (
        payload.replace(
            "BEGIN:VEVENT",
            "CALSCALE:GREGORIAN\r\nBEGIN:VTIMEZONE\r\nTZID:America/Chicago\r\nBEGIN:STANDARD\r\nDTSTART:19701101T020000\r\nTZOFFSETFROM:-0500\r\nTZOFFSETTO:-0600\r\nEND:STANDARD\r\nEND:VTIMEZONE\r\nBEGIN:VEVENT\r\nCREATED:20310101T010000Z\r\nSTATUS:CONFIRMED\r\nTRANSP:OPAQUE",
        )
        .replace("DTSTART:20310108T120000Z", "DTSTART;TZID=America/Chicago:20310108T060000")
        .replace("DTEND:20310108T130000Z", "DTEND;TZID=America/Chicago:20310108T070000")
    )
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "socket"
        folder.mkdir()
        folder.chmod(0o2710)
        sock = folder / "dav.sock"

        async def call(method, status, path=href, **kwargs):
            return await exchange(sock, None, token, method, path, status=status, **kwargs)

        async def get(path=href):
            raw = await call("GET", 200, path, headers=True)
            tag = next(
                line.split(b": ", 1)[1]
                for line in raw.splitlines()
                if line.lower().startswith(b"etag:")
            )
            return tag.decode(), (await call("GET", 200, path)).decode()

        async with running(sock, args, base, tls=None):
            await call("PUT", 405, body=payload, condition=NEW)
        args.append("--calendar-writes")
        async with running(sock, args, base, tls=None):
            xml = await call("PROPFIND", 207, root, body=find("<d:current-user-privilege-set/>"))
            assert D + "bind" in {
                p[0].tag for p in properties(responses(xml)[root])[D + "current-user-privilege-set"]
            }
            private_path = root + private + ".ics"
            tag, body = await get(private_path)
            assert "SECRET" not in body
            assert "PRIVATE TEXT" not in body
            await call("DELETE", 409, private_path, condition=match(tag))
            await call("PUT", 409, private_path, body=body, condition=match(tag))
            await exchange(sock, None, "bad", "PUT", href, status=401, body=payload, condition=NEW)
            await call("PUT", 428, body=payload)
            await call("PUT", 422, body=BODY, condition=NEW)
            payload = payload.replace(
                "SUMMARY:Lunch",
                "SUMMARY:Lunch\r\nORGANIZER:mailto:Schedule%20Agent\r\nDESCRIPTION:From phone",
            )
            await call("PUT", 422, body=payload.replace("Schedule%20Agent", "other"), condition=NEW)
            owner = "ATTENDEE;RSVP=TRUE;CN=Local;PARTSTAT=ACCEPTED:mailto:Schedule%20Agent"
            guest = "ATTENDEE;RSVP=TRUE;CN=:mailto:guest@example.org"
            payload = payload.replace("SUMMARY:Lunch", f"SUMMARY:Lunch\r\n{guest}\r\n{owner}")
            for bad in (
                guest,
                owner.replace("ACCEPTED", "DECLINED"),
                f"{owner}\r\n{owner}",
            ):
                await call("PUT", 422, body=payload.replace(owner, bad), condition=NEW)
            alone = payload.replace("ORGANIZER:mailto:Schedule%20Agent\r\n", "")
            await call("PUT", 422, body=alone, condition=NEW)
            await call("PUT", 201, body=payload, condition=NEW)
            await call("PUT", 412, body=payload, condition=NEW)
            original, body = await get()
            assert "UID:external@example.org" in body
            assert "DESCRIPTION:From phone" in body
            assert body.count("ATTENDEE") == 1
            assert "ATTENDEE;RSVP=TRUE:mailto:guest@example.org" in body
            assert "Schedule%20Agent" not in body
            lost = body.replace("ATTENDEE;RSVP=TRUE:mailto:guest@example.org\r\n", "")
            await call("PUT", 409, body=lost, condition=match(original))
            edited = body.replace("Lunch", "Brunch").replace("From phone", "Edited on phone")
            await call("PUT", 204, body=edited, condition=match(original))
            await call("DELETE", 412, condition=match(original))
        [event] = cli(data, "events", "list", "--definitions", "--title", "Brunch")["events"]
        assert event["calendar_id"] == "primary"
        detail = cli(data, "events", "get", event["id"])["event"]
        assert detail["description"] == "Edited on phone"
        assert not detail["notes"]
        assert not detail["organizer"]
        [participant] = detail["participants"]
        assert participant["contact_id"] is None
        assert participant["attendee"]["address"] == "mailto:guest@example.org"
        assert participant["attendee"]["rsvp"] is True
        assert event["uid"] == "external@example.org"
        assert cli(data, "events", "get", private)["event"]["notes"] == "SECRET"
        async with running(sock, args, base, tls=None):
            tag, body = await get()
            assert tag != original
            assert "SUMMARY:Brunch" in body
            assert "DESCRIPTION:Edited on phone" in body
            await call("DELETE", 204, condition=match(tag))
            await call("GET", 404)
        assert not cli(data, "events", "list", "--definitions", "--title", "Brunch")["events"]
