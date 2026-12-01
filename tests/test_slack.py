"""Signed inbound Slack traffic exercises the real coordinator and durable queue."""

import concurrent.futures
import hashlib
import hmac
import json
import time

import pytest
from app_support import create_app
from fastapi.testclient import TestClient

from mobile_dev import slack, store

SECRET = "test-signing-secret-not-a-real-credential"
UI = "dashboard-" + "a" * 30
WORKER = "worker-" + "b" * 30


def configure(tmp_path, monkeypatch):
    path = tmp_path / "signing-secret"
    path.write_text(SECRET)
    for key, value in {
        "SIGNING_SECRET_PATH": str(path),
        "TEAM_ID": "T123",
        "APP_ID": "A123",
        "BOT_USER_ID": "U999",
    }.items():
        monkeypatch.setenv("MOBILE_DEV_SLACK_" + key, value)
    return path


def payload(event_id="Ev123", **event):
    return {
        "type": "event_callback",
        "team_id": "T123",
        "api_app_id": "A123",
        "event_id": event_id,
        "event": {
            "type": "app_mention",
            "channel": "C123",
            "user": "U123",
            "ts": "1793521000.000001",
            "text": "<@U999> Fix the export button",
            **event,
        },
    }


def signed(body, *, timestamp=None, secret=SECRET):
    timestamp = str(int(time.time()) if timestamp is None else timestamp)
    signature = hmac.new(
        secret.encode(), b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256
    ).hexdigest()
    return {"X-Slack-Request-Timestamp": timestamp, "X-Slack-Signature": "v0=" + signature}


def send(client, data, **sign_options):
    body = json.dumps(data).encode()
    return client.post(
        "/integrations/slack/events", content=body, headers=signed(body, **sign_options)
    )


def test_verified_mentions_map_threads_and_deduplicate_across_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("MOBILE_DEV_LOCAL_TEST_DRIVER", raising=False)
    configure(tmp_path, monkeypatch)
    app = create_app(UI)
    with TestClient(app) as client:
        challenge = send(client, {"type": "url_verification", "challenge": "verify-me"})
        assert challenge.status_code == 200 and challenge.text == "verify-me"
        assert send(client, payload()).status_code == 200
        assert send(client, payload()).status_code == 200
        assert (
            send(
                client,
                payload(
                    "Ev124",
                    thread_ts="1793521000.000001",
                    ts="1793521001.000002",
                    user="U456",
                    text="<@U999> Also handle empty exports",
                ),
            ).status_code
            == 200
        )
        assert send(client, payload("Ev125", ts="1793521002.000003")).status_code == 200
        state = app.state.store.snapshot()
        assert len(state["sessions"]) == 2 and len(state["jobs"]) == 3
        original = next(s for s in state["sessions"] if s["source"].endswith("1793521000.000001"))
        jobs = [j for j in state["jobs"] if j["session"] == original["id"]]
        assert len(jobs) == 2 and jobs[0]["prompt"] == "Fix the export button"
        assert original["owner"] == "slack:T123:U123"
        assert [job["requester"] for job in jobs] == ["slack:T123:U123", "slack:T123:U456"]
        assert jobs[0]["requirements"] == ["agent:claude", "platform:darwin", "simulator:ios"]
        assert send(client, payload()).json() == {"ok": True}
    restarted = create_app(UI)
    with TestClient(restarted) as client:
        assert send(client, payload()).status_code == 200
        assert len(restarted.state.store.snapshot()["jobs"]) == 3
        assert send(client, payload(text="<@U999> changed retry input")).status_code == 409


@pytest.mark.parametrize("label", ["Design review", "https://example.com/" + "x" * 150])
def test_slack_title_uses_link_label_before_length_limit(tmp_path, monkeypatch, label):
    configure(tmp_path, monkeypatch)
    prompt = "Review <https://example.com/" + "x" * 150 + "|" + label + ">"
    app = create_app(UI)
    with TestClient(app) as client:
        assert send(client, payload(text="<@U999> " + prompt)).status_code == 200
        state = app.state.store.snapshot()
        assert state["sessions"][0]["title"] == ("Review " + label)[:120]
        assert state["jobs"][0]["prompt"] == prompt


def test_direct_messages_start_sessions_and_thread_replies_continue_without_mentions(
    tmp_path, monkeypatch
):
    configure(tmp_path, monkeypatch)
    app = create_app(UI)
    first = payload(type="message", channel_type="im", channel="D123", text="Fix export")
    with TestClient(app) as client:
        assert send(client, first).status_code == 200
        assert send(client, first).status_code == 200  # Slack retries do not create another task.
        assert (
            send(
                client,
                payload(
                    "Ev124",
                    type="message",
                    channel_type="im",
                    channel="D123",
                    text="Also handle empty exports",
                    ts="1793521001.000002",
                    thread_ts="1793521000.000001",
                ),
            ).status_code
            == 200
        )
        assert (
            send(
                client,
                payload(
                    "Ev125",
                    type="message",
                    channel_type="im",
                    channel="D123",
                    text="Match this screenshot",
                    subtype="file_share",
                    files=[{"id": "F123"}],
                    ts="1793521002.000003",
                ),
            ).status_code
            == 200
        )
        state = app.state.store.snapshot()
        assert len(state["sessions"]) == 2 and len(state["jobs"]) == 3
        first_job = next(job for job in state["jobs"] if job["prompt"] == "Fix export")
        followup = next(job for job in state["jobs"] if job["prompt"].startswith("Also"))
        assert first_job["session"] == followup["session"]
        assert all(
            session["source"].startswith("slack:T123:D123:") for session in state["sessions"]
        )


@pytest.mark.parametrize(
    "change",
    [
        {"user": "U999"},
        {"bot_id": "B123"},
        {"subtype": "message_changed"},
        {"subtype": "message_deleted"},
        {"channel_type": "channel"},
        {"channel_type": "mpim"},
    ],
)
def test_direct_message_events_ignore_bots_edits_and_other_conversation_types(
    tmp_path, monkeypatch, change
):
    configure(tmp_path, monkeypatch)
    app = create_app(UI)
    event = dict(type="message", channel_type="im", channel="D123", text="Fix export") | change
    with TestClient(app) as client:
        assert send(client, payload(**event)).status_code == 200
        assert not app.state.store.snapshot()["jobs"]


@pytest.mark.parametrize(
    "change",
    [
        {"user": "U999"},
        {"bot_id": "B123"},
        {"subtype": "message_changed"},
        {"type": "message"},
        {"text": "No mention"},
        {"text": "<@U999> "},
        {"user": []},
        {"channel": {}},
    ],
)
def test_nonhuman_or_nonmention_events_do_not_start_jobs(tmp_path, monkeypatch, change):
    configure(tmp_path, monkeypatch)
    app = create_app(UI)
    with TestClient(app) as client:
        assert send(client, payload(**change)).status_code == 200
        assert app.state.store.snapshot()["jobs"] == []


def test_signature_wiring_body_limits_and_secret_rotation(tmp_path, monkeypatch):
    path = configure(tmp_path, monkeypatch)
    app = create_app(UI)
    with TestClient(app) as client:
        assert send(client, payload(), secret="wrong").status_code == 401
        assert (
            client.post(
                "/integrations/slack/events", content=b"x" * (slack.MAX_BODY + 1)
            ).status_code
            == 413
        )
        assert send(client, []).status_code == 400
        path.write_text(SECRET + "-rotated")
        assert send(client, payload()).status_code == 401
        assert send(client, payload(), secret=SECRET + "-rotated").status_code == 200
        path.unlink()
        assert send(client, payload()).status_code == 503
        assert len(app.state.store.snapshot()["jobs"]) == 1


@pytest.mark.parametrize("subtype", [None, "file_share"])
def test_human_file_mentions_work_without_user_or_channel_allowlists(
    tmp_path, monkeypatch, subtype
):
    configure(tmp_path, monkeypatch)
    with TestClient(create_app(UI)) as client:
        assert (
            send(
                client,
                payload(
                    user="U000",
                    channel="C000",
                    subtype=subtype,
                    files=[{"id": "F123"}],
                    text="<@U999> Match this screenshot",
                ),
            ).status_code
            == 200
        )
        jobs = client.app.state.store.snapshot()["jobs"]
        assert len(jobs) == 1 and jobs[0]["prompt"] == "Match this screenshot"
        with client.app.state.store.connect() as connection:
            assert (
                connection.execute(
                    "SELECT message_ts FROM slack_inputs WHERE job=%s", (jobs[0]["id"],)
                ).fetchone()["message_ts"]
                == "1793521000.000001"
            )


def test_configuration_closed_sessions_and_foreign_workspaces(tmp_path, monkeypatch):
    monkeypatch.delenv("MOBILE_DEV_SLACK_SIGNING_SECRET_PATH", raising=False)
    with TestClient(create_app(UI)) as client:
        assert send(client, payload()).status_code == 404
    configure(tmp_path, monkeypatch)
    app = create_app(UI)
    with TestClient(app) as client:
        for key in ("team_id", "api_app_id"):
            foreign = payload()
            foreign[key] = "FOREIGN"
            assert send(client, foreign).status_code == 200
        assert app.state.store.snapshot()["jobs"] == []
        assert send(client, payload()).status_code == 200
        session = app.state.store.snapshot()["sessions"][0]["id"]
        app.state.store.set_session_state(session, "closed")
        assert send(client, payload("Ev124", thread_ts="1793521000.000001")).status_code == 409
        assert app.state.store.snapshot()["sessions"][0]["state"] == "closed"


def test_simultaneous_redelivery_is_one_durable_job(tmp_path, monkeypatch):
    configure(tmp_path, monkeypatch)
    integration = slack.Slack.from_env(None, None)
    db = store.Store()
    body = json.dumps(payload()).encode()
    headers = signed(body)

    def deliver(_):
        integration.ingest(
            body, headers["X-Slack-Request-Timestamp"], headers["X-Slack-Signature"], db
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(deliver, range(16)))
    assert len(db.snapshot()["jobs"]) == 1
