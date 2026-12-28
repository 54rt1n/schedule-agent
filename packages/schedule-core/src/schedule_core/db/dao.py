# sa/db/dao.py
# Copyright (C) 2025 Martin Bukowski

"""Data Access Objects (DAOs) for database operations."""

import uuid
from datetime import datetime
from typing import Union

from pydantic import BaseModel, EmailStr, Field
from schedule_core.contracts import (
    ContactCreateRequest,
    ContactDetail,
    ContactPatchRequest,
    Contract,
    EventCreateRequest,
    EventPatchRequest,
)
from schedule_core.db.models import Event, EventBase, ModifiedInstance
from sqlmodel import SQLModel


class EventGetById(BaseModel):
    """Parameters for getting an event by its ID."""

    id: uuid.UUID


class EventQuery(BaseModel):
    """Parameters for querying events, often derived from NLP."""

    start_time: datetime | None = Field(None, description="Start time for the query range.")
    end_time: datetime | None = Field(None, description="End time for the query range.")
    title_contains: str | None = Field(None, description="Substring to search for in event titles.")
    # TODO: Add participants, location, etc. if needed for querying


# Model for reading event data via API
class EventRead(EventBase):
    id: uuid.UUID
    created_at: datetime
    updated_at: datetime
    # TODO: Add participant info if needed


# Model for creating events via API
EventCreate = EventCreateRequest


# Model for updating events via API (all fields optional)
class EventUpdate(EventPatchRequest):
    id: uuid.UUID


# Model for deleting events via API (structured delete)
class EventDelete(Contract):
    id: uuid.UUID


EventResponse = Union[Event, ModifiedInstance]


class GetA2ATaskById(BaseModel):
    """Parameters for getting an A2A task by its ID."""

    id: str  # Changed from UUID to str


class TimeRange(BaseModel):
    """Parameters for a time range."""

    start_time: datetime
    end_time: datetime


class A2ATaskCreate(BaseModel):
    """Parameters for creating an initial A2A task record in the database.

    Contains fields corresponding to the A2ATask model, ready for persistence.
    """

    id: str
    session_id: str | None = None
    state: str  # Initial state enum value
    status_message_json: str | None = None  # JSON string of initial TaskStatus.message
    status_timestamp: datetime | None = None  # Timestamp of initial TaskStatus
    artifacts_json: str | None = None  # JSON string of initial Task.artifacts (likely '[]' or null)
    history_json: str | None = (
        None  # JSON string of initial Task.history (e.g., '[initial_message]')
    )
    metadata_json: str | None = None  # JSON string of initial Task.metadata


class UpdateA2ATaskStatus(BaseModel):
    """Parameters for updating the status and potentially history of an A2A task.

    The Task Manager determines if history needs updating based on the status change.
    """

    id: str
    new_state: str  # The new state value (e.g., "working", "completed")
    new_status_message_json: str | None = None  # JSON string of the new TaskStatus.message
    new_status_timestamp: datetime | None = None  # Timestamp of the new TaskStatus
    new_history_json: str | None = None


# --- Contact DAOs --- #


class ContactGetById(BaseModel):
    """DAO containing the ID of the contact to retrieve."""

    id: uuid.UUID


# Keep the legacy strategy names, not a second set of contact field definitions.
ContactCreate = ContactCreateRequest
ContactRead = ContactDetail
ContactUpdate = ContactPatchRequest


class ContactQuery(BaseModel):
    """DAO for querying contacts."""

    email_contains: str | None = None
    name_contains: str | None = None
    email: EmailStr | None = None


class ContactDelete(SQLModel):
    """DAO containing the ID of the contact to delete."""

    id: uuid.UUID
