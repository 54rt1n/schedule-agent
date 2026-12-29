"""Optional calendar resource identities, shared by all SQLite profile readers."""

from sqlalchemy import Column, MetaData, String, Table
from sqlalchemy.dialects.sqlite import dialect
from sqlalchemy.schema import CreateTable


def dav_columns() -> dict[str, tuple[Column, ...]]:
    return {
        "dav_collection": (Column("calendar", String, primary_key=True),),
        "dav_identity": (
            Column("event_id", String, primary_key=True),
            Column("name", String, nullable=False, unique=True),
            Column("uid", String, nullable=False, unique=True),
        ),
    }


TRIGGERS = {
    **{
        f"dav_source_{action.lower()}": f"BEFORE {action} ON schedule_source_identity "
        "WHEN EXISTS (SELECT 1 FROM dav_identity WHERE event_id=NEW.record_id) "
        "BEGIN SELECT RAISE(ABORT,'External identity is pinned'); END"
        for action in ("INSERT", "UPDATE")
    },
    "dav_cleanup": "AFTER DELETE ON event BEGIN DELETE FROM dav_identity WHERE event_id=OLD.id; END",
    "dav_stationary": "BEFORE UPDATE OF calendar_id ON event WHEN NEW.calendar_id != OLD.calendar_id AND EXISTS (SELECT 1 FROM dav_identity WHERE event_id=OLD.id) BEGIN SELECT RAISE(ABORT,'External calendar identity is pinned'); END",
}

DAV_SCHEMA = {
    ("table", name): str(
        CreateTable(Table(name, MetaData(), *columns)).compile(dialect=dialect())
    ).strip()
    for name, columns in dav_columns().items()
} | {("trigger", name): f"CREATE TRIGGER {name} {body}" for name, body in TRIGGERS.items()}
