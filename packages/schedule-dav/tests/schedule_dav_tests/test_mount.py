"""Exercise the installed CLI and HTTP over disposable filesystem sockets only."""

import asyncio
import base64
import os
import secrets
import ssl
import stat
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from schedule_dav.binding import database_id
from schedule_dav.discovery import Mount
from schedule_dav.service import credential
from schedule_dav.transport import listener

from .test_checkpoint import certificates, cli, event
from .test_protocol import NS, PROPS, C, D, find, properties, query, responses


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    root = tmp_path_factory.mktemp("mount")
    data = root / "profile"
    cli(data, "init")
    uid = event(data, "Mounted", "primary", 10)
    token = root / "secret"
    token.touch(mode=0o600)
    token.write_text(secrets.token_urlsafe(32))
    _, trust = certificates(root)
    common = [
        sys.executable,
        "-I",
        "-m",
        "schedule_dav",
        "--data-dir",
        str(data),
        "--database-id",
        database_id(data / "schedule-agent.db"),
        "--calendar",
        "primary",
        "--credential-file",
        str(token),
    ]
    tls = ["--certificate", str(root / "cert.pem"), "--key", str(root / "key.pem")]
    return common, tls, trust, token, uid


@asynccontextmanager
async def running(path, args, base, *, tls):
    env = os.environ.copy()
    env.pop("SCHEDULE_DAV_BASE_PATH", None)
    if base is not None:
        env["SCHEDULE_DAV_BASE_PATH"] = base
    process = await asyncio.create_subprocess_exec(
        *args,
        "--socket",
        str(path),
        env=env,
        stderr=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(15):
            while True:
                if process.returncode is not None:
                    pytest.fail((await process.stderr.read()).decode())
                try:
                    _, writer = await asyncio.open_unix_connection(
                        path, ssl=tls, server_hostname="localhost" if tls else None
                    )
                except (FileNotFoundError, ConnectionRefusedError):
                    await asyncio.sleep(0.05)
                else:
                    writer.close()
                    await writer.wait_closed()
                    break
        yield
    finally:
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.wait(), timeout=10)


async def exchange(
    path,
    tls: ssl.SSLContext | None,
    token,
    method,
    url,
    *,
    body="",
    status=207,
    condition="",
    headers=False,
    username="casey@example.org",
):
    reader, writer = await asyncio.open_unix_connection(
        path, ssl=tls, server_hostname="localhost" if tls else None
    )
    auth = base64.b64encode(f"{username}:{token}".encode()).decode()
    media = "text/calendar" if method == "PUT" else "application/xml"
    try:
        writer.write(
            (
                f"{method} {url} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
                f"Authorization: Basic {auth}\r\nDepth: 1\r\nX-Forwarded-Prefix: /spoof/\r\n"
                f"X-Forwarded-Proto: https\r\nForwarded: proto=https\r\n"
                f"{condition}Content-Type: {media}\r\nContent-Length: {len(body.encode())}\r\n\r\n{body}"
            ).encode()
        )
        await writer.drain()
        head, payload = (await asyncio.wait_for(reader.read(), 5)).split(b"\r\n\r\n", 1)
        assert int(head.split()[1]) == status, head
        return head if headers else payload
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base", "proxy"), [(None, False), ("/nested/test/", False), ("/schedule/dav/", True)]
)
async def test_follow_discovery_over_socket(sample, base, proxy):
    common, tls, trust, secret, uid = sample
    args = common + (["--proxy-unix"] if proxy else tls)
    context = None if proxy else trust
    mount = base or "/"
    password = secret.read_text()
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp) / "socket"
        directory.mkdir()
        # A private outer directory keeps the test isolated even when an
        # alternate supplementary group is available for the setgid check.
        groups = set(os.getgroups()) - {os.getgid()}
        if proxy and groups:
            os.chown(directory, -1, min(groups))
        directory.chmod(0o2710 if proxy else 0o700)
        path = directory / "dav.sock"
        async with running(path, args, base, tls=context):
            info = path.stat()
            assert stat.S_ISSOCK(info.st_mode)
            assert stat.S_IMODE(info.st_mode) == (0o660 if proxy else 0o600)
            assert info.st_gid == directory.stat().st_gid
            assert info.st_uid == os.getuid()

            async def call(method, url, body="", status=207):
                return await exchange(
                    path, context, password, method, url, body=body, status=status
                )

            await exchange(path, context, "wrong", "PROPFIND", mount, status=401)
            await exchange(path, context, password, "PROPFIND", mount, status=401, username="phone")
            await call("OPTIONS", mount, status=200)
            response = responses(await call("PROPFIND", mount, find("<d:current-user-principal/>")))
            principal = properties(response[mount])[D + "current-user-principal"].findtext(
                D + "href"
            )
            assert principal == mount + "@principal/"
            response = responses(
                await call("PROPFIND", principal, find("<c:calendar-home-set/><d:principal-URL/>"))
            )
            props = properties(response[principal])
            assert props[D + "principal-URL"].findtext(D + "href") == principal
            home = props[C + "calendar-home-set"].findtext(D + "href")
            assert home == mount
            listing = responses(await call("PROPFIND", home, find("<d:resourcetype/>")))
            [collection] = set(listing) - {home}
            assert collection == mount + "primary/"
            listing = responses(await call("PROPFIND", collection, find("<d:getetag/>")))
            [href] = set(listing) - {collection}
            assert href == f"{collection}{uid}.ics"
            data = await call("GET", href, status=200)
            assert b"SUMMARY:Mounted" in data
            await call("PUT", href, status=405)
            assert set(responses(await call("REPORT", collection, query()))) == {href}
            missing = collection + "missing.ics"

            def multi(other):
                return f"<c:calendar-multiget {NS}>{PROPS}<d:href>{href}</d:href><d:href>{other}</d:href></c:calendar-multiget>"

            result = responses(await call("REPORT", collection, multi(missing)))
            assert properties(result[href])[C + "calendar-data"].text.encode() == data
            assert result[missing].findtext(D + "status") == "HTTP/1.1 404 Not Found"
            if base:
                for outside in (
                    "/",
                    "/@principal/",
                    f"/primary/{uid}.ics",
                    base[:-1],
                    base + "../primary/",
                    base + "%2e%2e/",
                    base + "/primary/",
                    base + base[1:],
                ):
                    await call("PROPFIND", outside, status=404)
                await call("REPORT", collection, multi(f"/primary/{uid}.ics"), status=400)
                await call("REPORT", collection, multi(base + "../outside.ics"), status=400)
            if proxy:
                directory.chmod(0o710)
                await call("GET", href, status=403)
                directory.chmod(0o2710)
                path.chmod(0o600)
                await call("GET", href, status=403)
        assert not path.exists()


@pytest.mark.asyncio
async def test_reject_unsafe_socket_and_modes(sample):
    common, tls, *_ = sample
    with tempfile.TemporaryDirectory() as tmp:
        parent = Path(tmp)
        path = parent / "dav.sock"
        for mode, flags in [
            (0o2710, []),
            (0o2710, ["--proxy-unix", *tls]),
            (0o2770, ["--proxy-unix"]),
            (0o2711, ["--proxy-unix"]),
            (0o710, ["--proxy-unix"]),
            (0o2710, tls),
        ]:
            parent.chmod(mode)
            process = await asyncio.create_subprocess_exec(
                *common, "--socket", str(path), *flags, stderr=asyncio.subprocess.PIPE
            )
            try:
                _, errors = await asyncio.wait_for(process.communicate(), 8)
                assert process.returncode == 2, errors
                assert not path.exists()
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "relative/",
        "/no-slash",
        "//",
        "/../",
        "/a/./",
        "/a//b/",
        "/a%2fb/",
        "/a?b/",
        "/a#b/",
        "https://host/",
    ],
)
def test_invalid_mount(bad):
    with pytest.raises(ValueError, match="SCHEDULE_DAV_BASE_PATH"):
        Mount(bad)


@pytest.mark.parametrize("login", [None, "", "a:b", " leading", "a\nb"])
def test_invalid_login(monkeypatch, tmp_path, login):
    secret = tmp_path / "secret"
    secret.write_text("x" * 32)
    secret.chmod(0o600)
    if login is None:
        monkeypatch.delenv("SCHEDULE_DAV_USERNAME")
    else:
        monkeypatch.setenv("SCHEDULE_DAV_USERNAME", login)
    with pytest.raises(ValueError, match="SCHEDULE_DAV_USERNAME"):
        credential(secret)


def test_listener_never_unlinks_unowned_entries():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "dav.sock"
        path.write_text("existing")
        with pytest.raises(OSError, match="Address already in use"), listener(path, proxy=False):
            pytest.fail("claimed an occupied path")
        assert path.read_text() == "existing"
        path.unlink()
        with listener(path, proxy=False):
            path.unlink()
            path.write_text("replacement")
        assert path.read_text() == "replacement"
