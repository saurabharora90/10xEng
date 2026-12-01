"""Release identity survives packaging and is reported independently by each component."""

import subprocess
import sys
from pathlib import Path

import pytest
from app_support import FENCE, create_app
from device_test_support import token
from fastapi.testclient import TestClient

from mobile_dev import build_info, database, migrations


def test_generate_and_read_metadata(tmp_path):
    path = tmp_path / "build-info.json"
    assert build_info.current(path) == {"version": "unknown", "commit": ""}
    subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.build_metadata",
            "--version",
            "v1.2.3-rc.1",
            "--commit",
            "a" * 40,
            "--output",
            str(path),
        ],
        check=True,
    )
    assert build_info.current(path) == {"version": "v1.2.3-rc.1", "commit": "a" * 40}
    path.write_text('{"version": "invalid version", "commit": ""}')
    with pytest.raises(ValueError):
        build_info.current(path)


def test_dashboard_reports_coordinator_and_each_worker_build(monkeypatch):
    identity = {"version": "v1.2.3", "commit": "a" * 40}
    monkeypatch.setattr(build_info, "current", lambda: identity)
    with TestClient(create_app("synthetic-build-status-token")) as client:
        client.post("/login", json={"token": "synthetic-build-status-token"}).raise_for_status()
        headers = {"Authorization": "Bearer " + token(), **FENCE}
        body = {"worker": "mac", "version": "v1.2.2", "commit": "b" * 40}
        client.post("/worker/presence", json=body, headers=headers).raise_for_status()
        state = client.get("/api/state").json()
        assert state["coordinator"] == identity
        workers = {worker["id"]: worker for worker in state["workers"]}
        assert workers["mac"]["version"] == "v1.2.2"
        assert workers["mac"]["commit"] == "b" * 40
        assert workers["other"]["version"] == "unknown"
        status = client.get("/worker/status?worker=mac", headers=headers).json()
        assert status["version"] == "v1.2.2" and status["commit"] == "b" * 40
        client.post("/worker/presence", json={"worker": "mac"}, headers=headers).raise_for_status()
        assert (
            client.get("/worker/status?worker=mac", headers=headers).json()["version"] == "unknown"
        )
        invalid = client.post("/worker/presence", json=body | {"commit": "bad"}, headers=headers)
        assert invalid.status_code == 422


def test_existing_worker_upgrade_defaults_to_unknown(database_url, tmp_path):
    source = Path(migrations.DIRECTORY)
    baseline = source / "0001_initial.sql"
    (tmp_path / baseline.name).write_text(baseline.read_text())
    migrations.apply(database_url, directory=tmp_path)
    with database.connect(database_url) as connection:
        connection.execute("INSERT INTO workers(id,seen,detail) VALUES('existing',0,'')")
    migrations.apply(database_url)
    with database.connect(database_url) as connection:
        row = connection.execute(
            "SELECT version,commit FROM workers WHERE id='existing'"
        ).fetchone()
    assert row == {"version": "unknown", "commit": ""}
