"""Authenticated direct TLS or a specifically bound local proxy socket."""

import base64
import hmac
import os
import re
import ssl
import stat
from pathlib import Path

from aiohttp import web
from sqlalchemy.exc import SQLAlchemyError

from .binding import Binding
from .cards import BOOK, MEMBER, BookBinding
from .discovery import Mount, ReadApp
from .engine import AddressBook, Backend, Collection
from .transport import ProxySocket
from .writes import mutate


def tls_context(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx


def credential(path: Path) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise ValueError("Private credential file required")
    token = path.read_bytes().removesuffix(b"\n")
    if not re.fullmatch(rb"[a-zA-Z0-9_-]{32,128}", token):
        raise ValueError("Invalid DAV credential file")
    username = os.environ.get("SCHEDULE_DAV_USERNAME", "")
    if not re.fullmatch(r"[!-9;-~]{1,254}", username):
        raise ValueError(
            "Set SCHEDULE_DAV_USERNAME to a printable ASCII login without spaces or colon"
        )
    return base64.b64encode(username.encode("ascii") + b":" + token)


def authorized(request: web.Request, secret: Path) -> bool:
    try:
        scheme, value = request.headers.get("Authorization", "").split(" ", 1)
        return scheme.lower() == "basic" and hmac.compare_digest(value.encode(), credential(secret))
    except (ValueError, OSError):
        return False


def target(
    request: web.Request, roots: dict[str, Binding | BookBinding], mount: Mount
) -> tuple[set[str], str | None, list[Binding | BookBinding]]:
    """Resolve only the configured namespace; never route by profile name."""
    if request.raw_path != request.path:
        raise web.HTTPNotFound()
    methods = {"OPTIONS", "PROPFIND"}
    if request.path in {mount.home, mount.principal}:
        return methods, None, list(roots.values())
    root = next((path for path in roots if request.path.startswith(path)), None)
    if root is None:
        raise web.HTTPNotFound()
    source = roots[root]
    if request.path == root:
        return methods | {"REPORT"}, None, [source]
    cards = isinstance(source, BookBinding)
    name = request.path.removeprefix(root)
    if not re.fullmatch(MEMBER if cards else r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,199}\.ics", name):
        raise web.HTTPNotFound()
    return methods | {"GET"}, name, [source]


def check_body(request: web.Request) -> None:
    if request.method == "PROPFIND" and request.headers.get("Depth", "infinity") not in {
        "0",
        "1",
        "infinity",
    }:
        raise web.HTTPBadRequest()
    if request.body_exists and (
        request.content_length is None
        or request.content_length > 65536
        or "Content-Encoding" in request.headers
    ):
        raise web.HTTPBadRequest()


def account(
    binding: Binding | BookBinding | None, book: BookBinding | None, mount: Mount
) -> dict[str, Binding | BookBinding]:
    if isinstance(binding, BookBinding):
        if book is not None:
            raise ValueError("Only one address book allowed")
        book, binding = binding, None
    roots: dict[str, Binding | BookBinding] = {}
    if binding is not None:
        roots[mount.collection(binding.calendar)] = binding
        if book is not None and (
            binding.writable
            or binding.calendar.casefold() == BOOK
            or binding.database != book.database
            or binding.identity != book.identity
        ):
            raise ValueError(
                "Combined collections require distinct names and one read-only profile"
            )
    if book is not None:
        roots[mount.collection(BOOK)] = book
    if not roots:
        raise ValueError("Missing collection")
    return roots


async def snapshot(sources: list[Binding | BookBinding], name: str | None, mount: Mount) -> Backend:
    # Only home/principal discovery sees both collections. A REPORT never can.
    collections: list[Collection | AddressBook] = []
    for source in sources:
        if isinstance(source, BookBinding):
            collections.append(AddressBook(await source.snapshot(name)))
        else:
            collections.append(
                Collection(
                    source.calendar,
                    await source.snapshot(name),
                    omit_notes=not source.disposable_writes,
                )
            )
    return Backend(collections, mount)


def application(
    binding: Binding | BookBinding | None,
    secret: Path,
    *,
    book: BookBinding | None = None,
    mount: Mount = Mount(),
    proxy: ProxySocket | None = None,
) -> web.Application:
    if os.environ.get("XANDIKOS_DUMP_DAV_XML"):
        raise ValueError("DAV XML dumps are forbidden")
    credential(secret)
    roots = account(binding, book, mount)
    writable = isinstance(binding, Binding) and binding.writable

    if isinstance(binding, Binding) and binding.disposable_writes and proxy is not None:
        raise ValueError("Disposable writes require direct TLS")

    async def handle(request: web.Request) -> web.StreamResponse:
        if not request.secure and (proxy is None or not proxy.permits(request)):
            raise web.HTTPForbidden()
        if not authorized(request, secret):
            raise web.HTTPUnauthorized(headers={"WWW-Authenticate": 'Basic realm="Schedule DAV"'})
        methods, name, sources = target(request, roots, mount)
        if writable and name is not None:
            methods.update({"PUT", "DELETE"})
        if request.method not in methods:
            raise web.HTTPMethodNotAllowed(request.method, methods)
        check_body(request)

        try:
            if (
                isinstance(binding, Binding)
                and name is not None
                and request.method in {"PUT", "DELETE"}
            ):
                return await mutate(request, binding, name)
            reader = await snapshot(sources, name, mount)
        except (ValueError, KeyError, SQLAlchemyError, OSError):
            raise web.HTTPServiceUnavailable() from None
        if reader.get_resource(request.path) is None:
            raise web.HTTPNotFound()
        try:
            return await ReadApp(reader, methods, writable=writable).aiohttp_handler(request)
        except (ValueError, OverflowError):
            # A Core expansion limit or invalid wall time must never become a
            # successful but incomplete listing.
            raise web.HTTPServiceUnavailable() from None

    async def cleanup(_app: web.Application) -> None:
        for source in roots.values():
            await source.engine.dispose()

    async def no_store(_request: web.Request, response: web.StreamResponse) -> None:
        # Xandikos streams GET before aiohttp_handler returns.
        response.headers["Cache-Control"] = "private, no-store"

    app = web.Application(client_max_size=65536)
    if any(isinstance(source, BookBinding) for source in roots.values()):
        app.on_response_prepare.append(no_store)
    app.router.add_route("*", "/{path_info:.*}", handle)
    app.on_cleanup.append(cleanup)
    return app
