import sqlite3
import subprocess
import sys
from pathlib import Path

from .test_checkpoint import cli


def test_prepare_new_only(tmp_path: Path):
    data = tmp_path / "fresh"

    def launch(path):
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-m",
                "schedule_dav.prepare",
                "--new-disposable",
                str(path),
                "--timezone",
                "America/Chicago",
            ],
            capture_output=True,
            cwd=tmp_path,
            timeout=15,
            check=False,
        )

    assert launch(data).returncode == 0
    assert data.stat().st_mode & 0o777 == 0o700
    assert cli(data, "status")["timezone"] == "America/Chicago"
    db = data / "schedule-agent.db"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT calendar FROM dav_disposable_v2").fetchall() == [("lab",)]
    before = db.read_bytes()
    alias = tmp_path / "alias"
    alias.symlink_to(data, target_is_directory=True)
    empty = tmp_path / "empty"
    empty.mkdir()
    for path in (data, empty, alias, alias / "nested", Path("relative")):
        assert launch(path).returncode == 2
    assert db.read_bytes() == before
    assert not list(empty.iterdir())
    assert not (data / "nested").exists()
