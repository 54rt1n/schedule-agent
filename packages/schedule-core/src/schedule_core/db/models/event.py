# sa/db/models/event.py
# Copyright (C) 2025 Martin Bukowski

"""Models for the Event."""

from datetime import UTC, date, datetime
from sqlalchemy import JSON, Column, DateTime
from sqlmodel import Field, Relationship, SQLModel
import uuid

NaiveDateTime = Column(DateTime)


class EventBase(SQLModel):
    """Base model for event data (shared properties)."""

    title: str = Field(index=True)
    all_day: bool = False
    start_date: date | None = None
    end_date: date | None = None
    start_time: datetime | None = Field(default=None, index=True)
    end_time: datetime | None = Field(default=None, index=True)
    anniversary: bool = False
    repeat: str | None = None
    date_exclusions: list[str] | None = Field(
        default=None, sa_column=Column(JSON(none_as_null=True))
    )

    @property
    def kind(self) -> str:
        if self.all_day:
            return "anniversary" if self.anniversary else "all_day"
        return "point" if self.end_time is None else "timed"

    time_zone: str = Field(default="UTC")
    location: str | None = Field(default=None)
    notes: str | None = Field(default=None)
    rrule: str | None = Field(default=None, index=True)

    calendar_id: str = Field(default="primary")
    description: str | None = Field(default=None)
    deleted: bool = Field(default=False)


class Event(EventBase, table=True):
    """Database model for Events."""

    id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True, index=True)
    uid: str = Field(default_factory=lambda: str(uuid.uuid4()), unique=True, index=True)
    sequence: int = 0
    dtstamp: datetime = Field(
        default_factory=lambda: datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    )
    organizer: dict | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    properties: dict | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    rdates: list[str] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC).replace(tzinfo=None),
        sa_column=Column(DateTime, nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC).replace(tzinfo=None),
        sa_column=Column(
            DateTime,
            onupdate=lambda: datetime.now(UTC).replace(tzinfo=None),
            nullable=False,
        ),
    )

    # Relationships (define with Relationship helper)
    participants: list["Participant"] = Relationship(
        back_populates="event",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "order_by": "Participant.position",
        },
    )
    excluded_dates: list["ExcludedDate"] = Relationship(
        back_populates="event", sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )
    modified_instances: list["ModifiedInstance"] = Relationship(
        back_populates="event", sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )


class Participant(SQLModel, table=True):
    """Ordered event membership. Contact association is private, attendee is a snapshot."""

    id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
    event_id: uuid.UUID = Field(foreign_key="event.id", index=True, nullable=False)
    position: int
    contact_id: uuid.UUID | None = Field(default=None, foreign_key="contact.id", index=True)
    attendee: dict | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))

    event: Event = Relationship(back_populates="participants")


class ExcludedDate(SQLModel, table=True):
    """Placeholder for ExcludedDate model."""

    id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
    event_id: uuid.UUID = Field(foreign_key="event.id", index=True, nullable=False)
    excluded_date: datetime = Field(sa_column=Column(DateTime, nullable=False))

    event: Event = Relationship(back_populates="excluded_dates")


class ModifiedInstance(SQLModel, table=True):
    """Placeholder for ModifiedInstance model."""

    id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
    event_id: uuid.UUID = Field(foreign_key="event.id", index=True, nullable=False)
    original_date: datetime = Field(sa_column=Column(DateTime, nullable=False))
    start_time: datetime = Field(sa_column=Column(DateTime, nullable=False))
    end_time: datetime = Field(sa_column=Column(DateTime, nullable=False))
    time_zone: str = Field(nullable=False)
    title: str | None = None
    location: str | None = None
    notes: str | None = None
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC).replace(tzinfo=None),
        sa_column=Column(DateTime, nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC).replace(tzinfo=None),
        sa_column=Column(
            DateTime,
            onupdate=lambda: datetime.now(UTC).replace(tzinfo=None),
            nullable=False,
        ),
    )

    event: Event = Relationship(back_populates="modified_instances")
