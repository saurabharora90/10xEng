"""Dashboard API access, bounded history and task-state behavior."""

import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import uvicorn
from app_support import create_app
from fastapi.testclient import TestClient
from google_test_support import google_login as google_login
from job_support import start_job
from test_ui_access import ADMIN

from mobile_dev import dispatch


def test_dashboard_renders_canonical_markdown_and_removes_active_content(tmp_path):
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        installed = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        chrome = str(installed) if installed.exists() else None
    if not chrome:
        pytest.skip("Chrome or Chromium is required for dashboard rendering checks")
    static = Path(__file__).parents[1] / "mobile_dev/static"
    session, job = "a" * 32, "b" * 32
    response = (
        "## Main finding\n\nThe **complete answer** follows.\n\n"
        "| Platform | Change |\n| --- | --- |\n| Android | -3% |\n\n"
        "```python\nprint('<safe>')\n```\n\n"
        "- Supporting evidence\n\n[Source](https://example.com/evidence)\n\n"
        "[Unsafe](javascript:window.injected=true)\n\n"
        '<img src="https://example.com/tracker" onerror="window.injected=true">\n'
        "<script>window.injected=true</script>\n"
        '<form action="/api/jobs/cancel"><input name="token"></form>\n\n'
        + "Supporting analysis. " * 1000
        + "\n\nFinal detail retained."
    )
    snapshot = {
        "sessions": [
            {
                "id": session,
                "provider": "slack",
                "title": (
                    "Analysis <https://example.com/analysis|Analysis & findings> "
                    "<https://example.com/x|https://example.com/x"
                ),
                "state": "open",
                "created": 1,
            }
        ],
        "jobs": [
            {
                "id": job,
                "session": session,
                "prompt": "Analyze the data",
                "requester": "slack:T123:U123",
                "state": "succeeded",
                "result": response,
                "summary": "Fallback summary should not appear",
                "summary_outcome": "completed",
                "created": 1,
            }
        ],
        "events": [
            {"id": 1, "session": session, "job": job, "at": 1, "message": "[activity] Reading data"}
        ],
        "coordinator": {"version": "v1.2.3", "commit": "a" * 40},
        "workers": [{"id": "mac", "version": "v1.2.2", "commit": "b" * 40}, {"id": "old"}],
    }
    page = (static / "index.html").read_text().replace('data-page="preview"', 'data-page="admin"')
    for asset in ("style.css", "live.js", "marked.umd.js", "purify.min.js", "app.js"):
        page = page.replace("/static/" + asset, (static / asset).as_uri())
    fixture = json.dumps(snapshot).replace("<", "\\u003c")
    setup = (
        "<script>window.fetch=async(path)=>({ok:true,json:async()=>"
        "path.includes('/requesters') ? {"
        + json.dumps(job)
        + ": 'Alex <img onerror=unsafe>'} : ("
        + fixture
        + ")});</script>"
    )
    checks = """
<script>
window.addEventListener('load',()=>setTimeout(()=>{
  const answer=document.querySelector('.response-content');
  const result={
    coordinator:document.querySelector('#coordinator-version')?.textContent,
    versions:Array.from(document.querySelectorAll('.worker-build'),el=>el.textContent),
    visible:Boolean(answer && !answer.closest('details')),
    table:answer?.querySelector('tbody td')?.textContent,
    code:answer?.querySelector('pre code')?.textContent,
    list:answer?.querySelector('li')?.textContent,
    citation:answer?.querySelector('a[href="https://example.com/evidence"]')?.textContent,
    complete:answer?.textContent.includes('Final detail retained.'),
    fallback:answer?.textContent.includes('Fallback summary should not appear'),
    active:answer?.querySelector('script,img,form,input,[onerror],a[href^="javascript:"]')!==null,
    injected:Boolean(window.injected),
    logs:document.querySelector('#activity-log')?.textContent.includes('Reading data'),
    requester:document.querySelector('.message.requester .message-heading')?.textContent,
    copies:document.querySelectorAll('.response-content').length,
    title:document.querySelector('.detail-heading h2')?.textContent,
    listTitle:document.querySelector('.session strong')?.textContent,
    titleElements:document.querySelector('.session strong')?.children.length,
  };
  const output=document.createElement('output');output.id='render-check';
  output.textContent=JSON.stringify(result);document.body.appendChild(output);
},0));
</script>
"""
    fixture_path = tmp_path / "dashboard.html"
    fixture_path.write_text(page.replace("</head>", setup + "</head>") + checks)
    rendered = subprocess.run(
        [
            chrome,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-background-networking",
            "--allow-file-access-from-files",
            "--no-first-run",
            "--no-default-browser-check",
            "--user-data-dir=" + str(tmp_path / "chrome"),
            "--virtual-time-budget=2000",
            "--dump-dom",
            fixture_path.as_uri() + "#session=" + session,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rendered.returncode == 0, rendered.stderr
    match = re.search(r'<output id="render-check">(.*?)</output>', rendered.stdout, re.S)
    assert match is not None, rendered.stdout + rendered.stderr
    checks = json.loads(html.unescape(match[1]))
    assert checks.pop("requester").startswith("Alex <img onerror=unsafe>via Slack")
    assert checks == {
        "coordinator": "Coordinator v1.2.3 · aaaaaaaa",
        "versions": ["Worker v1.2.2 · bbbbbbbb", "Worker version unknown"],
        "visible": True,
        "table": "Android",
        "code": "print('<safe>')\n",
        "list": "Supporting evidence",
        "citation": "Source",
        "complete": True,
        "fallback": False,
        "active": False,
        "injected": False,
        "logs": True,
        "copies": 1,
        "title": "Analysis Analysis & findings https://example.com/x",
        "listTitle": "Analysis Analysis & findings https://example.com/x",
        "titleElements": 0,
    }


@pytest.mark.parametrize("setting", [None, "0", "true", "1"])
def test_local_submission_api_requires_opt_in(monkeypatch, setting):
    monkeypatch.delenv("MOBILE_DEV_LOCAL_TEST_DRIVER", raising=False)
    if setting is not None:
        monkeypatch.setenv("MOBILE_DEV_LOCAL_TEST_DRIVER", setting)
    enabled = setting == "1"
    token = "local-test-" + "a" * 30
    with TestClient(create_app(token)) as client:
        assert client.post("/login", json={"token": token}).status_code == 200
        assert client.get("/api/state").json()["features"]["local_test_driver"] == enabled
        response = client.post(
            "/api/requests",
            json={"source": "test", "prompt": "test", "request_key": "test"},
        )
        assert response.status_code == (200 if enabled else 403)
        assert len(client.app.state.store.snapshot()["jobs"]) == int(enabled)


def test_cloud_run_cannot_enable_local_driver_and_keeps_session_controls(
    monkeypatch, database_url, google_login
):
    monkeypatch.setenv("MOBILE_DEV_DATABASE_URL", database_url)
    monkeypatch.setattr(dispatch.Dispatch, "from_env", lambda db: None)
    monkeypatch.setenv("K_SERVICE", "mobile-dev-api")
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    for key, value in {
        "MOBILE_DEV_PUBSUB_PROJECT": "example-project",
        "MOBILE_DEV_PUBSUB_TOPIC": "mobile-dev-new-sessions",
        "MOBILE_DEV_PUBSUB_SUBSCRIPTION": "mobile-dev-assigned-sessions",
        "MOBILE_DEV_PUBSUB_REGION": "us-central1",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("MOBILE_DEV_LOCAL_TEST_DRIVER", "1")
    token = "local-test-" + "a" * 30
    app = create_app(token)
    job = app.state.store.submit("title", "owner", "provider", "task", "diagnostic", "seed")
    config = uvicorn.Config(app)
    config.load()
    origin = "https://testserver"
    with TestClient(
        config.loaded_app,
        base_url="http://testserver",
        client=("10.0.0.10", 12345),
        headers={**google_login.headers(ADMIN), "Origin": origin, "X-Forwarded-Proto": "https"},
    ) as client:
        snapshot = client.get("/api/state").json()
        assert not snapshot["features"]["local_test_driver"]
        assert snapshot["sessions"][0]["id"] == job["session"]
        for fields in ({}, {"session_id": job["session"]}):
            assert (
                client.post(
                    "/api/requests",
                    json={"source": "test", "prompt": "test", "request_key": "test", **fields},
                ).status_code
                == 403
            )
        assert (
            client.post(
                f"/api/sessions/{job['session']}/context", json={"instructions": "changed"}
            ).status_code
            == 403
        )
        assert len(app.state.store.snapshot()["jobs"]) == 1
        assert (
            client.post(
                f"/api/jobs/{job['id']}/cancel",
                json={},
                headers={"Origin": "https://evil.example"},
            ).status_code
            == 403
        )
        assert client.post(f"/api/jobs/{job['id']}/cancel", json={}).status_code == 200
        assert (
            client.post(f"/api/sessions/{job['session']}", json={"state": "closed"}).status_code
            == 200
        )


def test_dashboard_api_requires_authentication_and_admin_access(google_login):
    with google_login.client() as client:
        assert client.get("/api/state").status_code == 401
        assert client.get("/api/state", headers=google_login.headers()).status_code == 403
        assert client.get("/api/state", headers=google_login.headers(ADMIN)).status_code == 200
        assert (
            client.get("/api/preview-state", headers=google_login.headers()).json()["sessions"]
            == []
        )


def test_admin_history_is_bounded_and_expands_only_on_request():
    token = "a" * 32
    app = create_app(token)
    db = app.state.store
    sessions = []
    for index in range(5):
        sessions.append(
            db.submit(
                "Task", "owner", f"history:{index}", "request", "diagnostic", f"first:{index}"
            )
        )
    selected = sessions[0]["session"]
    older = sessions[0]["id"]
    for index in range(3):
        db.submit(
            "Task", "owner", "history:0", "follow-up", "diagnostic", f"follow:{index}", selected
        )
    with TestClient(app) as client:
        headers = {"Authorization": "Bearer " + token}
        response = client.get(
            "/api/state",
            params={"session": selected, "session_limit": 2, "history_limit": 2},
            headers=headers,
        )
        assert response.status_code == 200
        state = response.json()
        assert len(state["sessions"]) == 3  # Recent two plus the explicitly selected older session.
        assert len([job for job in state["jobs"] if job["session"] == selected]) == 2
        assert older not in {job["id"] for job in state["jobs"]}
        expanded = client.get(
            "/api/state",
            params={"session": selected, "session_limit": 5, "history_limit": 10},
            headers=headers,
        ).json()
        assert len(expanded["sessions"]) == 5
        assert older in {job["id"] for job in expanded["jobs"]}
        assert expanded["queued_count"] == 8 and expanded["active_work"]


def test_admin_source_link_resolves_an_older_session_before_history_is_bounded():
    token = "a" * 32
    app = create_app(token)
    db = app.state.store
    original = db.submit("Older", "owner", "old:source", "original", "diagnostic", "old")
    db.submit(
        "Older", "owner", "old:source", "follow-up", "diagnostic", "follow", original["session"]
    )
    for index in range(3):
        db.submit("Newer", "owner", f"new:{index}", "request", "diagnostic", f"new:{index}")
    with db.connect() as connection:
        connection.execute(
            "UPDATE session_lifecycle SET pr_url=%s WHERE session=%s",
            ("https://github.com/example/mobile-app/pull/42", original["session"]),
        )
    with TestClient(app) as client:
        state = client.get(
            "/api/state",
            params={"source": "old:source", "session_limit": 1},
            headers={"Authorization": "Bearer " + token},
        ).json()
        selected = next(
            session for session in state["sessions"] if session["id"] == original["session"]
        )
        assert selected["pr_url"].endswith("/42")
        assert len([job for job in state["jobs"] if job["session"] == original["session"]]) == 2


def test_interrupted_recovery_remains_active_dashboard_work():
    token = "a" * 32
    app = create_app(token)
    job = app.state.store.submit("Task", "owner", "recovery", "request", "diagnostic", "recovery")
    start_job(app.state.store, "mac", "test")
    with app.state.store.connect() as connection:
        connection.execute("UPDATE jobs SET state='interrupted' WHERE id=%s", (job["id"],))
    with TestClient(app) as client:
        state = client.get("/api/state", headers={"Authorization": "Bearer " + token}).json()
        assert state["active_work"] and state["jobs"][0]["state"] == "interrupted"


@pytest.mark.parametrize("enrichment", [False, True])
def test_public_activity_includes_work_outside_visible_history(google_login, enrichment):
    with google_login.client() as client:
        headers = google_login.headers()
        response = client.post(
            "/api/requests",
            headers=headers,
            json={"source": "old-work", "prompt": "Task", "kind": "agent", "request_key": "old"},
        )
        response.raise_for_status()
        first = response.json()
        db = client.app.state.store
        job = start_job(
            db,
            "mac",
            "test",
            capability_labels=["platform:darwin", "agent:claude", "simulator:ios"],
        )
        if enrichment:
            db.finish(job["id"], "mac", job["lease"], "succeeded", "Done", enrichment_pending=True)
        source = db.snapshot()["sessions"][0]["source"]
        for index in range(20):
            recent = db.submit(
                "Task",
                "owner",
                source,
                "Follow-up",
                "diagnostic",
                f"recent:{index}",
                first["session"],
            )
            db.cancel(recent["id"])
        path = "/api/preview-state?session=" + first["session"]
        state = client.get(path, headers=headers).json()
        assert not state["viewer"]["admin"]
        assert len(state["jobs"]) == 20 and all(
            item["state"] == "cancelled" for item in state["jobs"]
        )
        assert first["id"] not in {item["id"] for item in state["jobs"]}
        assert state["active_work"]
        if enrichment:
            db.enrich(job["id"], "mac", job["lease"], "Done", "Finished.", "completed")
        else:
            db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
        assert not client.get(path, headers=headers).json()["active_work"]
