"""Private Unix socket only. No default data directory, address or credential."""

import argparse
import os
from pathlib import Path

from aiohttp import web

from .binding import Binding
from .cards import BOOK, BookBinding
from .discovery import Mount
from .service import application, credential, tls_context
from .transport import check_directory, listener


class Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            parser.error(f"Repeated {option_string}")
        setattr(namespace, self.dest, values)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for flag in ("data-dir", "credential-file", "socket"):
        parser.add_argument(f"--{flag}", type=Path, required=True, action=Once)
    parser.add_argument("--certificate", type=Path, action=Once)
    parser.add_argument("--key", type=Path, action=Once)
    parser.add_argument(
        "--proxy-unix",
        action="store_true",
        help="Allow HTTP only on a restricted Unix socket behind local TLS termination",
    )
    parser.add_argument("--database-id", required=True, action=Once)
    parser.add_argument("--calendar", action=Once)
    parser.add_argument(
        "--contact-id",
        action="append",
        help="Enable read-only CardDAV: repeat for each allowed contact UUID",
    )
    parser.add_argument(
        "--disposable-writes",
        action="store_true",
        help="Direct TLS only; requires the disposable test schema",
    )
    parser.add_argument(
        "--calendar-writes", action="store_true", help="Conditional primary calendar writes"
    )
    args = parser.parse_args()
    if args.calendar_writes and (
        args.calendar != "primary" or args.disposable_writes or args.contact_id
    ):
        parser.error("Calendar writes require primary only")
    if args.calendar is None and not args.contact_id:
        parser.error("Select --calendar or at least one --contact-id")
    if args.contact_id and args.disposable_writes:
        parser.error("Address books require a read-only account")
    if args.contact_id and args.calendar is not None and args.calendar.casefold() == BOOK:
        parser.error("Calendar collides with address book")
    if args.disposable_writes and (args.proxy_unix or args.calendar == "primary"):
        parser.error("Disposable writes require direct TLS and a non-primary test calendar")
    if args.proxy_unix and (args.certificate or args.key):
        parser.error("--proxy-unix cannot be combined with direct TLS options")
    if not args.proxy_unix and not (args.certificate and args.key):
        parser.error("Direct TLS requires --certificate and --key")
    try:
        mount = Mount(os.environ.get("SCHEDULE_DAV_BASE_PATH", "/"))
        check_directory(args.socket, proxy=args.proxy_unix)
        credential(args.credential_file)
        context = None if args.proxy_unix else tls_context(args.certificate, args.key)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))

    async def create() -> web.Application:
        calendar = None
        book = None
        try:
            if args.calendar is not None:
                calendar = await Binding.open(
                    args.data_dir,
                    args.database_id,
                    args.calendar,
                    disposable_writes=args.disposable_writes,
                    calendar_writes=args.calendar_writes,
                )
            if args.contact_id:
                book = await BookBinding.open(args.data_dir, args.database_id, args.contact_id)
            return application(calendar, args.credential_file, book=book, mount=mount, proxy=proxy)
        except BaseException:
            for source in (calendar, book):
                if source is not None:
                    await source.engine.dispose()
            raise

    with listener(args.socket, proxy=args.proxy_unix) as (sock, proxy):
        web.run_app(create(), sock=sock, ssl_context=context, access_log=None, print=None)


if __name__ == "__main__":
    main()
