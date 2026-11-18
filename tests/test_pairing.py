"""Pairing across the public device endpoints and authenticated Workers panel."""

import concurrent.futures
import json
import threading

import pytest
from fastapi.testclient import TestClient

from mobile_dev import device_credentials, pairing, server, worker_instances

UI = "u" * 32
ADMIN = {"Authorization": "Bearer " + UI}


@pytest.fixture
def api():
    app = server.create_app(UI)
    with TestClient(app) as client:
        yield client, app.state.store


def begin(client, token=None, hostname="Worker Mac 3"):
    token = token or device_credentials.new_token()
    response = client.post("/bootstrap/pair", json={"token": token, "hostname": hostname})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return token, response.json()


def poll(client, token):
    return client.post("/bootstrap/pair/status", json={"token": token})


def approve(client, code, worker="MAC3"):
    return client.post("/api/workers/pair", json={"worker": worker, "code": code}, headers=ADMIN)


def test_pairing_requires_admin_confirmation_and_binds_persisted_credential(
    api, monkeypatch, tmp_path
):
    client, db = api
    assert client.get("/bootstrap/capabilities").json() == {"setup_api": 1}
    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps({"profile": {"xcode_version": "27.1", "worker": "wrong", "server": "wrong"}})
    )
    monkeypatch.setenv("MOBILE_DEV_BOOTSTRAP_PROFILE_PATH", str(profile))
    token, request = begin(client, hostname="Worker Mac <3>")
    assert request["approval_url"] == "/admin#workers"
    assert poll(client, token).json()["status"] == "pending"
    assert client.get("/api/state").status_code == 401
    snapshot = client.get("/api/state", headers=ADMIN)
    assert snapshot.json()["pairings"][0]["hostname"] == "Worker Mac <3>"
    assert token not in snapshot.text
    assert (
        client.post(
            "/api/workers/pair", json={"code": request["code"], "worker": "MAC3"}
        ).status_code
        == 401
    )
    assert approve(client, request["code"]).json() == {"worker": "MAC3"}
    response = poll(client, token)
    assert response.json() == {
        "status": "approved",
        "worker": "MAC3",
        "profile": {"xcode_version": "27.1"},
    }
    assert token not in response.text
    assert device_credentials.authenticate(db, token, "MAC3") == {
        "worker": "MAC3",
        "generation": 1,
    }
    assert db.snapshot()["workers"][0]["draining"]
    assert client.get("/api/state", headers=ADMIN).json()["pairings"] == []
    assert begin(client, token)[1]["code"] == request["code"]
    assert approve(client, request["code"]).status_code == 200
    assert approve(client, request["code"], worker="OTHER").status_code == 409
    with db.connect() as connection:
        assert (
            connection.execute("SELECT token_hash FROM worker_pairings").fetchone()["token_hash"]
            != token
        )
        connection.execute("UPDATE worker_pairings SET expires=0")
    assert poll(client, token).json()["status"] == "approved"
    db.revoke_worker("MAC3")
    assert poll(client, token).status_code == 401


def test_expiry_retry_and_existing_worker_cannot_be_taken_over(api):
    client, db = api
    token, request = begin(client)
    assert begin(client, token)[1] == request
    db.register_worker("existing")
    assert approve(client, request["code"], worker="existing").status_code == 409
    with db.connect() as connection:
        connection.execute("UPDATE worker_pairings SET expires=0")
    assert poll(client, token).json() == {"status": "expired"}
    assert approve(client, request["code"]).status_code == 409
    fresh = begin(client, token)[1]
    assert fresh["code"] != request["code"]
    assert approve(client, fresh["code"]).status_code == 200


def test_pairing_bounds_pending_requests_and_never_echoes_credentials(api, monkeypatch):
    client, _ = api
    monkeypatch.setattr(pairing, "MAX_PENDING", 1)
    begin(client)
    response = client.post(
        "/bootstrap/pair", json={"token": device_credentials.new_token(), "hostname": "second"}
    )
    assert response.status_code == 409
    for path in ("/bootstrap/pair", "/bootstrap/pair/status"):
        assert client.post(path, content="x" * 1025).status_code == 413
        for content in ('"secret"', "{}", '{"token":"secret"}', "[]", "not json"):
            response = client.post(path, content=content)
            assert response.status_code == 400
            assert response.json() == {"detail": "Invalid pairing request"}


def test_setup_progress_stays_paused_until_matching_live_worker_is_ready(api):
    client, db = api
    token, request = begin(client)
    approve(client, request["code"])
    headers = {"Authorization": "Bearer " + token}
    report = {"worker": "MAC3", "stage": "Build", "status": "running"}
    assert client.post("/worker/setup", headers=headers, json=report).status_code == 200
    state = client.get("/api/state", headers=ADMIN).json()
    assert state["workers"][0]["setup"]["stage"] == "Build"
    assert (
        client.post("/api/workers/MAC3/drain", headers=ADMIN, json={"draining": False}).status_code
        == 409
    )
    ready = report | {
        "stage": "Verified",
        "status": "ready",
        "installation": "a" * 32,
        "run": "b" * 32,
    }
    assert client.post("/worker/setup", headers=headers, json=ready).status_code == 409
    worker_instances.acquire(db, "MAC3", "a" * 32, "b" * 32)
    assert (
        client.post("/worker/setup", headers=headers, json=ready | {"run": "c" * 32}).status_code
        == 409
    )
    response = client.post("/worker/setup", headers=headers, json=ready)
    assert response.json() == {"ok": True, "enabled": True}
    assert not db.snapshot()["workers"][0]["draining"]
    # A lost completion acknowledgement can be retried without overriding an admin pause.
    db.set_worker_drain("MAC3", True)
    assert client.post("/worker/setup", headers=headers, json=ready).json() == {
        "ok": True,
        "enabled": False,
    }
    failed = report | {"status": "failed", "detail": "Build failed; see local log"}
    assert client.post("/worker/setup", headers=headers, json=failed).status_code == 200
    assert db.snapshot()["workers"][0]["draining"]
    assert (
        client.post("/worker/setup", headers=headers, json=report | {"worker": "OTHER"}).status_code
        == 401
    )


def test_creation_limits_are_durable_and_saved_requests_can_resume(api, monkeypatch):
    client, db = api
    monkeypatch.setattr(pairing, "MAX_CLIENT_CREATIONS", 2)
    monkeypatch.setattr(pairing, "MAX_GLOBAL_CREATIONS", 3)
    token, request = begin(client)
    begin(client)
    blocked_token = device_credentials.new_token()
    response = client.post(
        "/bootstrap/pair",
        json={"token": blocked_token, "hostname": "blocked"},
        headers={"X-Forwarded-For": "invented-client"},
    )
    assert response.status_code == 429
    assert 0 < int(response.headers["retry-after"]) <= pairing.CREATION_WINDOW
    assert response.headers["cache-control"] == "no-store"
    assert begin(client, token)[1] == request
    with TestClient(server.create_app(UI), client=("second-client", 50000)) as second:
        begin(second)
    with TestClient(server.create_app(UI), client=("third-client", 50000)) as restarted:
        response = restarted.post(
            "/bootstrap/pair", json={"token": blocked_token, "hostname": "blocked"}
        )
        assert response.status_code == 429
        with db.connect() as connection:
            assert (
                connection.execute("SELECT COUNT(*) AS n FROM worker_pairings").fetchone()["n"] == 3
            )
            now = worker_instances.now(connection)
        monkeypatch.setattr(
            worker_instances, "now", lambda _connection: now + pairing.CREATION_WINDOW + 1
        )
        assert (
            restarted.post(
                "/bootstrap/pair", json={"token": blocked_token, "hostname": "blocked"}
            ).status_code
            == 200
        )


def test_concurrent_pairing_approvals_create_one_worker(api):
    client, db = api
    token, request = begin(client)
    barrier = threading.Barrier(2)

    def choose(worker):
        barrier.wait(timeout=5)
        try:
            return pairing.approve(db, request["code"], worker)["worker"]
        except pairing.Rejected:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(choose, ("FIRST", "SECOND")))
    winner = next(worker for worker in results if worker)
    assert results.count(None) == 1
    assert [row["id"] for row in db.snapshot()["workers"]] == [winner]
    assert device_credentials.authenticate(db, token, winner)["worker"] == winner
