"""Offline CLI policy. Never authorize a write from this result."""

from pathlib import Path
from typing import Any

from schedule_core.contracts import CalendarConfig, CommandError, FailureResult, FieldIssue
from schedule_core.readiness import Inspection, inspect_schema
from schedule_core.storage import SCHEMA_VERSION


def _refusal(report: Inspection, path: Path) -> dict[str, Any]:
    facts = {
        "readiness": report.state,
        "integrity": report.integrity,
        "target_version": str(SCHEMA_VERSION),
    }
    if report.version is not None:
        facts["schema_version"] = str(report.version)
    message = {
        "absent": f"Calendar is not initialized: {path.parent}",
        "empty": "Empty database; calendar is not initialized",

        "newer": "Database schema is newer than this CLI",
        "unversioned": "Database is unversioned; use a fresh profile",
    }.get(report.state, f"Database readiness: {report.state}")
    if report.reason:
        message += f": {report.reason}"
    message += f" (SQLite integrity: {report.integrity})"
    problem = CommandError(
        code="validation",
        message=message,
        issues=[FieldIssue(path=k, message=v) for k, v in facts.items()],
    )
    return FailureResult(error=message, problem=problem).model_dump(mode="json")


def offline_report(path: Path, config: CalendarConfig, *, preview: bool) -> dict[str, Any]:
    report = inspect_schema(path)
    if not report.ready:
        return _refusal(report, path)
    result: dict[str, Any] = {
        "success": True,
        "schema_version": report.version,
        "target_version": SCHEMA_VERSION,
        "integrity": report.integrity,
        "tables": list(report.tables),
    }
    if preview:
        result["preview"] = True
    else:
        result.update(
            data_dir=str(path.parent),
            database=str(path),
            timezone=config.default_timezone,
            config=config.model_dump(),
        )
    return result
