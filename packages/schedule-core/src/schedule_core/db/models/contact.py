# sa/db/models/contact.py
# Copyright (C) 2025 Martin Bukowski

"""Models for the Contact table."""

import uuid
from datetime import datetime, UTC

from sqlalchemy import JSON, Column, Connection, Table, event
from sqlmodel import Field, SQLModel

from schedule_core.db.contact_schema import guard_emails


# Define the default factory for created_at using naive UTC timestamp
# Consistent with Alembic's handling of server_default
def default_created_at():
    return datetime.now(UTC).replace(tzinfo=None)

# Define the default factory for updated_at using naive UTC timestamp
def default_updated_at():
     return datetime.now(UTC).replace(tzinfo=None)


class Contact(SQLModel, table=True):
    """Represents a contact entry."""

    id: uuid.UUID | None = Field(
        default_factory=uuid.uuid4,
        primary_key=True,
        index=True,
        nullable=False,
    )
    name: str = Field(..., index=True, nullable=False)
    email: str | None = Field(default=None, index=True, unique=True)
    phone: str | None = Field(default=None)
    email_label: str | None = None
    phone_label: str | None = None
    other_emails: list[dict] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]")
    )
    other_phones: list[dict] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]")
    )
    notes: str | None = Field(default=None)

    created_at: datetime = Field(
        default_factory=default_created_at,
        nullable=False,
    )
    updated_at: datetime = Field(
        default_factory=default_updated_at,
        nullable=False,
    )

    def channels(self, field: str) -> list[dict]:
        value = getattr(self, field)
        entries = []
        if value is not None:
            entries.append(
                {"value": value, "label": getattr(self, field + "_label"), "preferred": True}
            )
        entries.extend(
            {**entry, "preferred": False} for entry in getattr(self, "other_" + field + "s")
        )
        return entries

    @property
    def emails(self) -> list[dict]:
        return self.channels("email")

    @property
    def phones(self) -> list[dict]:
        return self.channels("phone")


@event.listens_for(Contact.__table__, "after_create")
def _new_contact_table(_table: Table, connection: Connection, **_kw: object) -> None:
    # MCP can create a fresh database via metadata.create_all rather than CLI init.
    # Install guards only on fresh tables; never alter an existing profile.
    if connection.dialect.name == "sqlite":
        guard_emails(connection)
