"""SQLite schema recognition. Not permission to write.

Call inspect_schema only on quiescent files. Immutable reads avoid WAL/SHM creation but cannot
see uncheckpointed pages. Refuse journals rather than report a stale main file.
"""

import sqlite3
import stat
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import Connection
from sqlalchemy.dialects.sqlite import dialect
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.sql.compiler import DDLCompiler

from .db.contact_schema import email_guards
from .db.dav_schema import DAV_SCHEMA
from .db.models import A2ATask, Contact, Event, ExcludedDate, ModifiedInstance, Participant
from .items import CalendarRecord, ItemRecord, SourceIdentity, SourceRecord
from .storage import SCHEMA_VERSION

State = Literal["absent", "empty", "unversioned", "current", "newer", "incompatible", "unknown"]

_TABLES = {
    model.__tablename__: model.__table__
    for model in (
        A2ATask,
        Contact,
        Event,
        ExcludedDate,
        ModifiedInstance,
        Participant,
        CalendarRecord,
        ItemRecord,
        SourceIdentity,
        SourceRecord,
    )
}
Objects = dict[tuple[str, str], str]
Execute = Callable[..., Any]


@dataclass(frozen=True)
class Inspection:
    state: State
    version: int | None = None
    reason: str = ""
    integrity: Literal["ok", "failed", "not checked"] = "not checked"
    tables: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return self.state == "current"


def _guards(objects: Objects, version: int) -> Inspection | None:
    for name, ddl in email_guards().items():
        sql = objects.pop(("trigger", name), None)
        if not sql:
            return Inspection("incompatible", version, "missing contact guard")
        # sqlite_schema omits IF NOT EXISTS and outer whitespace. Keep the body exact.
        if sql != ddl.strip().replace("CREATE TRIGGER IF NOT EXISTS ", "CREATE TRIGGER ", 1):
            return Inspection("unknown", version, "unrecognized contact guard")
    return None


def require_current(
    connection: Connection, *, extension: Mapping[tuple[str, str], str] | None = DAV_SCHEMA
) -> None:
    """Metadata only, on the caller's actual SQLite transaction (including run_sync)."""
    report = transaction_schema(connection, extension=extension)
    if not report.ready:
        raise ValueError(f"Invalid snapshot schema: {report.state}: {report.reason}")


def transaction_schema(
    connection: Connection, *, extension: Mapping[tuple[str, str], str] | None = DAV_SCHEMA
) -> Inspection:
    driver = connection.connection.driver_connection
    if connection.dialect.name != "sqlite" or driver is None or not driver.in_transaction:
        raise ValueError("Explicit SQLite transaction required")
    if connection.exec_driver_sql(
        "SELECT 1 FROM temp.sqlite_schema WHERE type IN ('table','view') LIMIT 1"
    ).first():
        raise ValueError("Unexpected temporary schema")
    return _classify(connection.exec_driver_sql, extension)


def _inspect(db: sqlite3.Connection) -> Inspection:
    report = _classify(db.execute)
    if report.state in {"unknown", "newer"}:
        return report
    if db.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
        return Inspection(
            "incompatible", report.version, "integrity check failed", integrity="failed"
        )
    if db.execute("PRAGMA foreign_key_check").fetchone():
        report = Inspection("incompatible", report.version, "foreign key violation")
    tables = tuple(
        row[0]
        for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")
    )
    return replace(report, integrity="ok", tables=tables)


def _classify(
    execute: Execute, extension: Mapping[tuple[str, str], str] | None = DAV_SCHEMA
) -> Inspection:
    version = execute("PRAGMA main.user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        return Inspection("newer", version)
    objects = {
        (kind, name): sql
        for kind, name, sql in execute(
            "SELECT type,name,sql FROM main.sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
        )
    }
    if not objects and version == 0:
        return Inspection("empty", 0)
    tables = {
        name
        for kind, name in objects
        if kind == "table" and not (extension and (kind, name) in extension)
    }
    if version < 0 or tables - _TABLES.keys() or not tables.intersection(_TABLES):
        return Inspection("unknown", version, "unrecognized lineage")
    if _TABLES.keys() - tables:
        return Inspection("incompatible", version, "missing Core table")
    if any("CHECK" in objects["table", name].upper() for name in tables):
        return Inspection("unknown", version, "unrecognized table constraints")

    if not version:
        return Inspection("unversioned", 0, "missing schema stamp")
    if version != SCHEMA_VERSION:
        return Inspection("incompatible", version, "expected current schema")
    mismatch = _tables(execute, objects, version)
    if not mismatch:
        mismatch = _guards(objects, version)
    if mismatch:
        return mismatch
    if objects and objects != extension:
        return Inspection("unknown", version, "additional schema objects")

    return Inspection("current", version)


def _tables(execute: Execute, objects: Objects, version: int) -> Inspection | None:
    sqlite = dialect()
    for name, table in _TABLES.items():
        compiler = DDLCompiler(sqlite, CreateTable(table))
        objects.pop(("table", name))
        columns = {
            r[1]: r[2:] for r in execute("SELECT * FROM pragma_table_xinfo(?,'main')", (name,))
        }
        required = {
            c.name: (
                c.type.compile(dialect=sqlite),
                int(not c.nullable),
                compiler.get_column_default_string(c),
                int(c.primary_key),
                0,
            )
            for c in table.columns
        }
        if any(columns.get(k) != spec for k, spec in required.items()):
            return Inspection("incompatible", version, f"{name}: missing or incompatible column")
        if columns.keys() - required.keys():
            return Inspection("unknown", version, f"{name}: additional columns")
        links = execute("SELECT * FROM pragma_foreign_key_list(?,'main')", (name,)).fetchall()
        if any(r[4] is None for r in links):
            return Inspection("unknown", version, f"{name}: implicit foreign key target")
        refs = {(r[3], r[2] + "." + r[4], r[5], r[6]) for r in links}
        if refs != {
            (fk.parent.name, fk.target_fullname, "NO ACTION", "NO ACTION")
            for fk in table.foreign_keys
        }:
            return Inspection("incompatible", version, f"{name}: foreign key mismatch")
        for index in table.indexes:
            sql = objects.pop(("index", index.name), None)
            if not sql or (index.unique and not sql.startswith("CREATE UNIQUE INDEX ")):
                return Inspection("incompatible", version, f"{name}: missing required index")
            if sql != str(CreateIndex(index).compile(dialect=sqlite)):
                return Inspection("unknown", version, f"{name}: unfamiliar index")
    return None


def _pending(path: Path) -> bool:
    for suffix in ("-wal", "-journal"):
        try:
            info = path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size:
            return True
    return False


def inspect_schema(path: Path) -> Inspection:
    """Inspect an explicit offline file without opening an engine or creating files."""
    path = path.absolute()
    try:
        if path.resolve() != path:
            return Inspection("unknown", reason="indirect database path")
        if _pending(path):
            return Inspection(
                "unknown",
                reason="WAL or rollback journal present; retry offline after a clean shutdown",
            )
        try:
            before = path.stat()
        except FileNotFoundError:
            return Inspection("absent")
        if not stat.S_ISREG(before.st_mode):
            return Inspection("unknown", reason="not a regular file")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            result = _inspect(db)
        after = path.stat()
        if (
            _pending(path)
            or before.st_ino != after.st_ino
            or before.st_dev != after.st_dev
            or before.st_ctime_ns != after.st_ctime_ns
        ):
            return Inspection("unknown", reason="file changed during inspection")
        return result
    except (sqlite3.Error, OSError, RuntimeError):
        return Inspection("unknown", reason="cannot inspect safely")
