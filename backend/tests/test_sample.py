from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import judge, sample
from app.main import app


@pytest.fixture(autouse=True)
def use_temp_database(tmp_path, monkeypatch):
    monkeypatch.setenv("EVAL_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("EVAL_SAMPLE_DATA", "1")


def recent_runs(client):
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    return client.get("/runs", params={"since": since}).json()


def test_an_empty_database_starts_with_evaluated_sample_runs(monkeypatch):
    def no_judge(*args, **kwargs):
        raise AssertionError("sample runs must not call a judge")

    monkeypatch.setattr(judge, "ask", no_judge)
    with TestClient(app) as client:  # entering the client runs startup
        rows = recent_runs(client)
        assert len(rows) == 6
        assert {row["status"] for row in rows} == {"needs_review", "passed"}
        for row in rows:
            report = client.get(f"/runs/{row['id']}").json()
            assert report["results"] and report["diagnosis"]


def test_a_restart_does_not_load_them_twice():
    assert sample.load_if_empty() == 6
    assert sample.load_if_empty() == 0


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("EVAL_SAMPLE_DATA")
    with TestClient(app) as client:
        assert recent_runs(client) == []
