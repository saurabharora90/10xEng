"""Slack input reads use mocked HTTP and real durable coordinator/worker boundaries."""

import base64
import json
from types import SimpleNamespace

import device_test_support
import httpx
import pytest
import test_slack as slack_tests
from app_support import FENCE, create_app
from fastapi.testclient import TestClient
from job_support import start_job
from slack_sdk_support import Web

from mobile_dev import slack_api, slack_context, slack_replies


@pytest.fixture
def reader(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("xoxb-private-test")
    config = SimpleNamespace(token_path=token, team="T123", bot="U999")
    calls = []
    root, trigger = "1793521000.000001", "1793521001.000002"
    file = {
        "id": "F123",
        "name": "../../screenshot.png",
        "url_private": "https://files.slack.com/files-pri/T123-F123/image.png",
    }
    pages = [
        {
            "ok": True,
            "messages": [
                {"ts": root, "user": "U000", "text": "Original discussion", "files": [file]}
            ],
            "has_more": True,
            "response_metadata": {"next_cursor": "page2"},
        },
        {
            "ok": True,
            "messages": [
                {"ts": trigger, "user": "U456", "text": "<@U999> fix this", "files": [file]},
                {"ts": "1793521002.000003", "text": "future message", "files": [{"id": "F999"}]},
            ],
        },
    ]
    behavior = {
        "identity": {"ok": True, "team_id": "T123", "user_id": "U999"},
        "file": file,
        "pages": pages,
        "content": b"\x89PNG\r\n\x1a\nimage",
        "download_status": 200,
    }

    def handle(request):
        calls.append(request)
        assert request.headers["Authorization"] == "Bearer xoxb-private-test"
        if request.url.path.endswith("auth.test"):
            return httpx.Response(200, json=behavior["identity"])
        if request.url.path.endswith("conversations.replies"):
            assert request.method == "GET"
            assert request.url.params["latest"] == trigger
            index = 1 if request.url.params.get("cursor") else 0
            return httpx.Response(200, json=behavior["pages"][index])
        if request.url.path.endswith("files.info"):
            assert request.method == "GET"
            assert request.url.params["file"] in ("F123", "F456")
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "file": {**behavior["file"], "id": request.url.params["file"]},
                },
            )
        assert request.url.host == "files.slack.com"
        return httpx.Response(
            behavior["download_status"],
            content=behavior["content"],
            headers={"location": "https://untrusted.example/steal"},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(slack_api, "WebClient", lambda **kwargs: Web(client))
        yield SimpleNamespace(
            reader=slack_context.Reader(config, client),
            handle=handle,
            config=config,
            calls=calls,
            behavior=behavior,
            root=root,
            trigger=trigger,
        )


def test_paginated_thread_and_deduplicated_attachments_materialize_outside_checkout(
    reader, tmp_path
):
    s = reader
    payload = s.reader.fetch("C000", s.root, s.trigger)
    assert [m["text"] for m in payload["thread"]] == ["Original discussion", "<@U999> fix this"]
    assert len(payload["files"]) == 1
    paths = tmp_path / "private-inputs"
    context = slack_context.materialize(payload, paths)
    assert str(paths / "thread.json") in context
    attachment = paths / payload["files"][0]["name"]
    assert attachment.read_bytes() == s.behavior["content"]
    assert attachment.stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / "screenshot.png").exists()
    assert "xoxb" not in json.dumps(payload) + context
    assert len(s.calls) == 5


@pytest.mark.parametrize(
    "url",
    [
        "https://attacker.example/steal",
        "http://files.slack.com/files-pri/F123",
        "https://files.slack.com@attacker.example/files-pri/F123",
        "https://files.slack.com:444/files-pri/F123",
        "https://slack.com/api/auth.test",
    ],
)
def test_untrusted_file_urls_never_receive_credentials(reader, url):
    reader.behavior["file"] = {**reader.behavior["file"], "url_private": url}
    with pytest.raises(slack_context.Unavailable, match="Slack-hosted"):
        reader.reader.fetch("C123", reader.root, reader.trigger)
    assert all(request.url.host == "slack.com" for request in reader.calls)


def test_redirects_are_not_followed(reader):
    reader.behavior["download_status"] = 302
    with pytest.raises(slack_context.Unavailable, match="download failed"):
        reader.reader.fetch("C123", reader.root, reader.trigger)
    assert reader.calls[-1].url.host == "files.slack.com"


@pytest.mark.parametrize(
    "failure", ["identity", "scope", "pagination", "missing_trigger", "file_size", "remote"]
)
def test_context_failures_are_explicit_and_sanitized(reader, monkeypatch, failure):
    s = reader
    if failure == "identity":
        s.behavior["identity"]["team_id"] = "TOTHER"
    elif failure == "scope":
        s.behavior["pages"][0] = {"ok": False, "error": "missing_scope", "private": "secret"}
    elif failure == "pagination":
        s.behavior["pages"][1]["response_metadata"] = {"next_cursor": "page2"}
    elif failure == "missing_trigger":
        s.behavior["pages"][1]["messages"] = []
    elif failure == "file_size":
        monkeypatch.setattr(slack_context, "MAX_FILE_BYTES", 1)
    else:
        s.behavior["file"]["is_external"] = True
    with pytest.raises(
        slack_api.IdentityConflict if failure == "identity" else slack_context.Unavailable
    ) as error:
        s.reader.fetch("C123", s.root, s.trigger)
    assert "secret" not in str(error.value) and "xoxb" not in str(error.value)


def test_materialize_rejects_path_traversal(tmp_path):
    with pytest.raises(ValueError, match="filename"):
        slack_context.materialize(
            {
                "thread": [],
                "files": [{"name": "../../outside", "content": base64.b64encode(b"bad").decode()}],
            },
            tmp_path / "inputs",
        )
    assert not (tmp_path / "outside").exists()


def test_rich_block_and_legacy_attachment_links_reach_agent(reader, tmp_path):
    screenshot = "https://storage.cloud.google.com/example-bucket/user/screenshot.jpg"
    logs = "https://console.cloud.google.com/logs/query;query=example"
    message = reader.behavior["pages"][0]["messages"][0]
    message["blocks"] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": f"<{screenshot}|Screenshot 1>"}}
    ]
    message["attachments"] = [{"text": f"<{logs}|Session Logs>"}]
    payload = reader.reader.fetch("C000", reader.root, reader.trigger)
    slack_context.materialize(payload, tmp_path / "inputs")
    retained = (tmp_path / "inputs/thread.json").read_text()
    assert screenshot in retained and logs in retained
    assert all(request.url.host in ("slack.com", "files.slack.com") for request in reader.calls)


@pytest.mark.parametrize("large_files", [False, True])
def test_worker_route_checks_lease_fetches_context_and_reports_input_errors(
    reader, tmp_path, monkeypatch, large_files
):
    if large_files:
        reader.behavior["content"] = b"x" * slack_context.MAX_FILE_BYTES
        reader.behavior["pages"][0]["messages"][0]["files"].append({"id": "F456"})
    slack_tests.configure(tmp_path, monkeypatch)
    monkeypatch.setenv("MOBILE_DEV_PUBLIC_URL", "https://mobile.example")
    # Mock only external network I/O. TestClient uses its own ASGI transport.
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda _self, request: reader.handle(request)
    )
    app = create_app(slack_tests.UI)
    # Avoid the unrelated outbound background delivery loop in this route test.
    with TestClient(app) as client:
        monkeypatch.setenv("MOBILE_DEV_SLACK_BOT_TOKEN_PATH", str(reader.config.token_path))
        assert (
            slack_tests.send(
                client,
                slack_tests.payload(
                    user="U000",
                    channel="C000",
                    thread_ts=reader.root,
                    ts=reader.trigger,
                    subtype="file_share",
                    files=[{"id": "F123"}],
                ),
            ).status_code
            == 200
        )
        assert len(app.state.store.snapshot()["jobs"]) == 1
        job = start_job(
            app.state.store,
            "mac",
            "test",
            capability_labels=["agent:claude", "platform:darwin", "simulator:ios"],
        )
        headers = {"Authorization": "Bearer " + device_test_support.token("mac"), **FENCE}
        body = {"worker": "mac", "lease": job["lease"]}
        path = f"/worker/jobs/{job['id']}/slack-inputs"
        before = len(reader.calls)
        assert (
            client.post(path, json={**body, "lease": "wrong"}, headers=headers).status_code == 409
        )
        assert len(reader.calls) == before
        monkeypatch.delenv("MOBILE_DEV_SLACK_BOT_TOKEN_PATH")
        assert client.post(path, json=body, headers=headers).status_code == 503
        monkeypatch.setenv("MOBILE_DEV_SLACK_BOT_TOKEN_PATH", str(reader.config.token_path))
        response = client.post(path, json=body, headers=headers)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert len(response.json()["thread"]) == 2
        assert len(response.content) < 32 * 1024 * 1024
        if large_files:
            assert (
                sum(len(base64.b64decode(file["content"])) for file in response.json()["files"])
                == slack_context.MAX_TOTAL_BYTES
            )
        reader.behavior["pages"][0] = {"ok": False, "error": "missing_scope"}
        response = client.post(path, json=body, headers=headers)
        assert response.status_code == 422
        app.state.store.finish(
            job["id"], "mac", job["lease"], "failed", "raw private failure must not appear"
        )
        with httpx.Client(transport=httpx.MockTransport(reader.handle)) as http:
            delivery = slack_replies.Delivery(
                app.state.store,
                slack_replies.Config.from_env(),
                slack_api.Client(slack_replies.Config.from_env(), web=Web(http)),
            )
            item = delivery.claim(job["session"])
            if item["phase"] == "status":
                delivery.finish(item, "delivered", timestamp="1793521000.000099")
                with app.state.store.connect() as connection:
                    connection.execute("UPDATE slack_delivery_limits SET next_at=0")
                item = delivery.claim(job["session"])
            assert item["phase"] == "completion"
        assert "missing_scope" in item["text"]
        assert "raw private failure" not in item["text"]
