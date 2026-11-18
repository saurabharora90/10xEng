"""API authentication and request boundary tests using the actual application."""

import device_test_support
from app_support import FENCE, create_app
from app_support import start_job as claim_job
from fastapi.testclient import TestClient

from mobile_dev import server, workflow

UI = "dashboard-" + "a" * 30
WORKER = "worker-" + "b" * 30


def test_title_is_derived_when_omitted_or_blank():
    for title in ({}, {"title": "  "}):
        request = server.Submission(
            owner="Test",
            source="test",
            prompt="Fix\n  the export button",
            request_key="one",
            **title,
        )
        assert request.title == "Fix the export button"


def test_auth_and_webhook_lifecycle():
    app = create_app(UI)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/state").status_code == 401
        assert claim_job(client, json={"worker": "mac"}).status_code == 401
        assert client.post("/login", json={"token": UI}).status_code == 200
        assert (
            client.post(
                "/api/requests", json={}, headers={"Origin": "https://evil.test"}
            ).status_code
            == 403
        )
        body = {
            "title": "Welcome",
            "owner": "Test",
            "source": "local:one",
            "prompt": "check",
            "request_key": "one",
        }
        job = client.post("/api/requests", json=body).json()
        assert client.post("/api/requests", json=body).json()["id"] == job["id"]
        worker_headers = {"Authorization": f"Bearer {WORKER}", **FENCE}
        claim = claim_job(client, json={"worker": "mac"}, headers=worker_headers).json()[
            "assignment"
        ]
        assert "lease" not in client.get("/api/state").json()["jobs"][0]
        update = {"worker": "mac", "lease": claim["lease"], "message": "ready"}
        assert (
            client.post(
                f"/worker/jobs/{job['id']}/finish", json=update, headers=worker_headers
            ).status_code
            == 200
        )
        assert client.get("/api/state").json()["jobs"][0]["state"] == "succeeded"


def test_agent_credential_requires_active_agent_lease_and_rotates(tmp_path, monkeypatch):
    secret = tmp_path / "oauth"
    secret.write_text("sk-ant-oat01-first")
    monkeypatch.setenv("MOBILE_DEV_CLAUDE_TOKEN_PATH", str(secret))
    app = create_app(UI)
    with TestClient(app) as client:
        client.post("/login", json={"token": UI})
        headers = {"Authorization": f"Bearer {WORKER}", **FENCE}
        body = dict(
            title="Agent",
            owner="Test",
            source="test",
            prompt="test",
            kind="agent",
            request_key="agent",
        )
        job = client.post("/api/requests", json=body).json()
        context_path = f"/api/sessions/{job['session']}/context"
        assert (
            client.post(
                context_path, json={"instructions": "Use approved SDK"}, headers=headers
            ).status_code
            == 401
        )
        assert (
            client.post(context_path, json={"instructions": "Use approved SDK"}).status_code == 200
        )
        claim = claim_job(client, json={"worker": "mac"}, headers=headers).json()["assignment"]
        assert claim["session_context"] == "Use approved SDK"
        assert claim["prompt"] == "test"
        assert "build-and-audit" in claim["instructions"]
        assert "XcodeBuildMCP" in claim["instructions"]
        assert claim["instructions"] == workflow.policy()["instructions"]
        assert len(claim["policy_version"]) == 64
        path = f"/worker/jobs/{job['id']}/agent-token"
        auth = dict(worker="mac", lease=claim["lease"])
        assert client.post(path, json=auth).status_code == 401
        assert (
            client.post(
                path,
                json=dict(auth, worker="other"),
                headers=headers | {"Authorization": "Bearer " + device_test_support.token("other")},
            ).status_code
            == 409
        )
        assert client.post(path, json=dict(auth, lease="wrong"), headers=headers).status_code == 409
        credential = client.post(path, json=auth, headers=headers).json()
        assert credential["token"] == "sk-ant-oat01-first"
        assert set(credential) == {"token", "stop_check_instructions"}
        assert "continuation check only" in credential["stop_check_instructions"]
        secret.write_text("sk-ant-oat01-rotated")
        assert (
            client.post(path, json=auth, headers=headers).json()["token"] == "sk-ant-oat01-rotated"
        )
        assert "sk-ant-oat01-" not in client.get("/api/state").text
        client.post(f"/api/jobs/{job['id']}/cancel", json={})
        assert client.post(path, json=auth, headers=headers).status_code == 409


def test_worker_drain_is_dashboard_only_and_blocks_claims_without_cancellation():
    app = create_app(UI)
    worker_headers = {"Authorization": f"Bearer {WORKER}", **FENCE}
    with TestClient(app) as client:
        claim_job(client, json={"worker": "mac"}, headers=worker_headers)
        endpoint = "/api/workers/mac/drain"
        assert client.post(endpoint, json={"draining": True}).status_code == 401
        assert (
            client.post(endpoint, json={"draining": True}, headers=worker_headers).status_code
            == 401
        )
        client.post("/login", json={"token": UI})
        assert client.post("/api/workers/unknown/drain", json={"draining": True}).status_code == 409
        assert client.post(endpoint, json={"draining": "false"}).status_code == 422
        assert (
            client.post(
                endpoint, json={"draining": True}, headers={"Origin": "https://evil.test"}
            ).status_code
            == 403
        )
        assert client.post(endpoint, json={"draining": True}).json() == {
            "ok": True,
            "draining": True,
        }
        assert client.get("/api/state").json()["workers"][0]["draining"] is True
        job = client.post(
            "/api/requests",
            json=dict(owner="Test", source="drain-test", prompt="Check", request_key="drain"),
        ).json()
        assert (
            claim_job(client, json={"worker": "mac"}, headers=worker_headers).json()["assignment"]
            is None
        )
        assert client.get("/api/state").json()["jobs"][0]["state"] == "queued"
        assert client.post(endpoint, json={"draining": False}).status_code == 200
        assert (
            claim_job(client, json={"worker": "mac"}, headers=worker_headers).json()["assignment"][
                "id"
            ]
            == job["id"]
        )


def test_storage_aware_claim_route_preserves_queue_and_validates_admission():
    app = create_app(UI)
    with TestClient(app) as client:
        client.post("/login", json={"token": UI})
        job = client.post(
            "/api/requests",
            json=dict(owner="test", source="storage", prompt="test", request_key="storage"),
        ).json()
        headers = {"Authorization": f"Bearer {WORKER}", **FENCE}
        body = {"worker": "mac", "accept_jobs": False}
        assert claim_job(client, headers=headers, json=body).json()["assignment"] is None
        assert client.get("/api/state").json()["jobs"][0]["state"] == "queued"
        assert (
            claim_job(client, headers=headers, json={**body, "accept_jobs": "false"}).status_code
            == 422
        )
        assert (
            claim_job(client, headers=headers, json={**body, "accept_jobs": True}).json()[
                "assignment"
            ]["id"]
            == job["id"]
        )


def test_capability_matching_and_validation_at_http_boundary():
    app = create_app(UI, workers=("mac", "linux"))
    with TestClient(app) as client:
        client.post("/login", json={"token": UI})
        body = dict(
            owner="test",
            source="caps",
            prompt="test",
            request_key="caps",
            requirements=["xcode:26.6"],
        )
        job = client.post("/api/requests", json=body).json()
        headers = {"Authorization": f"Bearer {WORKER}", **FENCE}
        assert (
            claim_job(
                client,
                headers=headers | {"Authorization": "Bearer " + device_test_support.token("linux")},
                json=dict(worker="linux", capabilities=["platform:linux"]),
            ).json()["assignment"]
            is None
        )
        assert (
            claim_job(
                client,
                headers=headers,
                json=dict(worker="mac", capabilities=["xcode:26.6"]),
            ).json()["assignment"]["id"]
            == job["id"]
        )
        assert (
            client.post("/api/requests", json={**body, "requirements": ["bad label"]}).status_code
            == 422
        )
        assert client.post("/api/requests", json={**body, "requirements": []}).status_code == 409
