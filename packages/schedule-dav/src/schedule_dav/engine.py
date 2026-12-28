"""Request-local Xandikos backend. No Git store or DAV-side persistence."""

from hashlib import sha256

from schedule_core.contracts import ContactDetail
from schedule_core.db.models.event import Event
from schedule_core.items import ItemDetail
from xandikos import caldav, carddav, webdav

from . import cards
from .codec import encode
from .discovery import Home, Mount, Principal
from .identity import External


class Object(webdav.Resource):
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.etag = f'"{sha256(self.body).hexdigest()}"'

    async def get_body(self) -> list[bytes]:
        return [self.body]

    async def get_etag(self) -> str:
        return self.etag

    def get_content_language(self) -> str:
        raise KeyError

    def get_last_modified(self) -> str:
        raise KeyError


class CalendarObject(Object):
    def __init__(self, event: Event | ItemDetail | External, *, omit_notes: bool = False) -> None:
        self.row = event.row if isinstance(event, External) else event
        self.uid = event.uid if isinstance(event, (External, Event)) else str(event.id)
        self.instance = str(event.row.id) if isinstance(event, External) else None
        super().__init__(encode(event, omit_notes=omit_notes))

    def get_displayname(self) -> str:
        return self.row.title

    def get_content_type(self) -> str:
        return "text/calendar"


class Card(Object):
    def __init__(self, row: ContactDetail) -> None:
        self.row = row
        super().__init__(cards.encode(row))

    def get_displayname(self) -> str:
        return self.row.name

    def get_content_type(self) -> str:
        return "text/vcard"


class Members:
    resources: dict[str, Object]
    name: str

    def members(self):
        return self.resources.items()

    def get_displayname(self) -> str:
        return self.name

    def get_ctag(self) -> str:
        digest = sha256()
        for name, obj in sorted(self.members()):
            digest.update(f"{name}:{obj.etag}\n".encode())
        return digest.hexdigest()

    async def get_etag(self) -> str:
        raise KeyError


class AddressBook(Members, carddav.Addressbook):
    def __init__(self, contacts: list[ContactDetail]) -> None:
        self.name = cards.BOOK
        self.resources = {f"{row.id}.vcf": Card(row) for row in contacts}

    def get_supported_address_data_types(self):
        return [("text/vcard", "3.0")]


class Collection(Members, caldav.Calendar):
    def __init__(
        self, name: str, events: list[Event | ItemDetail | External], *, omit_notes: bool = False
    ) -> None:
        self.name = name
        self.resources = {
            (event.name if isinstance(event, External) else f"{event.id}.ics"): CalendarObject(
                event, omit_notes=omit_notes
            )
            for event in events
        }
        if len(self.resources) != len(events) or len(
            {o.uid for o in self.resources.values()}
        ) != len(events):
            raise ValueError("Duplicate calendar object identity")

    def get_supported_calendar_components(self):
        return ["VEVENT"]


class Backend(webdav.Backend):
    def __init__(self, collections: list[Collection | AddressBook], mount: Mount) -> None:
        self.mount = mount
        self.collections = collections
        self.home = Home(collections)

    @property
    def collection(self) -> Collection | AddressBook:
        [only] = self.collections
        return only

    def get_resource(self, relpath: str) -> webdav.Resource | None:
        if relpath == self.mount.home:
            return self.home
        if relpath == self.mount.principal:
            return Principal(self.mount)
        for collection in self.collections:
            root = self.mount.collection(collection.name)
            if relpath == root:
                return collection
            if relpath.startswith(root):
                return collection.resources.get(relpath[len(root) :])
        return None

    def get_resources(self, relpaths):
        # Multiget is restricted to object members, never discovery endpoints.
        for path in relpaths:
            value = self.get_resource(path)
            yield path, value if isinstance(value, Object) else None


class Reader(Backend):
    def __init__(
        self, calendar: str, events: list[Event | ItemDetail | External], *, mount: Mount = Mount()
    ) -> None:
        super().__init__([Collection(calendar, events)], mount)
