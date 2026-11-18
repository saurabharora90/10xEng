"""Native Linear webhook boundaries and durable lifecycle use the real application."""

import concurrent.futures
import hashlib
import hmac
import json
import time
import uuid

import pytest
from app_support import create_app
from fastapi.testclient import TestClient
from job_support import start_job

from mobile_dev import linear, store

SECRET = "linear-test-signing-secret-not-real"
UI = "dashboard-" + "a" * 30
WORKER = "worker-" + "b" * 30


def uid(number):
    return str(uuid.UUID(int=number))


def configure(path, monkeypatch):
    secret = path / "secret"
    secret.write_text(SECRET)
    values = {
        "SIGNING_SECRET_PATH": str(secret),
        "ORGANIZATION_ID": uid(1),
        "CLIENT_ID": uid(2),
        "APP_USER_ID": uid(3),
        "WEBHOOK_ID": uid(4),
    }
    for key, value in values.items():
        monkeypatch.setenv("MOBILE_DEV_LINEAR_" + key, value)
    return secret


def payload(action="created", *, native=10, issue=20, activity=30, second=1, actor=5, signal=None):
    value = {
        "type": "AgentSessionEvent",
        "action": action,
        "organizationId": uid(1),
        "oauthClientId": uid(2),
        "appUserId": uid(3),
        "webhookId": uid(4),
        "webhookTimestamp": int(time.time() * 1000),
        "agentSession": {
            "id": uid(native),
            "appUserId": uid(3),
            "organizationId": uid(1),
            "creatorId": uid(actor),
            "createdAt": "2026-01-01T00:00:00Z",
            "issueId": uid(issue),
            "issue": {
                "id": uid(issue),
                "teamId": uid(7),
                "title": "Fix the export button",
                "description": "Exports should work",
            },
        },
    }
    if action == "created":
        value["promptContext"] = "Issue context and user request"
    else:
        value["agentActivity"] = {
            "id": uid(activity),
            "agentSessionId": uid(native),
            "userId": uid(actor),
            "createdAt": f"2026-01-01T00:00:{second:02d}Z",
            "content": {"type": "prompt", "body": "Also cover empty exports"},
        }
        if signal:
            value["agentActivity"]["signal"] = signal
    return value


def signed(body, secret=SECRET):
    return {
        "Linear-Signature": hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
        "Linear-Delivery": str(uuid.uuid4()),
    }


def send(client, value, secret=SECRET, **headers):
    body = json.dumps(value).encode()
    return client.post(
        "/integrations/linear/events", content=body, headers={**signed(body, secret), **headers}
    )


@pytest.fixture
def setup(tmp_path, monkeypatch):
    path = configure(tmp_path, monkeypatch)
    app = create_app(UI)
    with TestClient(app) as client:
        yield app, client, path


def test_issue_mapping_followups_header_independent_dedup_and_restart(setup):
    app, client, _ = setup
    assert send(client, payload()).status_code == 200
    assert (
        send(client, payload(), **{"Linear-Delivery": "changed-unsigned-header"}).status_code == 200
    )
    follow_up = payload("prompted", actor=6)
    follow_up["agentSession"]["creatorId"] = uid(5)
    assert send(client, follow_up).status_code == 200
    assert send(client, payload(native=11, actor=6)).status_code == 200
    assert send(client, payload(native=12, issue=21)).status_code == 200
    before = app.state.store.snapshot()
    assert len(before["sessions"]) == 2 and len(before["jobs"]) == 4
    same_issue = [s for s in before["sessions"] if s["source"].endswith(uid(20))][0]
    assert sum(j["session"] == same_issue["id"] for j in before["jobs"]) == 3
    assert same_issue["owner"] == "linear:" + uid(1) + ":" + uid(5)
    turns = [job for job in before["jobs"] if job["session"] == same_issue["id"]]
    assert [job["requester"] for job in turns] == [
        "linear:" + uid(1) + ":" + uid(actor) for actor in (5, 6, 6)
    ]
    assert before["jobs"][0]["requirements"] == ["agent:claude", "platform:darwin", "simulator:ios"]
    with TestClient(create_app(UI)) as restarted:
        assert send(restarted, payload()).status_code == 200
        assert app.state.store.snapshot()["jobs"] == before["jobs"]
        changed = payload()
        changed["promptContext"] = "changed retry"
        assert send(restarted, changed).status_code == 409
    assert len(app.state.store.snapshot()["jobs"]) == 4


@pytest.mark.parametrize(
    "change",
    [
        "organization",
        "app",
        "webhook",
        "bot",
        "nested_bot",
        "nested_org",
        "self",
        "automated",
        "nonissue",
        "other_event",
        "thought",
    ],
)
def test_unapproved_or_nonhuman_events_do_not_queue(setup, change):
    app, client, _ = setup
    data = payload("prompted") if change == "thought" else payload()
    if change in ("organization", "app", "webhook", "bot"):
        key = {
            "organization": "organizationId",
            "app": "oauthClientId",
            "webhook": "webhookId",
            "bot": "appUserId",
        }[change]
        data[key] = uid(99)
    elif change == "nested_bot":
        data["agentSession"]["appUserId"] = uid(99)
    elif change == "nested_org":
        data["agentSession"]["organizationId"] = uid(99)
    elif change == "self":
        data["agentSession"]["creatorId"] = uid(3)
    elif change == "automated":
        data["agentSession"]["creatorId"] = None
    elif change == "nonissue":
        data["agentSession"]["issue"] = None
    elif change == "other_event":
        data["type"] = "Issue"
    elif change == "thought":
        data["agentActivity"]["content"]["type"] = "thought"
    assert send(client, data).status_code == 200
    assert app.state.store.snapshot()["jobs"] == []


def test_stop_is_scoped_to_native_session_and_replay_cannot_cancel_new_work(setup):
    app, client, _ = setup
    send(client, payload())
    send(client, payload(native=11))
    stop = payload("prompted", activity=31, signal="stop", second=2)
    assert send(client, stop).status_code == 200
    jobs = app.state.store.snapshot()["jobs"]
    assert [j["state"] for j in jobs] == ["cancelled", "queued"]
    running = start_job(
        app.state.store,
        "mac",
        "test",
        capability_labels=["agent:claude", "platform:darwin", "simulator:ios"],
    )
    assert running["id"] == jobs[1]["id"]
    assert (
        send(
            client, payload("prompted", native=11, activity=32, signal="stop", second=2)
        ).status_code
        == 200
    )
    assert app.state.store.heartbeat(running["id"], "mac", running["lease"])["cancel"]
    app.state.store.finish(running["id"], "mac", running["lease"], "cancelled", "stopped")
    assert send(client, payload("prompted", activity=33, second=3)).status_code == 200
    assert send(client, stop).status_code == 200
    assert app.state.store.snapshot()["jobs"][-1]["state"] == "queued"


@pytest.mark.parametrize("job_expired", [False, True])
def test_stop_remains_readable_without_a_process_lease_after_job_expiry(setup, job_expired):
    app, client, _ = setup
    assert send(client, payload()).status_code == 200
    db = app.state.store
    job = start_job(
        db, "mac", "test", capability_labels=["agent:claude", "platform:darwin", "simulator:ios"]
    )
    if job_expired:
        with db.connect() as connection:
            connection.execute("UPDATE jobs SET deadline=0 WHERE id=%s", (job["id"],))
            db.expire(connection)
    with db.connect() as connection:
        connection.execute("UPDATE worker_instances SET deadline=0 WHERE worker='mac'")
    path = f"/worker/jobs/{job['id']}/stop-request"
    body = {"worker": "mac", "lease": job["lease"]}
    credential = {"Authorization": "Bearer " + WORKER}
    assert client.post(path, headers=credential, json=body).json() == {"cancel": False}
    assert (
        send(client, payload("prompted", activity=31, signal="stop", second=2)).status_code == 200
    )
    assert client.post(path, headers=credential, json=body).json() == {"cancel": True}
    assert db.snapshot()["jobs"][0]["state"] == ("interrupted" if job_expired else "cancelling")
    lease = client.post(
        "/worker/instance/acquire",
        headers=credential,
        json={"worker": "mac", "installation": "a" * 32, "run": "c" * 32},
    )
    assert lease.status_code == 200
    confirmed = credential | {
        "X-Mobile-Dev-Run": lease.json()["run"],
        "X-Mobile-Dev-Epoch": str(lease.json()["epoch"]),
    }
    reconciled = client.post(f"/worker/jobs/{job['id']}/reconcile", headers=confirmed, json=body)
    assert reconciled.status_code == 200 and reconciled.json() == {"state": "cancelling"}
    assert (
        client.post(
            f"/worker/jobs/{job['id']}/finish",
            headers=confirmed,
            json=body | {"state": "cancelled", "message": "Worker confirmed stopped"},
        ).status_code
        == 200
    )
    assert db.snapshot()["jobs"][0]["state"] == "cancelled"


def test_stop_before_creation_blocks_old_events_and_preserves_later_resume(setup):
    app, client, _ = setup
    stop = payload("prompted", activity=31, signal="stop", second=2)
    assert send(client, stop).status_code == 200
    assert send(client, payload()).status_code == 200
    assert send(client, payload("prompted", second=1)).status_code == 200
    assert app.state.store.snapshot()["jobs"] == []
    assert send(client, payload("prompted", activity=33, second=3)).status_code == 200
    assert send(client, stop).status_code == 200
    jobs = app.state.store.snapshot()["jobs"]
    assert len(jobs) == 1 and jobs[0]["state"] == "queued"
    # A delayed older stop cannot cancel a prompt that chronologically resumes work.
    assert (
        send(client, payload("prompted", activity=34, second=1, signal="stop")).status_code == 200
    )
    assert app.state.store.snapshot()["jobs"][0]["state"] == "queued"


def test_closed_session_and_binding_conflicts_roll_back_atomically(setup):
    app, client, _ = setup
    assert send(client, payload("prompted")).status_code == 409
    assert app.state.store.snapshot()["sessions"] == []
    assert send(client, payload()).status_code == 200
    local = app.state.store.snapshot()["sessions"][0]["id"]
    app.state.store.set_session_state(local, "closed")
    assert send(client, payload("prompted", activity=33)).status_code == 409
    assert send(client, payload(native=11)).status_code == 409
    assert send(client, payload("prompted", issue=21, activity=34)).status_code == 409
    with app.state.store.connect() as connection:
        assert len(connection.execute("SELECT * FROM linear_sessions").fetchall()) == 1
        assert len(connection.execute("SELECT * FROM linear_events").fetchall()) == 1
    assert len(app.state.store.snapshot()["sessions"]) == 1


def test_signature_wiring_limits_and_rotation(setup):
    app, client, path = setup
    assert send(client, payload(), secret="wrong").status_code == 401
    assert (
        client.post("/integrations/linear/events", content=b"x" * (linear.MAX_BODY + 1)).status_code
        == 413
    )
    bad = payload()
    bad["promptContext"] = "x" * 30001
    assert send(client, bad).status_code == 400
    path.write_text(SECRET + "-rotated")
    assert send(client, payload()).status_code == 401
    assert send(client, payload(), secret=SECRET + "-rotated").status_code == 200
    path.unlink()
    assert send(client, payload()).status_code == 503
    assert len(app.state.store.snapshot()["jobs"]) == 1


def test_context_fallback_and_activity_content_are_preserved(setup):
    app, client, _ = setup
    data = payload()
    data.pop("promptContext")
    data["agentSession"]["comment"] = {"body": "Please implement the fix"}
    data["guidance"] = [{"body": "Use repository workflows"}]
    assert send(client, data).status_code == 200
    first = app.state.store.snapshot()["jobs"][0]["prompt"]
    assert (
        "Exports should work" in first
        and "Please implement the fix" in first
        and "repository workflows" in first
    )
    assert send(client, payload("prompted")).status_code == 200
    assert "Also cover empty exports" in app.state.store.snapshot()["jobs"][1]["prompt"]


def test_concurrent_same_session_different_issue_cannot_create_two_jobs(
    tmp_path, monkeypatch, sdk_process
):
    configure(tmp_path, monkeypatch)
    integration = linear.Linear.from_env(None, sdk_process)
    db = store.Store()
    data = [payload(), payload(issue=21)]

    def deliver(index):
        body = json.dumps(data[index % 2]).encode()
        try:
            integration.ingest(body, signed(body)["Linear-Signature"], db)
            return "accepted"
        except store.Conflict:
            return "conflict"

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(deliver, range(16)))
    assert results.count("conflict") == 8
    assert len(db.snapshot()["jobs"]) == 1 and len(db.snapshot()["sessions"]) == 1


def test_disabled_and_incomplete_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv("MOBILE_DEV_LINEAR_SIGNING_SECRET_PATH", raising=False)
    with TestClient(create_app(UI)) as client:
        assert send(client, payload()).status_code == 404
    configure(tmp_path, monkeypatch)
    monkeypatch.setenv("MOBILE_DEV_LINEAR_ORGANIZATION_ID", "")
    with pytest.raises(RuntimeError, match="identities"):
        create_app(UI)


def test_oauth_client_id_is_an_opaque_scoped_identifier(tmp_path, monkeypatch):
    configure(tmp_path, monkeypatch)
    monkeypatch.setenv("MOBILE_DEV_LINEAR_CLIENT_ID", "client_internal-123")
    app = create_app(UI)
    with TestClient(app) as client:
        value = payload()
        value["oauthClientId"] = "client_internal-123"
        assert send(client, value).status_code == 200
        assert len(app.state.store.snapshot()["jobs"]) == 1
        value["oauthClientId"] = "client_internal-124"
        assert send(client, value).status_code == 200
        assert len(app.state.store.snapshot()["jobs"]) == 1


def test_any_invoking_user_and_team_are_accepted(setup, monkeypatch):
    app, client, _ = setup
    # Obsolete deployment variables must not restrict admission.
    monkeypatch.setenv("MOBILE_DEV_LINEAR_ALLOWED_USERS", uid(5))
    monkeypatch.setenv("MOBILE_DEV_LINEAR_ALLOWED_TEAMS", uid(7))
    value = payload(actor=99)
    value["agentSession"]["issue"]["teamId"] = uid(98)
    assert send(client, value).status_code == 200
    assert send(client, payload("prompted", actor=97)).status_code == 200
    assert len(app.state.store.snapshot()["jobs"]) == 2
