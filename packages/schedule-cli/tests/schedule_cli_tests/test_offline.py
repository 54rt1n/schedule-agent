# ruff: noqa: INP001 -- existing CLI test layout.
"""Real process diagnostics against disposable profiles only."""

import shutil
import sqlite3
from contextlib import closing

import pytest
from schedule_core.contracts import FailureResult
from schedule_core.surface import StorageResult
from test_application_surface import cli

DB = "schedule-agent.db"
PREVIEW = ("db", "migrations", "upgrade")


def snapshot(root):
    return {
        p.relative_to(root): (
            p.lstat().st_ino,
            p.lstat().st_mtime_ns,
            p.lstat().st_ctime_ns,
            p.read_bytes() if p.is_file() else None,
        )
        for p in root.rglob("*")
    }


def diagnostic(data, *args, ok):
    before = snapshot(data.parent)
    body = cli(data, *args, ok=ok)
    assert snapshot(data.parent) == before
    assert body["success"] is ok
    (StorageResult if ok else FailureResult).model_validate(body)
    return body


def refused(data, state, reason, integrity="ok", version=5):
    for cmd in [("doctor",), PREVIEW]:
        body = diagnostic(data, *cmd, ok=False)
        assert reason in body["error"]
        assert "corrupt" not in body["error"].lower()
        issues = {i["path"]: i["message"] for i in body["problem"]["issues"]}
        assert issues["readiness"] == state
        assert issues["integrity"] == integrity
        assert issues["target_version"] == "5"
        assert issues.get("schema_version") == (str(version) if version is not None else None)


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    data = tmp_path_factory.mktemp("source")
    cli(data, "init", "--timezone", "America/Chicago")
    return data


@pytest.fixture
def data(source, tmp_path):
    return shutil.copytree(source, tmp_path / "profile")


def test_current(data):
    report = diagnostic(data, "doctor", ok=True)
    assert report["data_dir"] == str(data)
    assert report["database"] == str(data / DB)
    assert report["config"]["default_timezone"] == report["timezone"] == "America/Chicago"
    assert report["integrity"] == "ok"
    assert report["schema_version"] == report["target_version"] == 5
    assert "contact" in report["tables"]
    assert report["tables"] == sorted(report["tables"])
    preview = diagnostic(data, *PREVIEW, ok=True)
    assert preview["preview"] is True
    for key in ["tables", "integrity", "schema_version", "target_version"]:
        assert preview[key] == report[key]


@pytest.mark.parametrize(
    ("sql", "state", "reason", "version"),
    [
        ("DROP TRIGGER contact_unique_email_update", "incompatible", "missing contact guard", 5),
        (
            "DROP TRIGGER contact_unique_email_insert; CREATE TRIGGER contact_unique_email_insert AFTER INSERT ON contact BEGIN SELECT 1; END",
            "unknown",
            "unrecognized contact guard",
            5,
        ),
        ("ALTER TABLE contact DROP COLUMN phone_label", "incompatible", "column", 5),
        ("PRAGMA user_version=6", "newer", "newer", 6),
        ("PRAGMA user_version=0", "unversioned", "unversioned", 0),
        ("CREATE TABLE unrelated(k INTEGER)", "unknown", "lineage", 5),
    ],
)
def test_refusals(data, sql, state, reason, version):
    with closing(sqlite3.connect(data / DB)) as db:
        db.executescript(sql)
    integrity = "not checked" if state in {"unknown", "newer"} else "ok"
    refused(data, state, reason, integrity, version)


def test_missing_and_unreadable(tmp_path):
    data = tmp_path / "absent"
    refused(data, "absent", "not initialized", "not checked", None)
    assert not data.exists()
    data.mkdir()
    (data / DB).touch()
    refused(data, "empty", "not initialized", version=0)
    (data / DB).write_bytes(b"not sqlite")
    refused(data, "unknown", "cannot inspect safely", "not checked", None)


def test_failed_integrity_distinct_from_unknown(data):
    cli(data, "contacts", "create", "--name", "ProbeIndex")
    path = data / DB
    with closing(sqlite3.connect(path)) as db:
        page = db.execute(
            "SELECT rootpage FROM sqlite_schema WHERE name='ix_contact_name'"
        ).fetchone()[0]
        size = db.execute("PRAGMA page_size").fetchone()[0]
    # Damage just the single-entry index key, preserving the table and schema.
    raw = bytearray(path.read_bytes())
    offset = raw.index(b"ProbeIndex", (page - 1) * size, page * size)
    raw[offset] = ord("A")
    path.write_bytes(raw)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT name FROM contact NOT INDEXED").fetchone() == ("ProbeIndex",)
        assert "ix_contact_name" in db.execute("PRAGMA integrity_check").fetchone()[0]
    refused(data, "incompatible", "integrity check failed", "failed")


def test_unfamiliar_constraints_are_not_certified(data):
    with closing(sqlite3.connect(data / DB)) as db:
        db.execute("CREATE TABLE sample(n INTEGER CHECK(n>0))")
    refused(data, "unknown", "lineage", "not checked")


def test_pending_journals(data):
    with closing(sqlite3.connect(data / DB)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA user_version=6")
        assert (data / (DB + "-wal")).stat().st_size > 0
        refused(data, "unknown", "WAL", "not checked", None)
    refused(data, "newer", "newer", "not checked", 6)
    (data / (DB + "-journal")).write_bytes(b"pending")
    refused(data, "unknown", "journal", "not checked", None)
