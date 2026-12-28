# Copyright (C) 2025 Martin Bukowski

"""Return a bounded, timed-event-only Core export as an RPC file artifact."""

import base64
from datetime import timedelta
from typing import Any

from schedule_a2a.dto import Artifact, FileContent, Message, Part, Task
from schedule_a2a.exceptions import InternalError, InvalidParamsError
from schedule_a2a.task_manager import SchedulingTaskManager
from schedule_core.contracts import Contract
from schedule_core.core.exceptions import InvalidInputError
from schedule_core.core.logging_config import get_logger
from schedule_core.db.service import DatabaseService
from schedule_core.event.date_utils import DateUtils
from schedule_core.event.exporters.base import CalendarExporter
from schedule_core.exporting import ExportRequest, export_calendar

logger = get_logger(__name__)


class DateRange(Contract):
    start_date: str | None = None
    end_date: str | None = None


class ExportPayload(DateRange):
    format: str = "ics"
    date_info: DateRange | None = None
    calendar: str | None = None

    def request(self, date_utils: DateUtils) -> ExportRequest:
        kind = self.format.lower()
        if kind not in ("ics", "org"):
            raise InvalidParamsError(f"Unsupported export format requested: {kind}")
        if self.calendar is not None and not self.calendar.strip():
            raise ValueError("Empty calendar")
        if "date_info" in self.model_fields_set and (
            self.date_info is None or {"start_date", "end_date"} & self.model_fields_set
        ):
            raise ValueError("Expected a single date range")
        dates = self.date_info or self
        for value in (dates.start_date, dates.end_date):
            if value is not None and not value.strip():
                raise ValueError("Empty date")
        start, last = date_utils.parse_nlp_date_range(
            dates.start_date, dates.end_date, reject_reversed=True
        )
        # RPC dates include the final UTC day; Core uses a half-open interval.
        return ExportRequest(
            format=kind,
            mode="occurrences",
            calendar=self.calendar,
            start=start,
            end=last + timedelta.resolution,
        )


async def handle_structured_export(
    task_id: str,
    payload: dict[str, Any],
    task_manager: SchedulingTaskManager,
    db_service: DatabaseService,
    exporters: dict[str, CalendarExporter],
    date_utils: DateUtils,
) -> Task:
    try:
        request = ExportPayload.model_validate(payload).request(date_utils)
    except (InvalidInputError, ValueError, OverflowError):
        raise InvalidParamsError("Invalid calendar export selection or date range.") from None

    try:
        async with db_service.get_session() as session:
            result = await export_calendar(session, request, include_items=False)
        name = f"calendar.{request.format}"
        file = FileContent(
            name=name,
            mimeType=exporters[request.format].get_mime_type(),
            bytes=base64.b64encode(result.content.encode()).decode("ascii"),
        )
        artifact = Artifact(name=name, parts=[Part(type="file", file=file)])
    except Exception as error:
        # Storage and rendering failures are not bad date inputs. Never publish a partial file.
        logger.error(f"Calendar export failed: {type(error).__name__}")
        raise InternalError(message="Calendar export failed.") from None

    message = Message(
        role="agent", parts=[Part(type="text", text=f"Calendar exported successfully as {name}.")]
    )
    return await task_manager.complete_task(task_id, message, artifact)
