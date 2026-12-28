import asyncio
from pathlib import Path

import pytest
from schedule_dav.prepare import prepare


@pytest.fixture(autouse=True)
def dav_login(monkeypatch):
    monkeypatch.setenv("SCHEDULE_DAV_USERNAME", "casey@example.org")


@pytest.fixture
def prepared(tmp_path: Path) -> Path:
    data = tmp_path / "fresh"
    asyncio.run(prepare(data, "America/Chicago"))
    return data
