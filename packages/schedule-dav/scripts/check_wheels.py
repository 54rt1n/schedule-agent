# ruff: noqa: INP001
"""Exercise newly built DAV/Core artifacts in scratch, without installing them."""

import base64
import os
import secrets
import socket
import ssl
import subprocess
import sys
import sysconfig
import tempfile
import time
import zipfile
from http.client import HTTPResponse
from pathlib import Path

LAUNCH = """
import runpy,sys
from pathlib import Path
root=Path.cwd()/'unpacked'
# -S bypasses editable .pth files; use only third-party dependencies from the venv.
sys.path.append(sys.argv.pop(1))
sys.path.insert(0,str(root))
from schedule_core import interchange
from schedule_dav import binding,writes
for mod in (interchange,binding,writes):
    assert Path(mod.__file__).is_relative_to(root),mod.__file__
assert not any('schedule_dav_tests' in name for name in sys.modules)
sys.argv=sys.argv[1:]
runpy.run_module(sys.argv[0],run_name='__main__')
"""
BODY = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Lab//EN
BEGIN:VEVENT
UID:wheel-proof
SUMMARY:Built
DTSTAMP:20300101T120000Z
DTSTART;VALUE=DATE:20300310
END:VEVENT
END:VCALENDAR
""".replace(b"\n", b"\r\n")


def exchange(root: Path, method: str, token: str) -> tuple[int, bytes]:
    context = ssl.create_default_context(cafile=str(root / "cert.pem"))
    auth = base64.b64encode(f"wheel-user:{token}".encode()).decode()
    body = BODY if method == "PUT" else b""
    condition = "If-None-Match: *\r\n" if body else ""
    with socket.socket(socket.AF_UNIX) as raw:
        raw.settimeout(10)
        raw.connect(str(root / "lab.sock"))
        with context.wrap_socket(raw, server_hostname="localhost") as client:
            client.sendall(
                (
                    f"{method} /lab/proof.ics HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
                    f"Authorization: Basic {auth}\r\n{condition}Content-Type: text/calendar\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n"
                ).encode()
                + body
            )
            with HTTPResponse(client) as response:
                response.begin()
                return response.status, response.read()


def probe(root: Path) -> None:
    profile = root / "fresh"
    python = [sys.executable, "-I", "-S", "-c", LAUNCH, sysconfig.get_path("purelib")]
    result = subprocess.check_output(
        [
            *python,
            "schedule_dav.prepare",
            "--new-disposable",
            str(profile),
            "--timezone",
            "America/Chicago",
        ],
        cwd=root,
        text=True,
        timeout=20,
    )
    pin = result.strip().split("database-id=")[-1]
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
            "key.pem",
            "-out",
            "cert.pem",
        ],
        cwd=root,
        capture_output=True,
        check=True,
        timeout=20,
    )
    token = secrets.token_urlsafe(32)
    secret = root / "token"
    secret.touch(mode=0o600)
    secret.write_text(token)
    args = [
        *python,
        "schedule_dav",
        "--data-dir",
        str(profile),
        "--database-id",
        pin,
        "--calendar",
        "lab",
        "--credential-file",
        str(secret),
        "--certificate",
        "cert.pem",
        "--key",
        "key.pem",
        "--socket",
        str(root / "lab.sock"),
    ]
    for flags in (["--disposable-writes"], []):
        env = {k: v for k, v in os.environ.items() if k != "SCHEDULE_DAV_BASE_PATH"}
        env["SCHEDULE_DAV_USERNAME"] = "wheel-user"
        with subprocess.Popen([*args, *flags], cwd=root, env=env) as process:
            try:
                deadline = time.monotonic() + 15
                while True:
                    try:
                        status, _ = exchange(root, "PUT", token)
                        break
                    except (FileNotFoundError, ConnectionRefusedError):
                        if process.poll() is not None or time.monotonic() > deadline:
                            raise
                        time.sleep(0.05)
                assert status == (201 if flags else 405), status
                code, body = exchange(root, "GET", token)
                assert code == 200
                assert b"UID:wheel-proof" in body
                assert b"X-SCHEDULE-KIND:all_day" in body
            finally:
                process.terminate()
                process.wait(timeout=10)
        assert not (root / "lab.sock").exists()
    sys.stdout.write("Unpacked wheels: fresh lab, direct TLS PUT/GET, read-only restart passed.\n")


def main() -> None:
    root = Path(__file__).resolve().parents[3]
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as folder:
        for package in ("schedule-core", "schedule-dav"):
            subprocess.run(
                ["uv", "build", "--offline", "--package", package, "--wheel", "--out-dir", folder],
                cwd=root,
                check=True,
            )
        for wheel in Path(folder).glob("*.whl"):
            with zipfile.ZipFile(wheel) as archive:
                archive.extractall(Path(folder) / "unpacked")
        probe(Path(folder))


if __name__ == "__main__":
    main()
