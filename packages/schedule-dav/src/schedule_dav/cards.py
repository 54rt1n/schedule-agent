"""Only explicit contact IDs and public fields enter the read-only address book."""

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import vobject
from schedule_core.contracts import ContactDetail
from schedule_core.db.models import Contact
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import defer

from .binding import initial_snapshot, profile_engine, validate_profile, verify_database

BOOK = "contacts"
MEMBER = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\.vcf"
TYPES = {
    "home": "HOME",
    "work": "WORK",
    "mobile": "CELL",
    "cell": "CELL",
    "fax": "FAX",
    "pager": "PAGER",
    "voice": "VOICE",
}


def safe(value: str) -> str:
    if re.search(r"[\x00-\x1f\x7f\ufffe\uffff]", value):
        raise ValueError("Unsafe card field")
    return value


def encode(contact: ContactDetail) -> bytes:
    card = vobject.vCard()
    card.add("uid").value = str(contact.id)
    card.add("fn").value = safe(contact.name)
    # Core has one display name; don't invent a first/last split.
    card.add("n").value = vobject.vcard.Name()
    index = 0
    for kind, values in [("email", contact.emails), ("tel", contact.phones)]:
        for entry in values:
            index += 1
            prop = card.add(kind)
            prop.value = safe(entry.value)
            types = ["INTERNET"] if kind == "email" else []
            if entry.label is not None:
                label = card.add("x-ablabel")
                label.group = prop.group = f"item{index}"
                label.value = safe(entry.label)
                token = TYPES.get(entry.label.casefold())
                if token and (kind == "tel" or token in {"HOME", "WORK"}):
                    types.append(token)
            if entry.preferred:
                types.append("PREF")
            if types:
                prop.type_paramlist = types
    return card.serialize().encode("utf-8")


@dataclass(frozen=True)
class BookBinding:
    database: Path
    identity: str
    selected: frozenset[UUID]
    engine: AsyncEngine

    @classmethod
    async def open(cls, data: Path, identity: str, ids: list[str]) -> "BookBinding":
        selected = frozenset(UUID(value) for value in ids)
        if not selected or len(selected) != len(ids) or {str(uid) for uid in selected} != set(ids):
            raise ValueError("Expected distinct canonical contact IDs")
        try:
            await asyncio.to_thread(validate_profile, data, identity)
        except (ValueError, OSError):
            raise ValueError("Invalid profile binding") from None
        db = data / "schedule-agent.db"
        binding = cls(db, identity, selected, profile_engine(db))
        try:
            async with initial_snapshot(binding.engine) as session:
                await binding.load(session)
        except (SQLAlchemyError, OSError, ValueError):
            await binding.engine.dispose()
            raise ValueError("Invalid address book or schema") from None
        return binding

    async def snapshot(self, name: str | None = None) -> list[ContactDetail]:
        async with AsyncSession(self.engine) as session:
            await session.execute(text("BEGIN"))
            return await self.load(session, name)

    async def load(self, session: AsyncSession, name: str | None = None) -> list[ContactDetail]:
        await verify_database(session, self.database, self.identity)
        ids = self.selected
        if name is not None:
            if not re.fullmatch(MEMBER, name):
                return []
            ids = ids.intersection({UUID(name[:-4])})
        # Exclude private notes in SQL; never load an unselected row or MyOrg.
        statement = (
            select(Contact)
            .options(defer(Contact.notes, raiseload=True))
            .where(Contact.id.in_(ids))
            .order_by(Contact.id)
        )
        return [
            ContactDetail(id=row.id, name=row.name, emails=row.emails, phones=row.phones)
            for row in await session.scalars(statement)
        ]
