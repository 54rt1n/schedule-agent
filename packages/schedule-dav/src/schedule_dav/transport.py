"""Pre-bind private Unix listeners before aiohttp starts accepting requests."""

import os
import socket
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web


def check_directory(path: Path, *, proxy: bool) -> os.stat_result:
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("Require a canonical absolute socket path")
    parent = path.parent.stat()
    expected = 0o2710 if proxy else 0o700
    if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != expected:
        raise ValueError(f"Require an owned socket directory with mode {expected:04o}")
    return parent


@dataclass(frozen=True)
class ProxySocket:
    path: Path
    identity: os.stat_result

    def permits(self, request: web.Request) -> bool:
        transport = request.transport
        sock = transport.get_extra_info("socket") if transport else None
        if sock is None or sock.family != socket.AF_UNIX or sock.getsockname() != str(self.path):
            return False
        try:
            parent = check_directory(self.path, proxy=True)
            current = self.path.lstat()
        except (OSError, ValueError):
            return False
        return (
            os.path.samestat(current, self.identity)
            and stat.S_ISSOCK(current.st_mode)
            and stat.S_IMODE(current.st_mode) == 0o660
            and current.st_uid == os.getuid()
            and current.st_gid == parent.st_gid == self.identity.st_gid
        )


@contextmanager
def listener(path: Path, *, proxy: bool) -> Iterator[tuple[socket.socket, ProxySocket | None]]:
    parent = check_directory(path, proxy=proxy)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        # Single-threaded CLI startup. Never unlink an existing or stale path.
        previous = os.umask(0o177)
        try:
            sock.bind(str(path))
        finally:
            os.umask(previous)
        identity = path.lstat()
        try:
            if proxy and identity.st_gid != parent.st_gid:
                raise ValueError("Socket did not inherit the proxy directory group")
            path.chmod(0o660 if proxy else 0o600)
            yield sock, ProxySocket(path, identity) if proxy else None
        finally:
            with suppress(FileNotFoundError):
                if os.path.samestat(path.lstat(), identity):
                    path.unlink()
