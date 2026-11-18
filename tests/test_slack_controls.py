"""Signed Slack buttons exercise real reply bindings, grants and cancellation leases."""

import copy
import json
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest
import test_linear as linear_tests
import test_slack as slack_tests
from google_test_support import google_login as google_login
from slack_sdk_support import Web
from test_ui_access import ADMIN, ALICE

from mobile_dev import slack_api, slack_replies

LABELS = ["agent:claude", "platform:darwin", "simulator:ios"]


@pytest.fixture
def controls(google_login, request):
    google_login.monkeypatch.setenv(
        "MOBILE_DEV_DATABASE_URL", request.getfixturevalue("database_url")
    )
    slack_tests.configure(google_login.path, google_login.monkeypatch)
    google_login.monkeypatch.delenv("MOBILE_DEV_LOCAL_TEST_DRIVER", raising=False)
    token = google_login.path / "bot-token"
    token.write_text("xoxb-test-token")
    config = slack_replies.Config(token, "T123", "A123", "U999", "https://mobile.example")
    clock = [1000.0]
    google_login.monkeypatch.setattr(slack_replies, "time", SimpleNamespace(time=lambda: clock[0]))
    calls = []

    def handle(request):
        calls.append(request)
        if request.url.path.endswith("auth.test"):
            return httpx.Response(200, json={"ok": True, "team_id": "T123", "user_id": "U999"})
        assert request.url.host == "slack.com"
        return httpx.Response(200, json={"ok": True, "channel": "C123", "ts": "1793521000.000099"})

    with (
        google_login.client() as client,
        httpx.Client(transport=httpx.MockTransport(handle)) as outbound,
    ):
        assert slack_tests.send(client, slack_tests.payload()).status_code == 200
        db = client.app.state.store
        job = db.snapshot()["jobs"][0]
        delivery = slack_replies.Delivery(db, config, slack_api.Client(config, web=Web(outbound)))
        assert delivery.step(job["session"])
        # Legacy custom Stop must no longer be accepted.
        action = {
            "type": "button",
            "action_id": "mobile_dev_cancel",
            "value": job["id"],
            "block_id": "mobile_dev_cancel:" + job["id"] + ":" + "a" * 16,
            "action_ts": "1793521001.000001",
        }
        payload = {
            "type": "block_actions",
            "team": {"id": "T123"},
            "api_app_id": "A123",
            "user": {"id": "U123"},
            "container": {
                "type": "message",
                "channel_id": "C123",
                "message_ts": "1793521000.000099",
                "is_ephemeral": False,
            },
            "message": {"user": "U999", "ts": "1793521000.000099"},
            "actions": [action],
            "response_url": "https://untrusted.invalid/do-not-call",
        }
        yield SimpleNamespace(
            client=client,
            db=db,
            job=job,
            payload=payload,
            delivery=delivery,
            calls=calls,
            clock=clock,
            google_login=google_login,
        )


def click(client, payload, *, raw=None, **signature_options):
    body = raw if raw is not None else urlencode({"payload": json.dumps(payload)}).encode()
    return client.post(
        "/integrations/slack/events",
        content=body,
        headers={
            **slack_tests.signed(body, **signature_options),
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        },
    )


def test_removed_custom_stop_button_cannot_cancel(controls):
    s = controls
    assert click(s.client, s.payload).status_code == 400
    assert s.db.snapshot()["jobs"][0]["state"] == "queued"


@pytest.mark.parametrize("access", ["read", "deny"])
def test_linked_linear_grants_block_followups_and_stop(google_login, access):
    linear_tests.configure(google_login.path, google_login.monkeypatch)
    with google_login.client() as client:
        assert linear_tests.send(client, linear_tests.payload()).status_code == 200
        job = client.app.state.store.snapshot()["jobs"][0]
        assert (
            client.post(
                "/api/access/bindings",
                headers=google_login.headers(ADMIN),
                json={
                    "alias": f"linear:{linear_tests.uid(1)}:{linear_tests.uid(5)}",
                    "email": ALICE,
                },
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/sessions/{job['session']}/access",
                headers=google_login.headers(ADMIN),
                json={"email": ALICE, "access": access},
            ).status_code
            == 200
        )
        assert (
            linear_tests.send(client, linear_tests.payload("prompted", second=2)).status_code == 403
        )
        assert (
            linear_tests.send(
                client, linear_tests.payload("prompted", activity=32, second=3, signal="stop")
            ).status_code
            == 403
        )
        jobs = client.app.state.store.snapshot()["jobs"]
        assert len(jobs) == 1 and jobs[0]["state"] == "queued"


@pytest.mark.parametrize("action", ["mobile_dev_open_pr", "mobile_dev_open_recording"])
def test_link_buttons_acknowledge_without_changing_the_task(controls, action):
    s = controls
    payload = copy.deepcopy(s.payload)
    payload["actions"] = [{"type": "button", "action_id": action}]
    before = len(s.calls)
    assert click(s.client, payload).status_code == 200
    assert s.db.snapshot()["jobs"][0]["state"] == "queued"
    assert len(s.calls) == before


@pytest.mark.parametrize("action", ["mobile_dev_open_session", "mobile_dev_open_simulator"])
def test_removed_link_buttons_are_rejected(controls, action):
    payload = copy.deepcopy(controls.payload)
    payload["actions"] = [{"type": "button", "action_id": action}]
    assert click(controls.client, payload).status_code == 400


def test_interactions_require_valid_signatures(controls):
    assert click(controls.client, controls.payload, secret="wrong-secret").status_code == 401
    assert click(controls.client, controls.payload, timestamp=1).status_code == 401
