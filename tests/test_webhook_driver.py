"""The independent localhost client submits native signed events to the real coordinator."""

import datetime
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

from local_driver import app as driver
from local_driver import events
from mobile_dev import private_files, server

ROOT = Path(__file__).parents[1]
UI = "u" * 32


def forward(backend, request):
    result = backend.post(request.url.path, content=request.content, headers=request.headers)
    return httpx.Response(result.status_code, content=result.content, headers=result.headers)


@pytest.fixture
def scene(tmp_path, monkeypatch):
    config = json.loads((ROOT / "tests/fixtures/config/webhook-driver.json").read_text())
    config["api_url"], config["browser_url"] = "https://api.example", "https://browser.example"
    folder = tmp_path / "private"
    for name, settings in config["providers"].items():
        secret = folder / (name + ".secret")
        private_files.save_private(secret, name + "-synthetic-private-signing-secret")
        settings["secret_file"] = str(secret)
        fields = {
            "slack": {
                "team": "TEAM_ID",
                "app": "APP_ID",
                "bot": "BOT_USER_ID",
            },
            "linear": {
                "organization": "ORGANIZATION_ID",
                "app": "CLIENT_ID",
                "bot": "APP_USER_ID",
                "webhook": "WEBHOOK_ID",
                "user": "ALLOWED_USERS",
                "team": "ALLOWED_TEAMS",
            },
        }[name]
        monkeypatch.setenv("MOBILE_DEV_" + name.upper() + "_SIGNING_SECRET_PATH", str(secret))
        for key, variable in fields.items():
            monkeypatch.setenv("MOBILE_DEV_" + name.upper() + "_" + variable, settings[key])
    monkeypatch.setenv("MOBILE_DEV_LOCAL_TEST_DRIVER", "0")
    path = folder / "driver.json"
    private_files.save_private(path, json.dumps(config))
    coordinator = server.create_app(UI)
    requests, lose_response = [], [False]
    with TestClient(coordinator) as backend:

        async def transport(request):
            assert request.url.host == "api.example"
            assert request.url.path in ("/integrations/slack/events", "/integrations/linear/events")
            assert "authorization" not in request.headers
            requests.append(request)
            result = forward(backend, request)
            if lose_response[0]:
                lose_response[0] = False
                raise httpx.ReadError("lost webhook acknowledgment", request=request)
            return result

        application = driver.create_app(path, transport=httpx.MockTransport(transport))
        with TestClient(
            application, base_url="http://localhost", client=("127.0.0.1", 23456)
        ) as client:
            yield SimpleNamespace(
                client=client,
                app=application,
                coordinator=coordinator,
                backend=backend,
                requests=requests,
                lose_response=lose_response,
                path=path,
                config=config,
            )


def delivery(provider="slack", prompt="Fix the export button", session=None):
    return {
        "provider": provider,
        "request_id": str(uuid.uuid4()),
        "created_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "prompt": prompt,
        "session": session,
    }


@pytest.mark.parametrize("provider", ["slack", "linear"])
def test_new_sessions_followups_and_explicit_redelivery_use_the_real_provider_queue(
    scene, provider
):
    s = scene
    request = delivery(provider)
    first = s.client.post("/api/deliver", json=request)
    assert first.status_code == 200 and first.json()["acknowledged"] is True
    receipt = first.json()
    assert unquote(receipt["dashboard_url"].split("#source=")[1]) == receipt["source"]
    second = s.client.post(
        "/api/deliver", json=delivery(provider, "Also verify the simulator", receipt["session"])
    )
    assert second.status_code == 200 and second.json()["session"] == receipt["session"]
    assert s.client.post("/api/deliver", json=request).status_code == 200
    snapshot = s.coordinator.state.store.snapshot()
    assert len(snapshot["sessions"]) == 1 and len(snapshot["jobs"]) == 2
    assert snapshot["sessions"][0]["source"] == receipt["source"]
    assert all(job["kind"] == "agent" for job in snapshot["jobs"])
    assert all(
        job["requirements"] == ["agent:claude", "platform:darwin", "simulator:ios"]
        for job in snapshot["jobs"]
    )
    assert len(s.requests) == 3
    if provider == "slack":
        assert snapshot["sessions"][0]["title"] == "Fix the export button"
    assert "secret_file" not in json.dumps(receipt)


@pytest.mark.parametrize("provider", ["slack", "linear"])
def test_lost_ack_can_retry_after_client_restart_without_creating_another_job(scene, provider):
    s = scene
    request = delivery(provider)
    s.lose_response[0] = True
    assert s.client.post("/api/deliver", json=request).status_code == 502
    assert len(s.coordinator.state.store.snapshot()["jobs"]) == 1
    restarted = driver.create_app(
        s.path,
        transport=httpx.MockTransport(lambda req: forward(s.backend, req)),
    )
    with TestClient(restarted, base_url="http://localhost", client=("127.0.0.1", 23456)) as client:
        assert client.post("/api/deliver", json=request).status_code == 200
    assert len(s.coordinator.state.store.snapshot()["jobs"]) == 1


def test_multiple_pings_create_independent_sessions_and_followup_does_not_reassign(scene):
    receipts = [
        scene.client.post("/api/deliver", json=delivery(prompt=f"Independent task {index}")).json()
        for index in range(3)
    ]
    assert len({row["source"] for row in receipts}) == 3
    db = scene.coordinator.state.store
    with db.connect() as connection:
        connection.execute(
            "UPDATE sessions SET worker='mac-a' WHERE source=%s RETURNING id",
            (receipts[0]["source"],),
        ).fetchone()
    assert (
        scene.client.post("/api/deliver", json=delivery(session=receipts[0]["session"])).status_code
        == 200
    )
    snapshot = db.snapshot()
    assert len(snapshot["sessions"]) == 3 and len(snapshot["jobs"]) == 4
    assert (
        next(row for row in snapshot["sessions"] if row["source"] == receipts[0]["source"])[
            "worker"
        ]
        == "mac-a"
    )


@pytest.mark.parametrize("provider", ["slack", "linear"])
def test_failed_followup_can_be_retried_after_dashboard_close_and_reopen(scene, provider):
    s = scene
    receipt = s.client.post("/api/deliver", json=delivery(provider)).json()
    session = s.coordinator.state.store.snapshot()["sessions"][0]["id"]
    headers = {"Authorization": "Bearer " + UI}
    assert (
        s.backend.post(
            f"/api/sessions/{session}", json={"state": "closed"}, headers=headers
        ).status_code
        == 200
    )
    followup = delivery(provider, "Continue after reopening", receipt["session"])
    assert s.client.post("/api/deliver", json=followup).status_code == 502
    assert len(s.coordinator.state.store.snapshot()["jobs"]) == 1
    assert (
        s.backend.post(
            f"/api/sessions/{session}", json={"state": "open"}, headers=headers
        ).status_code
        == 200
    )
    assert s.client.post("/api/deliver", json=followup).status_code == 200
    snapshot = s.coordinator.state.store.snapshot()
    assert len(snapshot["sessions"]) == 1 and len(snapshot["jobs"]) == 2
    assert {job["session"] for job in snapshot["jobs"]} == {session}


def test_public_page_and_receipts_never_expose_signing_secrets_or_file_paths(scene):
    s = scene
    responses = [
        s.client.get("/"),
        s.client.get("/api/config"),
        s.client.get("/static/app.js"),
        s.client.post("/api/deliver", json=delivery()),
    ]
    for response in responses:
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert "private-signing-secret" not in response.text
        assert str(s.path.parent) not in response.text
        assert "secret_file" not in response.text
    assert set(s.client.get("/api/config").json()) == {"providers", "dashboard_url", "target_id"}


def test_cross_origin_non_json_and_rebinding_requests_cannot_send_webhooks(scene):
    s = scene
    assert (
        s.client.post(
            "/api/deliver", json=delivery(), headers={"Origin": "https://untrusted.example"}
        ).status_code
        == 403
    )
    assert (
        s.client.post(
            "/api/deliver", content="{}", headers={"Content-Type": "text/plain"}
        ).status_code
        == 403
    )
    assert s.client.get("/", headers={"Host": "untrusted.example"}).status_code == 403
    with TestClient(s.app, base_url="http://localhost", client=("192.0.2.1", 23456)) as external:
        assert external.post("/api/deliver", json=delivery()).status_code == 403
    assert not s.requests


def test_delivery_cannot_override_the_target_or_pass_an_unbounded_payload(scene):
    s = scene
    assert (
        s.client.post(
            "/api/deliver", json=delivery() | {"api_url": "https://untrusted.example"}
        ).status_code
        == 422
    )
    assert (
        s.client.post(
            "/api/deliver",
            content=b"x" * (256 * 1024 + 1),
            headers={"Content-Type": "application/json"},
        ).status_code
        == 413
    )
    assert not s.requests


def test_provider_mismatch_and_empty_input_are_rejected_before_delivery(scene):
    s = scene
    first = s.client.post("/api/deliver", json=delivery()).json()
    assert (
        s.client.post("/api/deliver", json=delivery("linear", session=first["session"])).status_code
        == 422
    )
    assert s.client.post("/api/deliver", json=delivery(prompt="   ")).status_code == 422
    assert len(s.requests) == 1


def test_production_cannot_start_the_local_driver(scene, monkeypatch):
    monkeypatch.setenv("K_SERVICE", "production")
    with pytest.raises(RuntimeError, match="only on localhost"):
        driver.create_app(scene.path)


def test_upstream_errors_and_redirects_do_not_expose_bodies_or_follow_another_host(scene):
    seen = []

    def transport(request):
        seen.append(request)
        return httpx.Response(
            302,
            headers={"Location": "https://untrusted.example/private"},
            text="private-upstream-sentinel",
        )

    with TestClient(
        driver.create_app(scene.path, transport=httpx.MockTransport(transport)),
        base_url="http://localhost",
        client=("127.0.0.1", 23456),
    ) as client:
        result = client.post("/api/deliver", json=delivery())
    assert result.status_code == 502 and "private-upstream-sentinel" not in result.text
    assert len(seen) == 1


def test_private_config_and_linear_identity_canonicalization(scene):
    value = scene.config
    value["providers"]["linear"]["organization"] = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    private_files.save_private(scene.path, json.dumps(value), replace=True)
    assert (
        events.load(scene.path)["providers"]["linear"]["organization"]
        == "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    )
    scene.path.chmod(0o644)
    with pytest.raises(RuntimeError, match="0600"):
        events.load(scene.path)
