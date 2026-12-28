"""CardDAV reports over the already authorized, request-local projection."""

import re
from collections.abc import Callable
from xml.etree import ElementTree as ET

from schedule_core.contracts import ContactDetail
from xandikos import carddav, davcommon, webdav

from .cards import MEMBER
from .reports import DAV

CARD = "{" + carddav.NAMESPACE + "}"


class Unsupported(webdav.PreconditionFailure):
    statuscode = "403 Forbidden"

    def __init__(self, condition: str = "supported-filter") -> None:
        super().__init__(CARD + condition, "Unsupported address book report option")


class SupportedData(carddav.SupportedAddressDataProperty):
    async def get_value(self, _href, resource, el, _environ):
        # Xandikos 0.4.11 emits content-type instead of address-data-type.
        for mime, version in resource.get_supported_address_data_types():
            ET.SubElement(
                el, CARD + "address-data-type", {"content-type": mime, "version": version}
            )


def requested(body: ET.Element) -> ET.Element:
    props = body.findall(DAV + "prop")
    if len(props) != 1 or not len(props[0]):
        raise webdav.BadRequestError("Expected DAV properties")
    for prop in props[0]:
        if len(prop):
            raise Unsupported("supported-address-data")
        if prop.tag == CARD + "address-data" and (
            prop.attrib.keys() - {"content-type", "version"}
            or prop.get("content-type", "text/vcard") != "text/vcard"
            or prop.get("version", "3.0") != "3.0"
        ):
            raise Unsupported("supported-address-data")
    return props[0]


def predicate(node: ET.Element) -> Callable[[ContactDetail], bool]:
    fields = {
        "FN": lambda r: [r.name],
        "UID": lambda r: [str(r.id)],
        "TEL": lambda r: [e.value for e in r.phones],
        "EMAIL": lambda r: [e.value for e in r.emails],
    }
    key = node.get("name", "").upper()
    if (
        node.tag != CARD + "prop-filter"
        or node.attrib.keys() != {"name"}
        or key not in fields
        or len(node) > 1
    ):
        raise Unsupported
    values = fields[key]
    if not len(node):
        return lambda row: bool(values(row))
    text = node[0]
    if (
        text.tag != CARD + "text-match"
        or len(text)
        or not text.text
        or text.attrib.keys() - {"match-type", "collation"}
        or text.get("collation", "i;unicode-casemap") != "i;unicode-casemap"
    ):
        raise Unsupported
    operators = {
        "contains": str.__contains__,
        "equals": str.__eq__,
        "starts-with": str.startswith,
        "ends-with": str.endswith,
    }
    match_type = text.get("match-type", "contains")
    if match_type not in operators:
        raise Unsupported
    op = operators[match_type]
    needle = text.text.casefold()
    return lambda row: any(op(value.casefold(), needle) for value in values(row))


class CardQuery(carddav.AddressbookQueryReporter):
    @webdav.multistatus
    async def report(  # noqa: PLR0917 - Xandikos reporter contract
        self, environ, body, _resources_by_hrefs, properties, href, collection, depth, _strict
    ):
        props = requested(body)
        filters = body.findall(CARD + "filter")
        if len(body) != 2 or len(filters) != 1 or depth not in {"0", "1"}:
            raise Unsupported
        node = filters[0]
        if node.attrib.keys() - {"test"} or node.get("test", "anyof") not in {"allof", "anyof"}:
            raise Unsupported
        combine = all if node.get("test") == "allof" else any
        checks = [predicate(child) for child in node]
        if depth == "0":
            return
        for name, obj in collection.members():
            if checks and not combine(check(obj.row) for check in checks):
                continue
            path = href + name
            values = davcommon.get_properties_with_data(
                self.data_property, path, obj, properties, environ, props
            )
            yield webdav.Status(path, "200 OK", propstat=[p async for p in values])


class CardMultiGet(carddav.AddressbookMultiGetReporter):
    async def report(  # noqa: PLR0917 - Xandikos reporter contract
        self, environ, body, resources_by_hrefs, properties, href, collection, depth, strict
    ):
        requested(body)
        targets = body.findall(DAV + "href")
        if not targets or len(body) != len(targets) + 1 or depth not in {"0", "1"}:
            raise webdav.BadRequestError("Expected address book member paths")
        for target in targets:
            if len(target) or not re.fullmatch(re.escape(href) + MEMBER, target.text or ""):
                raise webdav.BadRequestError("Expected a canonical local card path")
        return await super().report(
            environ, body, resources_by_hrefs, properties, href, collection, depth, strict
        )
