"""One authenticated principal with explicitly selected collections."""

import re
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from xandikos import access, caldav, carddav, webdav

from .card_reports import CardMultiGet, CardQuery, SupportedData
from .reports import MultiGet, Query, ReportMethod


@dataclass(frozen=True)
class Mount:
    home: str = "/"

    def __post_init__(self) -> None:
        if not re.fullmatch(r"/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*/)*", self.home):
            raise ValueError("SCHEDULE_DAV_BASE_PATH must be / or a canonical /prefix/ path")

    @property
    def principal(self) -> str:
        return self.home + "@principal/"

    def collection(self, calendar: str) -> str:
        return f"{self.home}{calendar}/"


class Principal(webdav.Principal):
    resource_types = (webdav.PRINCIPAL_RESOURCE_TYPE,)

    def __init__(self, mount: Mount) -> None:
        self.mount = mount

    def get_calendar_home_set(self):
        return [self.mount.home]

    def get_addressbook_home_set(self):
        return [self.mount.home]

    def get_principal_url(self):
        return self.mount.principal

    def get_displayname(self):
        return "Phone"

    async def get_etag(self):
        raise KeyError


class Home(webdav.Collection):
    def __init__(self, collections):
        self.collections = collections

    def members(self):
        return [(item.name, item) for item in self.collections]

    def get_displayname(self):
        return "Schedule"

    async def get_etag(self):
        raise KeyError

    def get_ctag(self):
        raise KeyError


class Privileges(access.CurrentUserPrivilegeSetProperty):
    def __init__(self, writable_collection: webdav.Resource | None) -> None:
        self.writable_collection = writable_collection

    # Xandikos' default grants DAV:all.
    async def get_value(self, _href, _resource, el, _environ):
        names = ["read"]
        if self.writable_collection is not None and _resource is self.writable_collection:
            names.extend(["bind", "unbind", "write-content"])
        for name in names:
            privilege = ET.SubElement(el, "{DAV:}privilege")
            ET.SubElement(privilege, "{DAV:}" + name)


class CardContentType(webdav.GetContentTypeProperty):
    def supported_on(self, resource):
        return not resource.resource_types


class ReadApp(webdav.WebDAVApp):
    def _get_dav_features(self, _resource):
        # The default advertises sync, scheduling, locks and address books.
        return self.features

    def __init__(self, backend, methods, *, writable=False):
        super().__init__(backend)
        self.features = ["1"]
        self.register_methods([ReportMethod()])
        self.methods = {name: self.methods[name] for name in methods}
        if any(isinstance(item, carddav.Addressbook) for item in backend.collections):
            self.features.append(carddav.FEATURE)
            self.register_reporters([CardQuery(), CardMultiGet()])
            self.register_properties(
                [carddav.AddressbookHomeSetProperty(), SupportedData(), CardContentType()]
            )
        if any(isinstance(item, caldav.Calendar) for item in backend.collections):
            self.features.append("calendar-access")
            self.register_reporters([Query(), MultiGet()])
            self.register_properties(
                [caldav.CalendarHomeSetProperty(), caldav.SupportedCalendarComponentSetProperty()]
            )
        self.register_properties(
            [
                webdav.CurrentUserPrincipalProperty(lambda _: backend.mount.principal),
                webdav.PrincipalURLProperty(),
                webdav.ResourceTypeProperty(),
                webdav.DisplayNameProperty(),
                webdav.GetETagProperty(),
                webdav.AppleGetCTagProperty(),
                webdav.DAVGetCTagProperty(),
                webdav.SupportedReportSetProperty(self.reporters),
                Privileges(backend.collection if writable else None),
            ]
        )
