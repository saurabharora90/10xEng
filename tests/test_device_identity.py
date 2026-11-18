"""Per-Mac identity across durable state, live previews and provider authentication."""

import device_test_support
import pytest
import test_linear as linear_tests
import test_slack as slack_tests
from app_support import FENCE, create_app
from app_support import start_job as claim_job
from fastapi.testclient import TestClient
from google_test_support import google_login as google_login
from starlette.websockets import WebSocketDisconnect

from mobile_dev import server


def test_mac_identity_and_job_ownership_survive_preview_recovery_and_restart(request, monkeypatch):
    monkeypatch.setenv("MOBILE_DEV_DATABASE_URL", request.getfixturevalue("database_url"))
    ui = "a" * 32
    app = create_app(ui, workers=("mac-a", "mac-b"))
    auth = {"Authorization": "Bearer " + device_test_support.token("mac-a"), **FENCE}
    foreign = {"Authorization": "Bearer " + device_test_support.token("mac-b"), **FENCE}
    admin = {"Authorization": "Bearer " + ui}
    with TestClient(app) as client:
        job = client.post(
            "/api/requests",
            headers=admin,
            json={
                "source": "identity",
                "prompt": "check",
                "request_key": "identity",
                "kind": "diagnostic",
            },
        ).json()
        claimed = claim_job(client, headers=auth, json={"worker": "mac-a"}).json()["assignment"]
        assert claimed["id"] == job["id"]
        rejected = client.post(
            f"/worker/jobs/{job['id']}/finish",
            headers=foreign,
            json={"worker": "mac-b", "lease": claimed["lease"], "state": "succeeded"},
        )
        assert rejected.status_code == 409
        assert client.get("/worker/status?worker=mac-b", headers=auth).status_code == 401
        sid = job["session"]
        client.post("/login", json={"token": ui}).raise_for_status()
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"/worker/live/{sid}?worker=mac-b", headers=foreign):
                pass
        with (
            client.websocket_connect(f"/worker/live/{sid}?worker=mac-a", headers=auth) as producer,
            client.websocket_connect(
                f"/api/sessions/{sid}/live", headers={"origin": "http://testserver"}
            ) as viewer,
        ):
            assert viewer.receive_json() == {"controller": True}
            assert producer.receive_json()["kind"] == "keyframe"
            configuration = b"\1" + b"\0" * 8 + b"configuration"
            producer.send_bytes(configuration)
            assert viewer.receive_bytes() == configuration
            frame = b"\2" + b"\0" * 8 + b"device-proof-frame"
            producer.send_bytes(frame)
            assert viewer.receive_bytes() == frame
            viewer.send_json({"kind": "home", "id": 42})
            assert producer.receive_json()["id"] == 42
        client.post("/worker/recover", headers=auth, json={"worker": "mac-a"}).raise_for_status()
    with TestClient(server.create_app(ui)) as restarted:
        assert restarted.get("/worker/identity?worker=mac-a", headers=auth).json()["registered"]
        snapshot = restarted.app.state.store.snapshot()
        assert snapshot["sessions"][0]["worker"] == "mac-a"
        assert snapshot["jobs"][0]["state"] == "cancelled"
        restarted.post("/api/workers/mac-a/revoke", headers=admin, json={}).raise_for_status()
        assert restarted.get("/worker/status?worker=mac-a", headers=auth).status_code == 401
        assert restarted.get("/worker/status?worker=mac-b", headers=foreign).status_code == 200


def test_combined_device_api_preserves_google_browser_and_signed_provider_boundaries(
    google_login, tmp_path, monkeypatch
):
    slack_tests.configure(tmp_path, monkeypatch)
    linear_tests.configure(tmp_path, monkeypatch)
    browser = server.create_app("a" * 32)
    with TestClient(browser, base_url="https://testserver") as client:
        admin = google_login.headers("admin@example.com")
        client.post(
            "/api/workers/register", headers=admin, json={"worker": "mac"}
        ).raise_for_status()
        ticket = client.post("/api/workers/mac/enrollment", headers=admin, json={}).json()["ticket"]
        assert client.get("/api/preview-state", headers=google_login.headers()).status_code == 200
        assert client.get("/worker/identity?worker=mac").status_code == 401
        assert slack_tests.send(client, slack_tests.payload()).status_code == 200
    with TestClient(server.create_app("a" * 32), base_url="https://testserver") as client:
        token = device_test_support.token()
        assert (
            client.post(
                "/bootstrap/enroll", json={"worker": "mac", "ticket": ticket, "token": token}
            ).status_code
            == 200
        )
        assert client.get("/api/preview-state", headers=google_login.headers()).status_code == 200
        assert client.get(
            "/worker/identity?worker=mac", headers={"Authorization": "Bearer " + token}
        ).json() == {"worker": "mac", "registered": True, "dispatch_configured": False}
        assert slack_tests.send(client, slack_tests.payload()).status_code == 200
        assert linear_tests.send(client, linear_tests.payload()).status_code == 200
        assert slack_tests.send(client, slack_tests.payload(), secret="wrong").status_code == 401
        assert linear_tests.send(client, linear_tests.payload(), secret="wrong").status_code == 401
        assert len(client.app.state.store.snapshot()["jobs"]) == 2
