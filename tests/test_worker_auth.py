"""Per-Mac credentials preserve operational names, process and job authorization."""

import json
from types import SimpleNamespace

import device_test_support
import jwt
import pytest
from app_support import FENCE, create_app, seed_instance
from app_support import start_job as claim_job
from fastapi.testclient import TestClient
from job_support import start_job
from starlette.websockets import WebSocketDisconnect
from test_github_app import key as key

from mobile_dev import device_credentials, github_app, server, store, worker_auth

UI = "u" * 32
WORKER = ""


@pytest.mark.parametrize(
    "media_type",
    [
        None,
        "application/problem+json",
        "application/vnd.mobile+json",
        "Application/JSON",
        "application/json; charset=utf-8",
    ],
)
@pytest.mark.parametrize("claimed", ["unknown", "other"])
def test_all_json_body_worker_names_must_match_the_authenticated_name(media_type, claimed):
    app = create_app(UI)
    db = app.state.store
    job = db.submit("T", "O", "S", "task", "diagnostic", "one")
    body = {"worker": claimed}
    endpoint = "/worker/presence"
    headers = {"Authorization": "Bearer " + WORKER, **FENCE}
    if media_type is not None:
        headers["Content-Type"] = media_type
    with TestClient(app) as client:
        rejected = client.post(endpoint + "?worker=mac", content=json.dumps(body), headers=headers)
        assert rejected.status_code == 401
        with db.connect() as connection:
            assert (
                connection.execute("SELECT state FROM jobs WHERE id=%s", (job["id"],)).fetchone()[
                    "state"
                ]
                == "queued"
            )
            assert connection.execute("SELECT 1 FROM workers WHERE id='unknown'").fetchone() is None
        # The alternative JSON media types remain usable when every claim agrees.
        body["worker"] = "mac"
        accepted = client.post(
            endpoint + "?worker=mac",
            content=json.dumps(body),
            headers=headers | {"Content-Type": media_type or "application/json"},
        )
        assert accepted.status_code == 200 and accepted.json()["worker"] == "mac"


def test_registration_and_enrollment_bind_each_token_to_its_mac():
    with TestClient(server.create_app(UI)) as client:
        admin = {"Authorization": "Bearer " + UI}
        for name in ("mac-a", "mac-b"):
            token = device_test_support.token(name)
            headers = {"Authorization": "Bearer " + token}
            assert client.get("/worker/status?worker=" + name, headers=headers).status_code == 401
            response = client.post("/api/workers/register", headers=admin, json={"worker": name})
            assert response.json() == {"worker": name}
            assert client.get("/worker/status?worker=" + name, headers=headers).status_code == 401
            ticket = client.post(f"/api/workers/{name}/enrollment", headers=admin, json={}).json()[
                "ticket"
            ]
            assert (
                client.post(
                    "/bootstrap/enroll", json={"worker": name, "ticket": ticket, "token": token}
                ).status_code
                == 200
            )
            assert client.get("/worker/status?worker=" + name, headers=headers).status_code == 200
            other = "mac-b" if name == "mac-a" else "mac-a"
            assert client.get("/worker/status?worker=" + other, headers=headers).status_code == 401
            assert (
                client.post(
                    "/api/workers/register", headers=admin, json={"worker": name}
                ).status_code
                == 409
            )
            assert token not in client.get("/api/state", headers=admin).text


def test_disable_closes_preview_and_restore_preserves_assignment_and_drain():
    app = server.create_app(UI)
    db = app.state.store
    db.register_worker("mac")
    seed_instance(db, "mac")
    db.set_worker_drain("mac", False)
    job = db.submit("Session", "owner", "thread", "check", "diagnostic", "one")
    claimed = start_job(db, "mac", "test")
    headers = {"Authorization": "Bearer " + WORKER, **FENCE}
    admin = {"Authorization": "Bearer " + UI}
    with TestClient(app) as client:
        with client.websocket_connect(
            f"/worker/live/{job['session']}?worker=mac", headers=headers
        ) as producer:
            assert (
                client.post("/api/workers/mac/revoke", headers=headers, json={}).status_code == 401
            )
            client.post("/api/workers/mac/revoke", headers=admin, json={}).raise_for_status()
            with pytest.raises(WebSocketDisconnect):
                producer.receive_json()
        assert client.get("/worker/status?worker=mac", headers=headers).status_code == 401
        assert client.post("/api/workers/mac/enable", headers=headers, json={}).status_code == 401
        assert client.post("/api/workers/mac/enable", headers=admin, json={}).json() == {
            "ok": True,
            "draining": True,
        }
        assert client.get("/worker/status?worker=mac", headers=headers).status_code == 401
        ticket = client.post("/api/workers/mac/enrollment", headers=admin, json={}).json()["ticket"]
        replacement = device_credentials.new_token()
        assert (
            client.post(
                "/bootstrap/enroll", json={"worker": "mac", "ticket": ticket, "token": replacement}
            ).status_code
            == 200
        )
        assert client.get(
            "/worker/status?worker=mac", headers={"Authorization": "Bearer " + replacement}
        ).json()["draining"]
        assert db.snapshot()["sessions"][0]["worker"] == "mac"
        assert db.snapshot()["jobs"][0]["state"] == "cancelling"
        assert db.snapshot()["jobs"][0]["lease"] == claimed["lease"]


def test_worker_health_has_counts_and_capabilities_without_leases():
    app = server.create_app(UI)
    db = app.state.store
    db.register_worker("mac")
    seed_instance(db, "mac")
    headers = {"Authorization": "Bearer " + WORKER, **FENCE}
    with TestClient(app) as client:
        status = client.get("/worker/status?worker=mac", headers=headers).json()
        assert status["draining"] and not status["online"] and status["active_jobs"] == 0
        db.set_worker_drain("mac", False)
        db.submit("Health", "owner", "health", "test", "diagnostic", "first")
        active = claim_job(
            client,
            headers=headers,
            json={"worker": "mac", "capabilities": ["platform:darwin"]},
        ).json()["assignment"]
        status = client.get("/worker/status?worker=mac", headers=headers).json()
        assert status["active_jobs"] == 1 and status["online"] and not status["draining"]
        assert status["capabilities"] == ["platform:darwin"]
        assert active["lease"] not in json.dumps(status)
        assert set(status) == {
            "worker",
            "version",
            "commit",
            "seen",
            "online",
            "draining",
            "active_jobs",
            "interrupted_jobs",
            "reserved_sessions",
            "instance",
            "capabilities",
        }
        with db.connect() as connection:
            connection.execute("UPDATE jobs SET deadline=0 WHERE id=%s", (active["id"],))
        interrupted = client.get("/worker/status?worker=mac", headers=headers).json()
        assert interrupted["active_jobs"] == 0 and interrupted["interrupted_jobs"] == 1


def test_non_ascii_unenrolled_or_legacy_tokens_cannot_authenticate():
    db = store.Store()
    db.register_worker("mac")
    auth = worker_auth.WorkerAuth(db)
    for token in ("", "custom-token" * 8, "\u2603" * 40):
        with pytest.raises(worker_auth.AuthenticationError):
            auth.authorize("Bearer " + token, "mac")


def test_google_account_tokens_cannot_replace_an_enrolled_mac_credential(key):
    app = create_app(UI)
    auth = worker_auth.WorkerAuth(app.state.store)
    with pytest.raises(worker_auth.AuthenticationError):
        auth.authorize(
            "Bearer "
            + jwt.encode(
                {"iss": "https://accounts.google.com", "sub": "synthetic-google-account"},
                key[0].read_bytes(),
                algorithm="RS256",
            ),
            "mac",
        )


def test_revocation_during_credential_minting_withholds_the_sensitive_response(monkeypatch):
    state = {}

    def mint():
        state["db"].revoke_worker("mac")
        return SimpleNamespace(payload=lambda: {"token": "must-not-leak"})

    monkeypatch.setattr(
        github_app.GitHubApp, "from_env", lambda db, sdk: SimpleNamespace(read_token=mint)
    )
    app = create_app(UI)
    state["db"] = app.state.store
    with TestClient(app) as client:
        response = client.post(
            "/worker/github-token",
            headers={"Authorization": "Bearer " + WORKER, "X-Mobile-Dev-Worker": "mac"},
        )
    assert response.status_code == 401 and "must-not-leak" not in response.text
