"""Real enrollment API authorization and lost-response client recovery."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient
from google_test_support import google_login as google_login

from mobile_dev import device_credentials, device_enrollment, private_files, server

UI = "u" * 32


@pytest.fixture
def api(tmp_path):
    app = server.create_app(UI)
    app.state.store.register_worker("mac-a")
    app.state.store.register_worker("mac-b")
    with TestClient(app) as client:
        yield client, app.state.store


def issue(client, worker="mac-a"):
    response = client.post(
        f"/api/workers/{worker}/enrollment", headers={"Authorization": "Bearer " + UI}, json={}
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return response.json()["ticket"]


def test_only_administrators_can_issue_tickets_and_ticket_exchange_needs_no_other_identity(api):
    client, db = api
    token = device_credentials.new_token()
    assert client.post("/api/workers/mac-a/enrollment", json={}).status_code == 401
    assert (
        client.post(
            "/api/workers/mac-a/enrollment", headers={"Authorization": "Bearer " + token}, json={}
        ).status_code
        == 401
    )
    ticket = issue(client)
    result = client.post(
        "/bootstrap/enroll", json={"worker": "mac-a", "ticket": ticket, "token": token}
    )
    assert result.status_code == 200
    assert result.json() == {"worker": "mac-a", "generation": 1}
    assert result.headers["cache-control"] == "no-store"
    assert device_credentials.authenticate(db, token, "mac-a")["generation"] == 1
    assert ticket not in result.text and token not in result.text
    assert ticket not in client.get("/api/state", headers={"Authorization": "Bearer " + UI}).text
    assert (
        client.post(
            "/bootstrap/enroll", json={"worker": "mac-a", "ticket": ticket, "token": token}
        ).json()
        == result.json()
    )
    rejected = client.post(
        "/bootstrap/enroll",
        json={"worker": "mac-a", "ticket": ticket, "token": device_credentials.new_token()},
    )
    assert rejected.status_code == 401 and ticket not in rejected.text
    db.set_worker_drain("mac-a", False)
    assert (
        client.post(
            "/api/workers/mac-a/enrollment", headers={"Authorization": "Bearer " + UI}, json={}
        ).status_code
        == 409
    )


@pytest.mark.parametrize("content", ["not-json", "{}", '{"token":"secret"}', '"secret"', "[]"])
def test_malformed_exchange_never_echoes_input(api, content):
    client, _ = api
    result = client.post("/bootstrap/enroll", content=content)
    assert result.status_code == 400 and result.json() == {"detail": "Invalid enrollment request"}


def test_enrollment_bounds_request_and_rejects_extra_fields(api):
    client, _ = api
    ticket, token = issue(client), device_credentials.new_token()
    result = client.post(
        "/bootstrap/enroll",
        json={"worker": "mac-a", "ticket": ticket, "token": token, "other": "x"},
    )
    assert result.status_code == 400 and token not in result.text and ticket not in result.text
    assert client.post("/bootstrap/enroll", content="x" * 1025).status_code == 413


def test_google_browser_and_worker_cannot_bypass_enrollment_administration(google_login):
    with google_login.client() as client:
        assert (
            client.post(
                "/api/workers/mac-a/enrollment", headers=google_login.headers(), json={}
            ).status_code
            == 403
        )
        assert (
            client.post("/bootstrap/enroll", headers=google_login.headers(), json={}).status_code
            == 400
        )


def test_client_retains_candidate_before_exchange_and_recovers_a_lost_response(api, tmp_path):
    client, db = api
    directory = tmp_path / "private"
    ticket_file, token_file = directory / "ticket", directory / "candidate"
    ticket = issue(client)
    private_files.save_private(ticket_file, ticket)
    seen = []

    def transport(request):
        payload = json.loads(request.content)
        assert payload["token"] == private_files.read_private(token_file)
        assert request.url == "https://coordinator.example/bootstrap/enroll"
        assert "authorization" not in request.headers
        seen.append(payload)
        response = client.post("/bootstrap/enroll", content=request.content)
        if len(seen) == 1:
            assert response.status_code == 200
            raise httpx.ReadError("lost response", request=request)
        return httpx.Response(response.status_code, json=response.json())

    options = {"transport": httpx.MockTransport(transport)}
    with pytest.raises(RuntimeError, match="candidate retained"):
        device_enrollment.enroll(
            "https://coordinator.example", "mac-a", ticket_file, token_file, **options
        )
    result = device_enrollment.enroll(
        "https://coordinator.example", "mac-a", ticket_file, token_file, **options
    )
    assert result == {"worker": "mac-a", "generation": 1} and seen[0] == seen[1]
    assert (
        device_credentials.authenticate(db, private_files.read_private(token_file), "mac-a")
        == result
    )
    assert token_file.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "status,body", [(302, {}), (401, {}), (200, {"worker": "mac-b", "generation": 1}), (200, [])]
)
def test_client_rejects_redirects_errors_and_wrong_identity_without_losing_candidate(
    api, tmp_path, status, body
):
    client, _ = api
    ticket_file, token_file = tmp_path / "private" / "ticket", tmp_path / "private" / "token"
    private_files.save_private(ticket_file, issue(client))
    calls = []

    def transport(request):
        calls.append(request)
        return httpx.Response(status, json=body, headers={"Location": "https://elsewhere.example"})

    with pytest.raises(RuntimeError):
        device_enrollment.enroll(
            "https://coordinator.example",
            "mac-a",
            ticket_file,
            token_file,
            transport=httpx.MockTransport(transport),
        )
    assert len(calls) == 1 and private_files.read_private(token_file).startswith("mdw_")


def test_replacement_preserves_the_installed_token_until_exchange_is_confirmed(api, tmp_path):
    client, db = api
    ticket_file = tmp_path / "private/ticket"
    candidate = tmp_path / "private/candidate"
    installed = tmp_path / "private/installed"
    previous = device_credentials.new_token()
    private_files.save_private(installed, previous)
    private_files.save_private(ticket_file, issue(client))
    seen = []

    def transport(request):
        response = client.post("/bootstrap/enroll", content=request.content)
        assert response.status_code == 200
        seen.append(request)
        if len(seen) == 1:
            raise httpx.ReadError("Lost exchange response", request=request)
        return httpx.Response(200, json=response.json())

    options = {"transport": httpx.MockTransport(transport)}
    with pytest.raises(RuntimeError, match="retained"):
        device_enrollment.replace_credential(
            "https://coordinator.example", "mac-a", ticket_file, candidate, installed, **options
        )
    assert private_files.read_private(installed) == previous
    with db.connect() as connection:
        connection.execute("UPDATE device_enrollments SET expires=0 WHERE worker='mac-a'")
    device_enrollment.replace_credential(
        "https://coordinator.example", "mac-a", ticket_file, candidate, installed, **options
    )
    assert (
        private_files.read_private(installed) == private_files.read_private(candidate) != previous
    )
    assert (
        device_credentials.authenticate(db, private_files.read_private(installed), "mac-a")[
            "generation"
        ]
        == 1
    )
    with pytest.raises(ValueError, match="separate candidate"):
        device_enrollment.replace_credential(
            "https://coordinator.example", "mac-a", ticket_file, installed, installed
        )


def test_wrong_mac_ticket_cannot_rotate_credentials_or_consume_the_ticket(api, tmp_path):
    client, db = api
    installed = {}
    for worker in ("mac-a", "mac-b"):
        installed[worker] = device_credentials.new_token()
        response = client.post(
            "/bootstrap/enroll",
            json={"worker": worker, "ticket": issue(client, worker), "token": installed[worker]},
        )
        assert response.status_code == 200
    ticket = issue(client, "mac-a")
    ticket_file = tmp_path / "private/ticket"
    target = tmp_path / "private/mac-b.token"
    candidate = tmp_path / "private/mac-b-candidate.token"
    private_files.save_private(ticket_file, ticket)
    private_files.save_private(target, installed["mac-b"])
    with db.connect() as connection:
        before = [
            dict(row)
            for row in connection.execute("SELECT * FROM device_credentials ORDER BY worker")
        ]

    def transport(request):
        assert json.loads(request.content)["worker"] == "mac-b"
        response = client.post("/bootstrap/enroll", content=request.content)
        assert response.status_code == 401
        return httpx.Response(response.status_code, json=response.json())

    with pytest.raises(RuntimeError, match="rejected enrollment"):
        device_enrollment.replace_credential(
            "https://coordinator.example",
            "mac-b",
            ticket_file,
            candidate,
            target,
            transport=httpx.MockTransport(transport),
        )
    assert private_files.read_private(target) == installed["mac-b"]
    with db.connect() as connection:
        after = [
            dict(row)
            for row in connection.execute("SELECT * FROM device_credentials ORDER BY worker")
        ]
        assert (
            connection.execute(
                "SELECT consumed_hash FROM device_enrollments WHERE worker='mac-a'"
            ).fetchone()["consumed_hash"]
            == ""
        )
    assert before == after
    assert device_credentials.authenticate(db, installed["mac-a"], "mac-a")["generation"] == 1
    assert (
        client.post(
            "/bootstrap/enroll",
            json={"worker": "mac-a", "ticket": ticket, "token": device_credentials.new_token()},
        ).json()["generation"]
        == 2
    )
