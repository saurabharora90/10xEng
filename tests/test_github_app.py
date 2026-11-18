"""Exercise signing, GitHub scope validation, renewal, and API credential boundaries."""

import concurrent.futures
import datetime
import threading
import time
from types import SimpleNamespace

import device_test_support
import pytest
from app_support import FENCE, create_app
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from job_support import start_job

from mobile_dev import github_app, github_repository, provider_sdk, repository_config, store

WORKER = ""


@pytest.mark.parametrize("same_pr", [False, True])
def test_pr_updates_wait_only_for_the_same_pull_request(tmp_path, same_pr):
    entered, release, later_read = threading.Event(), threading.Event(), threading.Event()
    guard = threading.Lock()
    bodies, active, overlaps = {}, set(), []
    config = repository_config.load()
    sessions = {42: "a" * 32, 43: "b" * 32}

    def call(operation, **arguments):
        number = arguments["number"]
        if operation == "github.pull_request":
            if entered.is_set():
                later_read.set()
            with guard:
                body = bodies.get(number, "User description")
            return dict(
                number=number,
                state="open",
                draft=False,
                html_url=config.pull_url_prefix + str(number),
                user={"login": config.bot_login},
                head={
                    "ref": config.branch(sessions[number]),
                    "repo": {"full_name": config.repository},
                },
                base={"ref": config.base_branch, "repo": {"full_name": config.repository}},
                body=body,
            )
        assert operation == "github.update_description"
        with guard:
            if number in active:
                overlaps.append(number)
            active.add(number)
            first = not entered.is_set()
            if first:
                entered.set()
        try:
            if first:
                assert release.wait(5)
            with guard:
                bodies[number] = arguments["body"]
            return {"body": arguments["body"]}
        finally:
            with guard:
                active.discard(number)

    app = github_app.GitHubApp(
        github_app.Credentials("1", "2", tmp_path / "unused-key"),
        None,
        SimpleNamespace(call=call),
        config=config,
    )

    def update(number):
        return app.attach_session(
            sessions[number],
            "https://mobile.example",
            branch=config.branch(sessions[number]),
            number=number,
        )

    with concurrent.futures.ThreadPoolExecutor() as pool:
        first = pool.submit(update, 42)
        try:
            assert entered.wait(2)
            second = pool.submit(update, 42 if same_pr else 43)
            assert later_read.wait(2)
            if same_pr:
                with pytest.raises(concurrent.futures.TimeoutError):
                    second.result(timeout=0.1)
            else:
                assert second.result(timeout=2)[0] == 43
            assert not first.done()
        finally:
            release.set()
        assert first.result(timeout=2)[0] == 42
        assert second.result(timeout=2)[0] == (42 if same_pr else 43)
    assert overlaps == []


@pytest.fixture
def key(tmp_path):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "test.pem"
    path.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return path, private.public_key()


def token_body():
    return {
        "token": "ghs_test_credential",
        "expires_at": datetime.datetime.fromtimestamp(time.time() + 3600, datetime.UTC).isoformat(),
        "permissions": {"contents": "read", "metadata": "read"},
        "repositories": [{"full_name": "example/mobile-app"}],
    }


def test_disabled_configuration_and_missing_key(monkeypatch, tmp_path):
    for name in (
        "MOBILE_DEV_GITHUB_APP_ID",
        "MOBILE_DEV_GITHUB_INSTALLATION_ID",
        "MOBILE_DEV_GITHUB_KEY_PATH",
    ):
        monkeypatch.delenv(name, raising=False)
    assert github_app.GitHubApp.from_env(None, None) is None
    with TestClient(create_app("a" * 30)) as client:
        response = client.post(
            "/worker/github-token",
            headers={"Authorization": "Bearer " + WORKER, "x-mobile-dev-worker": "mac", **FENCE},
        )
        assert response.status_code == 503
    monkeypatch.setenv("MOBILE_DEV_GITHUB_APP_ID", "5558893")
    with pytest.raises(github_repository.GitHubAppError):
        github_app.GitHubApp.from_env(None, None)


def test_publishing_routes_require_live_lease_and_correct_job(key, monkeypatch):
    broker = github_app.GitHubApp(github_app.Credentials("1", "2", key[0]), None, None)
    scopes = []
    monkeypatch.setattr(github_app.GitHubApp, "from_env", lambda db, sdk: broker)
    monkeypatch.setattr(
        broker,
        "agent_token",
        lambda: (
            scopes.append("agent")
            or github_repository.ReadToken("test", "expiry", "example/mobile-app")
        ),
    )
    app = create_app("a" * 30, workers=("mac4",))
    db = app.state.store
    job = db.submit("title", "owner", "source", "publish", "agent", "first")
    claimed = start_job(db, "mac4", "test", ["agent"])
    headers = {"Authorization": "Bearer " + device_test_support.token("mac4"), **FENCE}
    body = {"worker": "mac4", "lease": claimed["lease"]}
    path = f"/worker/jobs/{job['id']}/github-token"
    with TestClient(app) as client:
        assert client.post(path, json=body).status_code == 401
        assert client.post(path, headers=headers, json=body | {"lease": "wrong"}).status_code == 409
        assert scopes == []
        assert (
            client.post(path, headers=headers, json=body).json()["branch"].endswith(job["session"])
        )
        assert scopes == ["agent"]

        db.finish(job["id"], "mac4", claimed["lease"], "cancelled", "")
        diagnostic = db.submit("title", "owner", "source", "check", "diagnostic", "second")
        claimed = start_job(db, "mac4", "test", ["diagnostic"])
        assert (
            client.post(
                f"/worker/jobs/{diagnostic['id']}/github-token",
                headers=headers,
                json={"worker": "mac4", "lease": claimed["lease"]},
            ).status_code
            == 409
        )

        db.finish(diagnostic["id"], "mac4", claimed["lease"], "succeeded", "")
        expired = db.submit("title", "owner", "source", "publish", "agent", "third")
        claimed = start_job(db, "mac4", "test", ["agent"])
        with db.connect() as conn:
            conn.execute("UPDATE jobs SET deadline=0 WHERE id=%s", (expired["id"],))
        assert (
            client.post(
                f"/worker/jobs/{expired['id']}/github-token",
                headers=headers,
                json={"worker": "mac4", "lease": claimed["lease"]},
            ).status_code
            == 409
        )

    assert len(scopes) == 1


def test_proof_retry_preserves_agent_draft_metadata_and_requires_existing_draft(monkeypatch):
    class GitHub:
        draft = {
            "number": 42,
            "state": "open",
            "title": "[example-app] Authored title",
            "body": "Authored validation",
            "html_url": "https://github.com/example/mobile-app/pull/42",
        }
        calls = []

        def pull_request(self, session, **options):
            self.calls.append((session, options))
            return self.draft.copy()

        def attach_session(self, session, public_url, **assignment):
            assert public_url == "https://mobile.example"

    github = GitHub()
    monkeypatch.setenv("MOBILE_DEV_PUBLIC_URL", "https://mobile.example")
    monkeypatch.setattr(github_app.GitHubApp, "from_env", lambda db, sdk: github)
    app = create_app("a" * 30)
    db = app.state.store
    agent = db.submit("display title", "owner", "source", "fix", "agent", "first")
    claimed = start_job(db, "mac", "test", ["agent"])
    db.finish(agent["id"], "mac", claimed["lease"], "succeeded", "done")
    retry = db.submit(
        "display title", "owner", "source", "retry proof", "publish", "retry", agent["session"]
    )
    claimed = start_job(db, "mac", "test", ["publish"])
    body = {"worker": "mac", "lease": claimed["lease"]}
    headers = {"Authorization": "Bearer " + WORKER, **FENCE}
    prefix = f"/worker/jobs/{retry['id']}"
    with TestClient(app) as client:
        check = client.post(prefix + "/publish-check", headers=headers, json=body)
        assert check.status_code == 200
        assert check.json()["pr"] == github.draft
        assert client.post(prefix + "/github-token", headers=headers, json=body).status_code == 409
        github.draft = {}
        assert client.post(prefix + "/publish-check", headers=headers, json=body).status_code == 409
        github.draft = {"state": "closed"}
        assert client.post(prefix + "/publish-check", headers=headers, json=body).status_code == 409


@pytest.mark.parametrize("operation", ["read_token", "pull_request", "update_description"])
def test_sdk_quota_survives_coordinator_restart_and_covers_all_operations(
    key, monkeypatch, operation
):
    clock = [time.time()]
    monkeypatch.setattr(github_app, "time", SimpleNamespace(time=lambda: clock[0]))
    calls = []

    def limited(name, **parameters):
        calls.append(name)
        raise provider_sdk.APIError("github", "rate_limited", 429, clock[0] + 120)

    db = store.Store()
    credentials = github_app.Credentials("1", "2", key[0])
    app = github_app.GitHubApp(credentials, db, SimpleNamespace(call=limited))
    with pytest.raises(github_repository.GitHubRateLimited):
        app.request(operation)
    assert len(calls) == 1

    def recovered(name, **parameters):
        calls.append(name)
        return {"token": "ghs_test", "expiresAt": "expiry"}

    restarted = github_app.GitHubApp(credentials, db, SimpleNamespace(call=recovered))
    for name in ("read_token", "create_comment", "update_comment"):
        with pytest.raises(github_repository.GitHubRateLimited):
            restarted.request(name)
    assert len(calls) == 1
    clock[0] += 121
    assert restarted.read_token().token == "ghs_test"
    assert len(calls) == 2


def test_read_credentials_endpoint_has_fixed_repository_and_sanitized_errors(key, monkeypatch):
    state, calls = {}, []

    def call(operation, **parameters):
        calls.append((operation, parameters))
        if state.get("failed"):
            raise provider_sdk.APIError("github", "credential_rejected", 403, 0)
        return {"token": "ghs_test", "expiresAt": "expiry"}

    monkeypatch.setattr(
        github_app.GitHubApp,
        "from_env",
        lambda db, sdk: github_app.GitHubApp(
            github_app.Credentials("1", "2", key[0]), db, SimpleNamespace(call=call)
        ),
    )
    with TestClient(create_app("a" * 30)) as client:
        headers = {"Authorization": "Bearer " + WORKER, "x-mobile-dev-worker": "mac"}
        assert client.post("/worker/github-token").status_code == 401
        result = client.post("/worker/github-token", headers=headers)
        assert result.status_code == 200
        assert result.json()["repository"] == "example/mobile-app"
        assert result.headers["Cache-Control"] == "no-store"
        assert calls[-1][1]["config"]["repo"] == "mobile-app"
        state["failed"] = True
        failed = client.post("/worker/github-token", headers=headers)
        assert failed.status_code == 502 and "ghs_test" not in failed.text
