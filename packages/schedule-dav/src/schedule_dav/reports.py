"""A deliberately narrow VEVENT filter. Only Core expands recurrences."""

import re
from datetime import UTC, datetime, timedelta

from schedule_core.calendar_service import occurrences, utc
from schedule_core.db.models.event import Event
from schedule_core.items import ItemDetail, item_agenda
from xandikos import caldav, davcommon, webdav

DAV = "{DAV:}"
CAL = "{urn:ietf:params:xml:ns:caldav}"


class UnsupportedFilter(webdav.PreconditionFailure):
    statuscode = "403 Forbidden"

    def __init__(self):
        super().__init__(
            CAL + "supported-filter", "Only VCALENDAR/VEVENT time ranges are supported"
        )


def instant(raw: str) -> datetime:
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", raw):
        raise webdav.BadRequestError("Expected a UTC date-time")
    try:
        return datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise webdav.BadRequestError("Invalid date-time") from None


def window(node) -> tuple[datetime | None, datetime | None]:
    for kind in ("VCALENDAR", "VEVENT"):
        if len(node) != 1:
            raise UnsupportedFilter
        node = node[0]
        if node.tag != CAL + "comp-filter" or node.attrib != {"name": kind}:
            raise UnsupportedFilter
        if not len(node):
            return None, None
    if len(node) != 1 or node[0].tag != CAL + "time-range" or len(node[0]):
        raise UnsupportedFilter
    bounds = node[0].attrib
    if not bounds or bounds.keys() - {"start", "end"}:
        raise webdav.BadRequestError("Invalid time-range bounds")
    start = instant(bounds["start"]) if "start" in bounds else None
    end = instant(bounds["end"]) if "end" in bounds else None
    if start and end and start >= end:
        raise webdav.BadRequestError("Empty time-range")
    return start, end


def matches(row: Event | ItemDetail, start: datetime | None, end: datetime | None) -> bool:
    if start is None and end is None:
        return True
    if isinstance(row, ItemDetail) and row.kind == "anniversary" and not row.end:
        # DATE events occupy the whole day, not only Core's agenda marker at midnight.
        row = row.model_copy(update={"end": row.start + timedelta(days=1)})
    expand = occurrences if isinstance(row, Event) else item_agenda
    lower = start or datetime(2, 1, 1, tzinfo=UTC)
    if end is not None:
        return bool(expand(row, lower, end))
    # A past-event cutoff has no end. Probe nearby first so unbounded rules do
    # not need to materialize their whole future. Never return an incomplete
    # success if Core rejects the range or hits its expansion limit.
    upper = datetime.max.replace(tzinfo=UTC)
    # A future master may be far beyond the cutoff. Include its first day in
    # the probe (and still check earlier overrides using the original lower bound).
    anchor = utc(row.start_time) if isinstance(row, Event) else row.start
    probe = max(lower, anchor) if isinstance(anchor, datetime) else lower
    for span in (timedelta(days=1), timedelta(days=366)):
        if probe < upper - span and expand(row, lower, probe + span):
            return True
    return bool(expand(row, lower, upper))


def requested_properties(body):
    props = body.findall(DAV + "prop")
    if len(props) != 1 or not len(props[0]):
        raise webdav.BadRequestError("A DAV prop element is required")
    if any(len(element) for element in props[0]):
        raise UnsupportedFilter
    return props[0]


class Query(caldav.CalendarQueryReporter):
    @webdav.multistatus
    async def report(  # noqa: PLR0917 - Xandikos reporter contract
        self, environ, body, _resources_by_hrefs, properties, href, collection, depth, _strict
    ):
        props = requested_properties(body)
        node = body.find(CAL + "filter")
        if node is None or len(body) != 2 or node.attrib or depth not in {"0", "1"}:
            raise UnsupportedFilter
        start, end = window(node)
        if depth == "0":
            return
        for name, obj in collection.members():
            if matches(obj.row, start, end):
                path = href + name
                values = davcommon.get_properties_with_data(
                    self.data_property, path, obj, properties, environ, props
                )
                yield webdav.Status(path, "200 OK", propstat=[p async for p in values])


class MultiGet(caldav.CalendarMultiGetReporter):
    async def report(  # noqa: PLR0917 - Xandikos reporter contract
        self, environ, body, resources_by_hrefs, properties, href, collection, depth, strict
    ):
        requested_properties(body)
        targets = body.findall(DAV + "href")
        if not targets or len(targets) + 1 != len(body):
            raise webdav.BadRequestError("Expected calendar object hrefs")
        home = href.rstrip("/").rsplit("/", 1)[0] + "/"
        for target in targets:
            # Do not let the stock URL parser discard a foreign authority or
            # resolve metadata resources as calendar objects.
            if (
                not target.text
                or not target.text.endswith(".ics")
                or not target.text.startswith(home)
                or any(part in {".", ".."} for part in target.text.split("/"))
                or not re.fullmatch(r"/[A-Za-z0-9_./-]+", target.text)
                or "//" in target.text
            ):
                raise webdav.BadRequestError("Expected an absolute path")
        return await super().report(
            environ, body, resources_by_hrefs, properties, href, collection, depth, strict
        )


class ReportMethod(webdav.ReportMethod):
    async def handle(self, request, environ, app):
        response = await super().handle(request, environ, app)
        if response.status == 207:
            # XML processors normalize literal CRLF to LF. A character reference
            # keeps the exact GET bytes after XML decoding, including folds.
            response.body = b"".join(response.body).replace(b"\r", b"&#13;")
            response.headers = [
                (k, v) for k, v in response.headers if k.lower() != "content-length"
            ]
        return response
