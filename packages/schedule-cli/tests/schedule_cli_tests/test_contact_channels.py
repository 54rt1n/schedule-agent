# ruff: noqa: INP001 -- follow existing CLI test discovery.
"""Exercise a single contact across SQLite, CLI, file and real MCP boundaries."""

import asyncio
import json
import sqlite3
import sys
from pathlib import Path


import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from schedule_core.core.settings import Settings
from schedule_core.db.dao import ContactCreate, ContactQuery, ContactRead, ContactUpdate
from schedule_core.db.service import DatabaseService
from schedule_core.db.strategies.contact_create import CreateContactStrategy
from schedule_core.db.strategies.contact_find import FindContactsStrategy
from schedule_core.db.strategies.contact_update import UpdateContactStrategy
from test_application_surface import cli
from test_offline import diagnostic, refused

PERSON = {
    "name": "Alex",
    "notes": "Private, café\nline",
    "emails": [
        {"value": "second@example.org", "label": "family"},
        {"value": "first@example.org", "label": "work", "preferred": True},
    ],
    "phones": [{"value": "+1 555", "label": "cell"}, {"value": "555-0199", "label": "desk"}],
}


def fetch(data, key):
    return cli(data, "contacts", "get", key)["contact"]


def test_partial_v1_not_a_preview_candidate(tmp_path):
    data = tmp_path / "partial"
    data.mkdir()
    with sqlite3.connect(data / "schedule-agent.db") as conn:
        conn.executescript("""PRAGMA user_version=1;
        CREATE TABLE contact (id CHAR(32) PRIMARY KEY NOT NULL, name VARCHAR NOT NULL,
        email VARCHAR, phone VARCHAR, notes VARCHAR, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL);
        CREATE UNIQUE INDEX ix_contact_email ON contact(email);""")
    conn.close()
    refused(data, "incompatible", "missing Core table", version=1)


def test_current_channel_backups(tmp_path):
    data = tmp_path / "current"
    cli(data, "init")
    original = cli(data, "contacts", "create", "--name", "Alex", "--email", "old@example.org", "--phone", "0123", "--notes", "Private")["contact"]
    uid = original["id"]
    before = tmp_path / "before"
    cli(data, "backup", "create", str(before))
    row = fetch(data, str(uid))
    assert diagnostic(data, "doctor", ok=True)["schema_version"] == 5
    assert row["id"] == str(uid)
    assert row["notes"] == "Private"
    assert row == original
    assert row["emails"] == [{"value": "old@example.org", "label": None, "preferred": True}]
    assert row["phones"][0]["value"] == "0123"
    cli(data, "contacts", "update", str(uid), "--data", json.dumps(PERSON))
    changed = cli(
        data, "contacts", "update", str(uid), "--phone", "999", "--email", "new@example.org"
    )["contact"]
    assert changed["emails"][0] == {"value": "new@example.org", "label": "work", "preferred": True}
    assert changed["phones"][1]["value"] == "555-0199"
    assert changed["phones"][0]["label"] == "cell"
    assert changed["emails"][1]["value"] == "second@example.org"
    assert changed["notes"] == PERSON["notes"]
    backup = tmp_path / "after"
    cli(data, "backup", "create", str(backup))
    for source, expected in [(before, row), (backup, changed)]:
        report = cli(data, "backup", "inspect", str(source))
        assert report["integrity"] == "ok"
        assert report["schema_version"] == 5
        dest = tmp_path / f"restored-{source.name}"
        cli(dest, "backup", "restore", str(source), "--apply")
        assert fetch(dest, str(uid)) == expected


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_files(tmp_path, fmt):
    data = tmp_path / "a"
    dest = tmp_path / "b"
    for path in (data, dest):
        cli(path, "init")
    original = cli(data, "contacts", "create", "--data", json.dumps(PERSON))["contact"]
    key = original["id"]
    file = tmp_path / f"people.{fmt}"
    cli(data, "contacts", "export", "--format", fmt, "--output", str(file))
    args = ("contacts", "import", str(file), "--format", fmt)
    assert cli(dest, *args)["contacts"][0]["emails"] == original["emails"]
    assert cli(dest, "contacts", "list")["count"] == 0
    cli(dest, *args, "--apply")
    actual = fetch(dest, key)
    for field in ("id", "name", "notes", "email", "phone", "emails", "phones"):
        assert actual[field] == original[field]
    file.write_text(
        json.dumps([{"id": key, "name": "New"}]) if fmt == "json" else f"id,name\n{key},New\n"
    )
    cli(dest, *args, "--apply")
    renamed = fetch(dest, key)
    assert renamed["name"] == "New"
    for field in ("notes", "emails", "phones"):
        assert renamed[field] == actual[field]
    file.write_text(
        json.dumps([{"id": key, "name": "New", "email": "edited@example.org"}])
        if fmt == "json"
        else f"id,name,email\n{key},New,edited@example.org\n"
    )
    cli(dest, *args, "--apply")
    edited = fetch(dest, key)
    assert edited["email"] == "edited@example.org"
    assert edited["emails"][0]["label"] == "work"
    assert edited["emails"][1] == actual["emails"][1]
    assert edited["phones"] == actual["phones"]
    assert edited["notes"] == actual["notes"]


def test_no_merge(tmp_path):
    cli(tmp_path, "init")

    def add(fields, ok=True):
        return cli(tmp_path, "contacts", "create", "--data", json.dumps(fields), ok=ok)

    row = add(PERSON)["contact"]
    key = row["id"]
    assert row["email"] == "first@example.org"
    assert row["phone"] == "+1 555"
    assert cli(tmp_path, "contacts", "list", "--email", "SECOND@")["contacts"] == [row]
    assert cli(tmp_path, "contacts", "list", "--email", "family")["count"] == 0
    for fields in [
        {"email": "second@example.org"},
        {"emails": [{"value": "a@example.org"}, {"value": "first@example.org"}]},
    ]:
        assert add({"name": "Other", **fields}, False)["problem"]["code"] == "duplicate"
    for fields in [
        {"email": "wrong@example.org", "emails": PERSON["emails"]},
        {"phones": [{"value": "x", "preferred": True}, {"value": "y", "preferred": True}]},
        {"emails": [{"value": "x@example.org"}] * 2},
    ]:
        add({"name": "Invalid", **fields}, False)
    file = tmp_path / "batch.json"
    for rows in [
        [{"id": key, "name": "Wrong"}, {"name": "Other", "email": "second@example.org"}],
        [{"id": key, "name": "A"}, {"id": key, "name": "B"}],
    ]:
        file.write_text(json.dumps(rows))
        cli(tmp_path, "contacts", "import", str(file), "--format", "json", "--apply", ok=False)
        assert cli(tmp_path, "contacts", "list")["contacts"] == [row]
    other = add({"name": "Alex", "phone": "+1 555"})["contact_id"]
    assert other != key
    # Exercise the database guard independently of Core's preflight.
    with sqlite3.connect(tmp_path / "schedule-agent.db") as conn:
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate contact email"):
            conn.execute("UPDATE contact SET email='second@example.org' WHERE email IS NULL")
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate contact email"):
            conn.execute(
                "UPDATE contact SET other_emails=? WHERE email IS NULL",
                (json.dumps([{"value": "first@example.org"}]),),
            )
    assert fetch(tmp_path, other)["emails"] == []
    bad = cli(tmp_path, "contacts", "update", key, "--email", "second@example.org", ok=False)
    assert bad["problem"]["code"] == "validation"
    assert fetch(tmp_path, key) == row
    changed = cli(tmp_path, "contacts", "update", key, "--clear", "email")["contact"]
    assert changed["email"] == "second@example.org"
    assert changed["emails"][0]["preferred"]
    assert cli(tmp_path, "contacts", "update", key, "--emails", "[]")["contact"]["email"] is None
    add({"name": "Free", "email": "second@example.org"})


@pytest.mark.asyncio
async def test_core_strategies(tmp_path: Path):
    db = DatabaseService.from_settings(
        Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///" + str(tmp_path / "schedule-agent.db"),
        )
    )
    try:
        await db.initialize()
        created = await CreateContactStrategy(db).execute(data=ContactCreate(**PERSON))
        [found] = await FindContactsStrategy(db).execute(
            data=ContactQuery(email="second@example.org")
        )
        assert found.id == created.id
        changed = await UpdateContactStrategy(db).execute(
            data=(found.id, ContactUpdate(phone="changed"))
        )
        detail = ContactRead.model_validate(changed)
        assert detail.phones[1].label == "desk"
        assert detail.phone == "changed"
        assert detail.emails[1].value == "second@example.org"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_mcp(tmp_path: Path):
    cli(tmp_path, "init")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-I", str(Path(__file__).with_name("contact_worker.py")), str(tmp_path)],
        cwd=tmp_path,
    )
    async with asyncio.timeout(45):
        with (tmp_path / "stderr").open("w") as log:
            async with (
                stdio_client(params, errlog=log) as streams,
                ClientSession(*streams) as client,
            ):
                await client.initialize()
                tools = {t.name: t for t in (await client.list_tools()).tools}
                assert "emails" in tools["create_contact"].input_schema["properties"]

                async def call(tool, **args):
                    result = await client.call_tool(tool, args)
                    assert not result.is_error, result
                    return json.loads(result.content[0].text)

                legacy = await call("create_contact", name="Legacy", email="legacy@example.org")
                assert legacy["contact"]["emails"][0]["value"] == "legacy@example.org", legacy
                created = (await call("create_contact", **PERSON))["contact"]
                key = created["id"]
                cli(tmp_path, "contacts", "update", key, "--name", "Renamed")
                [hit] = (await call("query_contacts", email="SECOND@"))["contacts"]
                assert hit["id"] == key
                assert hit["name"] == "Renamed"
                await call("update_contact", id=key, patch={"phone": "777"})
                final = fetch(tmp_path, key)
                assert final["emails"] == created["emails"]
                assert final["phone"] == "777"
                assert final["phones"][1] == created["phones"][1]
                assert final["notes"] == PERSON["notes"]
                result = await call(
                    "update_contact",
                    id=key,
                    patch={
                        "emails": [
                            {"value": "first@example.org", "label": "work"},
                            {"value": "second@example.org", "preferred": True, "label": "family"},
                        ]
                    },
                )
                assert result["contact"]["email"] == "second@example.org"
                assert result["contact"]["emails"][1]["label"] == "work"
                assert fetch(tmp_path, key)["phones"] == final["phones"]
