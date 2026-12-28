"""The deployed application owns database startup and shutdown."""

import sqlite3

import pytest
from fastapi.testclient import TestClient
from schedule_api.__main__ import main
from schedule_core.core.settings import Settings
from schedule_core.storage import SCHEMA_VERSION
from sqlalchemy import event


def test_fresh_database_without_model_credentials(tmp_path):
    database = tmp_path / "profile" / "schedule.db"
    app = main(
        Settings(
            _env_file=None,
            database_url=f"sqlite+aiosqlite:///{database}",
            api_keys=["test-key"],
            llm_api_key=None,
        )
    )
    disposed = []
    assert not database.exists()
    with TestClient(app) as client:
        engine = app.state.db_service.engine.sync_engine
        event.listen(engine, "engine_disposed", disposed.append)
        response = client.post(
            "/api/rpc/",
            headers={"Authorization": "Bearer test-key"},
            json={
                "jsonrpc": "2.0",
                "id": "startup",
                "method": "tasks/send",
                "params": {
                    "id": "startup-task",
                    "message": {
                        "role": "user",
                        "parts": [
                            {
                                "type": "data",
                                "data": {
                                    "intent": "query_events",
                                    "payload": {
                                        "start_time": "2030-01-07T00:00:00Z",
                                        "end_time": "2030-01-08T00:00:00Z",
                                    },
                                },
                            }
                        ],
                    },
                },
            },
        )
        assert response.status_code == 200
        result = response.json()
        assert result.get("error") is None, result
        assert result["result"]["status"]["state"] == "completed"
    assert disposed == [engine]
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert (
            connection.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[
                0
            ]
            > 0
        )


def test_incompatible_database_unchanged(tmp_path):
    database = tmp_path / "schedule-agent.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE unrelated (id INTEGER)")
    before = database.read_bytes()
    app = main(
        Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{database}", llm_api_key=None)
    )
    with pytest.raises(ValueError), TestClient(app):
        pytest.fail("Unexpected startup")
    assert database.read_bytes() == before
