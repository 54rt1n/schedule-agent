"""Public event/task contracts, independent of storage representation and transport."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, StrictBool, model_validator

from schedule_core.agenda_contracts import AgendaRequest
from schedule_core.contracts import CalendarDate, Contract, EventDetail, EventProperties
from schedule_core.participation import Address, Attendee, Participation


class EventFields(Contract):
    properties: EventProperties | None = None
    description: str | None = None
    title: str = Field(min_length=1)
    time_zone: str | None = None
    location: str | None = None
    notes: str | None = None
    calendar_id: str = "primary"
    rrule: str | None = None


class ContactReference(Contract):
    contact: str = Field(min_length=1, description="Exact contact name or email in this profile")
    attendee: Attendee | None = None


ParticipantInput = Participation | ContactReference


def event_keys(values: dict) -> dict:
    result = dict(values)
    for name in ("start", "end"):
        if name in result:
            if name + "_time" in result:
                raise ValueError(f"Duplicate {name}")
            result[name + "_time"] = result.pop(name)
    if "excluded_dates" in result:
        if "date_exclusions" in result:
            raise ValueError("Duplicate exclusions")
        result["date_exclusions"] = result.pop("excluded_dates")
    return result


class EventInput(EventFields):
    all_day: StrictBool = False
    anniversary: StrictBool = False
    repeat: str | None = None
    date_exclusions: tuple[date, ...] = ()
    rdates: tuple[datetime, ...] | None = None
    start_time: CalendarDate
    end_time: CalendarDate | None = None
    participants: tuple[ParticipantInput, ...] = ()
    organizer: Address | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, values):
        if not isinstance(values, dict):
            return values
        values = event_keys(values)
        kind = values.pop("kind", None)
        if kind is None:
            return values
        if kind not in {"timed", "point", "all_day", "anniversary"}:
            raise ValueError("Unknown event kind")
        for key, expected in [
            ("all_day", kind in {"all_day", "anniversary"}),
            ("anniversary", kind == "anniversary"),
        ]:
            if values.setdefault(key, expected) is not expected:
                raise ValueError("Inconsistent event flags")
        if kind in {"point", "timed"} and (values.get("end_time") is None) != (kind == "point"):
            raise ValueError("Inconsistent event end")
        return values


class CreateEvent(Contract):
    event: EventInput


class EventPatch(Contract):
    all_day: StrictBool | None = None
    anniversary: StrictBool | None = None
    date_exclusions: tuple[date, ...] | None = None
    rdates: tuple[datetime, ...] | None = None
    excluded_dates: tuple[date, ...] | None = None
    properties: EventProperties | None = None
    title: str | None = None
    time_zone: str | None = None
    location: str | None = None
    notes: str | None = None
    calendar_id: str | None = None
    rrule: str | None = None
    repeat: str | None = None
    start_time: CalendarDate | None = None
    end_time: CalendarDate | None = None
    start: CalendarDate | None = None
    end: CalendarDate | None = None
    description: str | None = None
    participants: tuple[ParticipantInput, ...] | None = None
    organizer: Address | None = None


class ResourceId(Contract):
    id: UUID


class DeleteEvent(ResourceId):
    scope: Literal["series", "occurrence", "future"] = "series"
    occurrence: datetime | None = None

    @model_validator(mode="after")
    def coherent_scope(self):
        if self.scope == "series" and self.occurrence is not None:
            raise ValueError("An occurrence requires explicit occurrence or future scope")
        if self.scope != "series" and self.occurrence is None:
            raise ValueError("Occurrence/future scope requires an occurrence timestamp")
        return self


class UpdateEvent(DeleteEvent):
    patch: EventPatch


class EventRecord(EventDetail):
    kind: Literal["timed", "point", "all_day", "anniversary"]
    start: CalendarDate | None = None
    end: CalendarDate | None = None
    occurrence_start: datetime | None = None

    @model_validator(mode="after")
    def check_projection(self):
        if self.kind != self.event_kind:
            raise ValueError("Inconsistent event kind")
        return self


class EventResult(Contract):
    success: Literal[True] = True
    schema_version: Literal[1] = 1
    event_id: UUID
    event: EventRecord | None = None


class TaskCreate(Contract):
    title: str = Field(min_length=1)
    start: CalendarDate | None = None
    deadline: CalendarDate | None = None
    time_zone: str | None = None
    repeat: str | None = None
    state: Literal["TODO", "BLOCKED"] = "TODO"
    location: str | None = None
    notes: str | None = None
    calendar_id: str = "primary"


class TaskPatch(Contract):
    title: str | None = None
    start: CalendarDate | None = None
    deadline: CalendarDate | None = None
    time_zone: str | None = None
    repeat: str | None = None
    state: Literal["TODO", "BLOCKED", "CANCELLED"] | None = None
    location: str | None = None
    notes: str | None = None
    calendar_id: str | None = None


class TaskUpdate(ResourceId):
    patch: TaskPatch


class TaskComplete(ResourceId):
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def offset_required(self):
        if self.completed_at is not None and self.completed_at.tzinfo is None:
            raise ValueError("completed_at must include an offset")
        return self


class TaskRecord(Contract):
    id: UUID
    kind: Literal["task"] = "task"
    title: str
    start: CalendarDate | None = None
    deadline: CalendarDate | None = None
    end: CalendarDate | None = None
    time_zone: str
    repeat: str | None = None
    rrule: str | None = None
    state: Literal["TODO", "DONE", "BLOCKED", "CANCELLED"]
    location: str | None = None
    notes: str | None = None
    calendar_id: str
    completed_at: datetime | None = None
    occurrence_start: datetime | None = None


class TaskResult(Contract):
    success: Literal[True] = True
    schema_version: Literal[1] = 1
    task_id: UUID
    task: TaskRecord | None = None


class ScheduleQuery(AgendaRequest):
    view: Literal["definitions", "occurrences"] = "definitions"
    resource: Literal["events", "tasks"] | None = None
    id: UUID | None = None
    occurrence: datetime | None = None
    kind: Literal["timed", "point", "all_day", "anniversary"] | None = None
    state: Literal["TODO", "DONE", "BLOCKED", "CANCELLED"] | None = None
    scheduled: date | None = None
    due_before: date | None = None
    participant: str | None = None
    location: str | None = None

    @model_validator(mode="after")
    def coherent_filters(self):
        if self.occurrence is not None:
            if self.id is None or self.resource != "events" or self.view != "occurrences":
                raise ValueError("An occurrence lookup requires an event ID and occurrence view")
            if self.occurrence.tzinfo is None:
                raise ValueError("occurrence must include an offset")
            if any((self.start, self.end, self.date, self.today, self.week)):
                raise ValueError("Choose an occurrence identity or a date window")
        if self.view == "definitions" and any(
            (self.start, self.end, self.date, self.today, self.week)
        ):
            raise ValueError(
                "Date windows require view=occurrences; task filters use scheduled/due_before"
            )
        if self.resource == "events" and any((self.state, self.scheduled, self.due_before)):
            raise ValueError("Task filters require tasks or a mixed schedule query")
        if self.resource == "tasks" and (self.kind or self.participant):
            raise ValueError("Event filters require events or a mixed schedule query")
        return self


class ScheduleResult(Contract):
    success: Literal[True] = True
    schema_version: Literal[1] = 1
    count: int
    events: list[EventRecord] = Field(default_factory=list)
    tasks: list[TaskRecord] = Field(default_factory=list)
