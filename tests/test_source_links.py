"""Source navigation uses the provider's actual URL and existing session access."""

import httpx
import pytest
from app_support import create_app
from fastapi.testclient import TestClient
from google_test_support import google_login as google_login
from slack_sdk_support import Web
from test_linear_client import setup as setup

from mobile_dev import linear_client, slack_api, slack_replies, source_links


def test_slack_source_uses_permalink_api(tmp_path, monkeypatch):
    token = tmp_path / "slack-token"
    token.write_text("test-bot-token")
    config = slack_replies.Config(token, "T123", "A123", "U123", "https://mobile.example")
    monkeypatch.setattr(slack_replies.Config, "from_env", lambda: config)
    url = "https://example.slack.com/archives/C123/p1793521000000001"

    def handle(request):
        if request.url.path.endswith("auth.test"):
            return httpx.Response(200, json={"ok": True, "team_id": "T123", "user_id": "U123"})
        assert request.url.path.endswith("chat.getPermalink")
        assert request.method == "GET"
        assert dict(request.url.params) == {"channel": "C123", "message_ts": "1793521000.000001"}
        assert request.headers["Authorization"] == "Bearer test-bot-token"
        return httpx.Response(200, json={"ok": True, "permalink": url})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(slack_api, "WebClient", lambda **kwargs: Web(client))
        assert source_links.resolve("slack:T123:C123:1793521000.000001", client, None) == url
        with pytest.raises(source_links.Unavailable):
            source_links.resolve("slack:T456:C123:1793521000.000001", client, None)


@pytest.mark.parametrize(
    "url", ["https://linear.app/example/issue/APP-1/title", "https://bad.test/", None]
)
def test_linear_source_uses_verified_issue_url(setup, monkeypatch, url):
    monkeypatch.setattr(linear_client.Config, "from_env", lambda: setup.config)
    setup.behavior["result"] = {"url": url}
    source = (
        "linear:"
        + setup.config.organization
        + ":"
        + setup.config.client_id
        + ":"
        + "0" * 8
        + "-0000-0000-0000-000000000004"
    )
    if url and url.startswith("https://linear.app/"):
        assert source_links.resolve(source, setup.http, setup.sdk) == url
    else:
        with pytest.raises(source_links.Unavailable):
            source_links.resolve(source, setup.http, setup.sdk)


def test_source_redirect_requires_browser_access_and_handles_missing_session(monkeypatch):
    token = "test-ui-token-" + "a" * 24
    app = create_app(token)
    job = app.state.store.submit(
        "Issue", "owner", "linear:source", "Original input", "agent", "source"
    )
    calls = []

    def resolve(source, client, sdk):
        calls.append(source)
        return "https://linear.app/example/issue/APP-1"

    monkeypatch.setattr(source_links, "resolve", resolve)
    with TestClient(app) as client:
        path = f"/api/sessions/{job['session']}/source"
        assert client.get(path, follow_redirects=False).status_code == 401
        assert not calls
        assert client.post("/login", json={"token": token}).status_code == 200
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "https://linear.app/example/issue/APP-1"
        assert calls == ["linear:source"]
        assert client.get("/api/sessions/missing/source").status_code == 404


def test_work_domain_viewer_can_open_source_without_admin_access(google_login, monkeypatch):
    monkeypatch.setattr(
        source_links,
        "resolve",
        lambda source, client, sdk: "https://example.slack.com/archives/C123/p1",
    )
    with google_login.client() as client:
        job = client.app.state.store.submit(
            "Task", "owner", "slack:source", "Request", "agent", "seed"
        )
        headers = google_login.headers()
        assert client.get("/api/state", headers=headers).status_code == 403
        response = client.get(
            f"/api/sessions/{job['session']}/source", headers=headers, follow_redirects=False
        )
        assert response.status_code == 302


def test_dashboard_artifact_buttons_use_stored_artifacts_not_report_text(google_login):
    with google_login.client() as client:
        db = client.app.state.store
        job = db.submit("Task", "owner", "linear:source", "Request", "agent", "seed")
        with db.connect() as connection:
            connection.execute(
                "UPDATE jobs SET state='succeeded',summary='Needs a decision.',"
                "summary_outcome='completed',result='Invented PR https://bad.test/pr' WHERE id=%s",
                (job["id"],),
            )
        headers = google_login.headers()
        path = f"/api/preview-state?session={job['session']}"
        result = client.get(path, headers=headers).json()["jobs"][0]
        assert result["summary"] == "Needs a decision."
        assert result["links"] == []
        with db.connect() as connection:
            connection.execute(
                "UPDATE session_lifecycle SET pr_url='https://github.com/example/mobile-app/pull/42' "
                "WHERE session=%s",
                (job["session"],),
            )
        response = client.get(path, headers=headers).json()
        assert response["sessions"][0]["pr_url"] == "https://github.com/example/mobile-app/pull/42"
        assert response["jobs"][0]["links"] == []

        with db.connect() as connection:
            connection.execute(
                "UPDATE jobs SET summary_outcome='needs_input' WHERE id=%s", (job["id"],)
            )
        response = client.get(path, headers=headers).json()
        assert response["sessions"][0]["pr_url"] == "https://github.com/example/mobile-app/pull/42"
        assert response["jobs"][0]["links"] == []


def test_session_actions_and_recordings_cover_the_full_selected_history():
    token = "test-ui-token-" + "a" * 24
    app = create_app(token)
    db = app.state.store
    selected = [
        db.submit("Task", "owner", "selected", "Request", "agent", f"selected-{index}")
        for index in range(25)
    ]
    other = db.submit("Other", "owner", "other", "Request", "agent", "other")
    with db.connect() as connection:
        connection.execute(
            "UPDATE session_lifecycle SET pr_url='https://github.com/example/mobile-app/pull/42'"
        )
        for index, job in enumerate([*selected, other]):
            connection.execute(
                "INSERT INTO proofs(id,session,job,name,sha256,size,created,url) "
                "VALUES(%s,%s,%s,'preview.mp4',%s,10,%s,'https://media.example/preview.mp4')",
                (
                    f"{index + 1:032x}",
                    job["session"],
                    job["id"],
                    "a" * 64,
                    200 if job == other else index,
                ),
            )
        connection.execute(
            "INSERT INTO proofs(id,session,job,name,sha256,size,created,url) "
            "VALUES(%s,%s,%s,'newer.mp4',%s,10,100,'https://media.example/newer.mp4')",
            ("f" * 32, selected[0]["session"], selected[0]["id"], "b" * 64),
        )
    with TestClient(app) as client:
        client.post("/login", json={"token": token}).raise_for_status()
        overview = client.get("/api/state").json()
        assert all("links" not in job for job in overview["jobs"])
        for route in ("/api/state", "/api/preview-state"):
            for limit in (None, 40):
                params = {"session": selected[0]["session"]}
                if limit is not None:
                    params["history_limit"] = limit
                detail = client.get(route, params=params).json()
                session = next(
                    row for row in detail["sessions"] if row["id"] == selected[0]["session"]
                )
                assert session["pr_url"] == "https://github.com/example/mobile-app/pull/42"
                assert session["recording_url"] == "/recordings/session/" + selected[0]["session"]
                enriched = {job["id"]: job["links"] for job in detail["jobs"] if "links" in job}
                visible = selected[-(limit or 20) :]
                assert set(enriched) == {job["id"] for job in visible}
                for index, job in enumerate(selected):
                    if job not in visible:
                        continue
                    recording = "f" * 32 if index == 0 else f"{index + 1:032x}"
                    assert enriched[job["id"]] == [
                        {"label": "View recording", "url": "/recordings/" + recording}
                    ]
                assert other["id"] not in enriched
        for invalid in (
            "javascript:alert(1)",
            "https://github.com/other/repository/pull/42",
            "https://github.com/example/mobile-app/pull/42?redirect=unsafe",
        ):
            with db.connect() as connection:
                connection.execute("UPDATE session_lifecycle SET pr_url=%s", (invalid,))
            detail = client.get(f"/api/preview-state?session={selected[0]['session']}").json()
            assert detail["sessions"][0]["pr_url"] == ""
