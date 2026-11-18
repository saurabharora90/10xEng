"""Cloud Run configuration, mounted secrets, and signed provider integration."""

import json
import os
import time
import urllib.parse
import uuid
from pathlib import Path
from types import SimpleNamespace

import device_test_support
import httpx
import pytest
import test_linear as linear_tests
import test_slack as slack_tests
import yaml
from app_support import FENCE, seed_instance
from fastapi.testclient import TestClient
from google_test_support import google_login as google_login
from job_support import start_job
from slack_sdk_support import Web
from test_dispatch_pubsub import emulator as emulator
from test_github_app import key as key

from mobile_dev import (
    dispatch,
    github_app,
    linear_client,
    linear_replies,
    provider_sdk,
    replies,
    runtime_config,
    server,
    slack_api,
    slack_replies,
    store,
)

ROOT = Path(__file__).parents[1]


def configuration():
    document = yaml.safe_load((ROOT / "tests/fixtures/config/cloud-run-api.yaml").read_text())
    spec = document["spec"]["template"]["spec"]
    api = next(row for row in spec["containers"] if row["name"] == "api")
    return spec, api


def materialize(tmp_path, secrets, *, spec=None, container_name="api"):
    """Model Secret Manager files; return host paths and their declared container targets."""
    secrets = {
        "mobile-dev-cloud-reads": (ROOT / "tests/fixtures/config/cloud-reads.json").read_bytes(),
        **secrets,
    }
    if spec is None:
        spec, _ = configuration()
    api = next(row for row in spec["containers"] if row["name"] == container_name)
    volumes = {row["name"]: row["secret"] for row in spec["volumes"]}
    mounts = {}
    for mount in api["volumeMounts"]:
        volume = volumes[mount["name"]]
        for item in volume["items"]:
            content = secrets[volume["secretName"]]
            path = tmp_path / mount["name"] / item["path"]
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            path.write_bytes(content)
            path.chmod(item.get("mode", volume.get("defaultMode", 0o444)))
            mounts[str(Path(mount["mountPath"]) / item["path"])] = path
    return mounts


def configure_environment(monkeypatch, container, secrets, mounts):
    for row in container["env"]:
        if "valueFrom" in row:
            name = row["valueFrom"]["secretKeyRef"]["name"]
            if name not in secrets:
                monkeypatch.delenv(row["name"], raising=False)
                continue
            value = secrets[name].decode()
        else:
            value = str(mounts.get(row["value"], row["value"]))
        monkeypatch.setenv(row["name"], value)


def test_yaml_secrets_support_git_and_leased_claude_credentials(
    tmp_path, monkeypatch, key, request
):
    spec, api = configuration()
    secrets = {
        "mobile-dev-github-app-key": key[0].read_bytes(),
        "mobile-dev-claude-oauth": b"sk-ant-oat01-synthetic-deployment-token\n",
    }
    mounts = materialize(tmp_path, secrets)
    database = request.getfixturevalue("database_url")
    secrets["mobile-dev-database-url"] = database.encode()
    monkeypatch.setenv("K_SERVICE", "mobile-dev-api")
    configure_environment(monkeypatch, api, secrets, mounts)

    seen = []
    factory = github_app.GitHubApp.from_env

    def github(operation, **parameters):
        assert operation == "github.read_token"
        assert Path(parameters["config"]["keyPath"]).read_bytes() == key[0].read_bytes()
        seen.append(operation)
        return {"token": "ghs_test_credential", "expiresAt": "expiry"}

    monkeypatch.setattr(
        github_app.GitHubApp, "from_env", lambda db, sdk: factory(db, SimpleNamespace(call=github))
    )
    app = server.create_app()
    db = app.state.store
    db.register_worker("mac")
    db.set_worker_drain("mac", False)
    seed_instance(db, "mac")
    db.submit("Credential check", "owner", "internal:test", "check", "agent", "one")
    job = start_job(db, "mac", "test")
    assert job is not None
    token = device_test_support.token("mac")
    headers = {"Authorization": "Bearer " + token, "X-Mobile-Dev-Worker": "mac", **FENCE}
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        response = client.post("/worker/github-token", headers=headers)
        assert response.status_code == 200 and response.json()["token"] == "ghs_test_credential"
        path = f"/worker/jobs/{job['id']}/agent-token"
        assert (
            client.post(path, headers=headers, json={"worker": "mac", "lease": "wrong"}).status_code
            == 409
        )
        body = {"worker": "mac", "lease": job["lease"]}
        response = client.post(path, headers=headers, json=body)
        assert response.status_code == 200
        assert response.json()["token"] == "sk-ant-oat01-synthetic-deployment-token"
        assert set(response.json()) == {"token", "stop_check_instructions"}
        assert response.headers["Cache-Control"] == "no-store"
        replacement = tmp_path / "rotated-secret"
        replacement.write_bytes(b"sk-ant-oat01-synthetic-rotated")
        replacement.chmod(0o444)
        replacement.replace(mounts["/run/secrets/claude/token"])
        response = client.post(path, headers=headers, json=body)
        assert response.json()["token"] == "sk-ant-oat01-synthetic-rotated"
    assert len(seen) == 1
    assert "sk-ant-oat01" not in json.dumps(db.snapshot())
    assert "ghs_test" not in json.dumps(db.snapshot())


@pytest.fixture
def provider_secrets(key):
    return {
        "mobile-dev-github-app-key": key[0].read_bytes(),
        "mobile-dev-claude-oauth": b"sk-ant-oat01-synthetic-provider-test",
        "mobile-dev-slack-signing-secret": slack_tests.SECRET.encode(),
        "mobile-dev-slack-bot-token": b"xoxb-synthetic-provider-test",
        "mobile-dev-linear-signing-secret": linear_tests.SECRET.encode(),
        "mobile-dev-linear-client-secret": b"synthetic-linear-client-secret",
    }


def with_providers(enabled):
    """Compose synthetic provider mounts without replacing the base test containers."""
    spec, api = configuration()
    for provider in enabled:
        fragment = yaml.safe_load(
            (ROOT / f"tests/fixtures/config/cloud-run-{provider}.yaml").read_text()
        )
        intake = next(row for row in fragment["containers"] if row["name"] == "api")
        for field in ("env", "volumeMounts"):
            assert not {row["name"] for row in api[field]} & {row["name"] for row in intake[field]}
            api[field].extend(intake[field])
        spec["containers"].extend(row for row in fragment["containers"] if row["name"] != "api")
        spec["volumes"].extend(fragment["volumes"])
    assert len({row["name"] for row in spec["containers"]}) == len(spec["containers"])
    assert len({row["name"] for row in spec["volumes"]}) == len(spec["volumes"])
    values = {row["name"]: row for row in api["env"]}
    for container in spec["containers"]:
        if container["name"] == "api":
            continue
        assert container["image"] == api["image"]
        assert (
            next(row for row in container["env"] if row["name"] == "MOBILE_DEV_DATABASE_URL")
            == values["MOBILE_DEV_DATABASE_URL"]
        )
    return spec, api


def slack_http(config, sent, token):
    def handle(request):
        assert request.url.host == "slack.com"
        assert request.headers["Authorization"] == "Bearer " + token.decode()
        if request.url.path.endswith("auth.test"):
            return httpx.Response(
                200, json={"ok": True, "team_id": config.team, "user_id": config.bot}
            )
        if request.url.path.endswith("agents.sessions.setStatus"):
            return httpx.Response(200, json={"ok": True})
        assert request.url.path.endswith("chat.postMessage")
        payload = json.loads(request.content)
        assert payload["channel"] == "C123"
        assert payload["text"].startswith(
            "Finding an available Mac to pick your task. Will update when started"
        )
        assert "View session" in payload["blocks"][-1]["elements"][0]["text"]
        sent.append(payload)
        return httpx.Response(
            200, json={"ok": True, "channel": payload["channel"], "ts": "1793521000.000099"}
        )

    return httpx.MockTransport(handle)


def linear_http(config, sent, secret):
    def handle(request):
        assert request.url.host == "api.linear.app"
        if request.url.path == "/oauth/token":
            supplied = urllib.parse.parse_qs(request.content.decode())
            assert supplied["client_id"] == [config.auth.client_id]
            assert supplied["client_secret"] == [secret.decode()]
            return httpx.Response(
                200,
                json={
                    "access_token": "synthetic-linear-provider-token",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "read write app:mentionable app:assignable",
                },
            )
        raise AssertionError("GraphQL transport belongs to the SDK")

    return httpx.MockTransport(handle)


@pytest.fixture(autouse=True)
def provider_delivery(monkeypatch):
    # Provider delivery uses PostgreSQL directly. Its acceptance does not need a
    # job broker; actual job transport is covered by test_dispatch_pubsub.
    monkeypatch.setattr(dispatch.Dispatch, "from_env", lambda db: None)


@pytest.mark.parametrize("enabled", [("slack",), ("linear",), ("slack", "linear")])
def test_provider_fragments_connect_signed_intake_to_managed_replies(
    tmp_path, monkeypatch, request, provider_secrets, enabled, provider_delivery
):
    for name in tuple(os.environ):
        if name.startswith(
            ("MOBILE_DEV_SLACK_", "MOBILE_DEV_LINEAR_", "MOBILE_DEV_GITHUB_", "MOBILE_DEV_CLAUDE_")
        ):
            monkeypatch.delenv(name)
    spec, api = with_providers(enabled)
    secrets = provider_secrets
    database = request.getfixturevalue("database_url")
    secrets["mobile-dev-database-url"] = database.encode()
    monkeypatch.setenv("K_SERVICE", "mobile-dev-api")
    api_mounts = materialize(tmp_path / "api", secrets, spec=spec)
    configure_environment(monkeypatch, api, secrets, api_mounts)
    # This acceptance test uses the official local transport, not Cloud Run.
    monkeypatch.delenv("K_SERVICE", raising=False)
    sent = {provider: [] for provider in enabled}
    transports = {}
    if "slack" in enabled:
        transports["slack"] = slack_http(
            slack_replies.Config.from_env(), sent["slack"], secrets["mobile-dev-slack-bot-token"]
        )
    if "linear" in enabled:
        transports["linear"] = linear_http(
            linear_replies.Config.from_env(),
            sent["linear"],
            secrets["mobile-dev-linear-client-secret"],
        )

    def handle(request):
        surface = "slack" if request.url.host == "slack.com" else "linear"
        return transports[surface].handle_request(request)

    monkeypatch.setattr(
        replies,
        "httpx",
        SimpleNamespace(
            Client=lambda **kwargs: httpx.Client(transport=httpx.MockTransport(handle), **kwargs)
        ),
    )
    if "slack" in enabled:
        slack_client = httpx.Client(transport=transports["slack"])
        monkeypatch.setattr(slack_api, "WebClient", lambda **kwargs: Web(slack_client))
        request.addfinalizer(slack_client.close)
    sdk_call = provider_sdk.Bridge.call

    def provider_call(self, operation, **parameters):
        if operation == "linear.identity":
            config = linear_client.Config.from_env()
            return {
                "id": config.app_user,
                "app": True,
                "active": True,
                "organization": {"id": config.organization},
            }
        if operation == "linear.update_session":
            return {"success": True, "sessionId": parameters["id"]}
        if operation == "linear.create_activity":
            sent["linear"].append(parameters["input"])
            return {"success": True, "activityId": str(uuid.uuid4())}
        return sdk_call(self, operation, **parameters)

    monkeypatch.setattr(provider_sdk.Bridge, "call", provider_call)
    app = server.create_app("synthetic-dashboard-" + "a" * 30)
    with TestClient(app) as client:
        for provider in {"slack", "linear"} - set(enabled):
            assert client.post(f"/integrations/{provider}/events", content=b"{}").status_code == 404
        for provider in enabled:
            if provider == "slack":
                initial = slack_tests.payload()
                assert slack_tests.send(client, initial).status_code == 200
                assert slack_tests.send(client, initial).status_code == 200
                assert (
                    slack_tests.send(
                        client,
                        slack_tests.payload(
                            "EvFollow", thread_ts="1793521000.000001", ts="1793521001.000002"
                        ),
                    ).status_code
                    == 200
                )
                assert (
                    slack_tests.send(
                        client, slack_tests.payload("EvDenied"), secret="unapproved-signing-secret"
                    ).status_code
                    == 401
                )
            else:
                initial = linear_tests.payload()
                assert linear_tests.send(client, initial).status_code == 200
                assert linear_tests.send(client, initial).status_code == 200
                assert (
                    linear_tests.send(client, linear_tests.payload("prompted")).status_code == 200
                )
                assert (
                    linear_tests.send(
                        client, linear_tests.payload(native=99), secret="unapproved-signing-secret"
                    ).status_code
                    == 401
                )
        snapshot = app.state.store.snapshot()
        assert len(snapshot["sessions"]) == len(enabled)
        assert len(snapshot["jobs"]) == 2 * len(enabled)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            statuses = {
                name: (
                    slack_replies.status(app.state.store)
                    if name == "slack"
                    else linear_replies.status(app.state.store)
                )
                for name in enabled
            }
            if all(any(row["state"] == "delivered" for row in rows) for rows in statuses.values()):
                break
            time.sleep(0.02)
        with app.state.store.read() as connection:
            debug_outbox = connection.execute("SELECT * FROM provider_work").fetchall()
        assert all(
            any(row["state"] == "delivered" for row in rows) for rows in statuses.values()
        ), json.dumps({"statuses": statuses, "sent": sent, "outbox": debug_outbox})
        assert all(sent.values())
        assert not any(job["prompt"] in json.dumps(sent) for job in snapshot["jobs"])
        assert app.state.replies.threads
        assert all(thread.is_alive() for thread in app.state.replies.threads)
        persisted = json.dumps(app.state.store.snapshot())
        assert not any(value.decode() in persisted for value in secrets.values())


def unexpected_storage(*_args, **_kwargs):
    pytest.fail("Invalid configuration reached the storage boundary")


@pytest.fixture
def production(monkeypatch, google_login):
    monkeypatch.setenv("K_SERVICE", "mobile-dev-test")
    for name in (
        "MOBILE_DEV_DATABASE_URL",
        "MOBILE_DEV_REDIS_URL",
        "PUBSUB_EMULATOR_HOST",
    ):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.mark.parametrize(
    "url",
    [None, "", "dbname=mobile_dev", "host=db", "sqlite:///queue", "password='SECRET"],
)
def test_cloud_run_store_rejects_missing_or_implicit_database(production, url):
    production.setattr(store.migrations, "apply", unexpected_storage)
    with pytest.raises(RuntimeError, match="explicit PostgreSQL") as error:
        store.Store(database_url=url)
    assert "SECRET" not in str(error.value)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://user:password@db/mobile_dev",
        "host=/cloudsql/project:region:instance dbname=mobile_dev",
        "host=127.0.0.1 port=5432 dbname=mobile_dev",
    ],
)
def test_cloud_run_accepts_explicit_postgres_and_proxy_configuration(production, url):
    runtime_config.validate_database(url)


@pytest.mark.parametrize("setting", ["PUBSUB_EMULATOR_HOST"])
def test_cloud_run_rejects_local_migration_and_emulator(production, setting):
    production.setenv(setting, "1")
    with pytest.raises(RuntimeError):
        runtime_config.validate_database("host=db dbname=mobile_dev")


@pytest.mark.parametrize(
    "settings,expected",
    [
        ({}, "explicit PostgreSQL"),
        ({"MOBILE_DEV_UI_AUTH": "token"}, "Google browser sign-in"),
        ({"MOBILE_DEV_PUBSUB_TOPIC": ""}, "Pub/Sub"),
    ],
)
def test_api_rejects_incomplete_configuration_before_storage(production, settings, expected):
    if settings:
        production.setenv("MOBILE_DEV_DATABASE_URL", "host=db dbname=mobile_dev")
    for name, value in settings.items():
        production.setenv(name, value)
    production.setattr(server.store, "Store", unexpected_storage)
    with pytest.raises((RuntimeError, ValueError), match=expected):
        server.create_app()


def test_local_runtime_requires_explicit_postgres(monkeypatch):
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("MOBILE_DEV_DATABASE_URL", raising=False)
    monkeypatch.setattr(store.migrations, "apply", unexpected_storage)
    with pytest.raises(RuntimeError, match="explicit PostgreSQL"):
        store.Store()


def test_cloud_run_startup_checks_postgres(production, database_url):
    production.setenv("MOBILE_DEV_DATABASE_URL", database_url)
    for field, value in {
        "PROJECT": "example-project",
        "TOPIC": "mobile-dev-jobs",
        "SUBSCRIPTION": "mobile-dev-coordinator",
        "REGION": "us-central1",
    }.items():
        production.setenv("MOBILE_DEV_PUBSUB_" + field, value)
    # This boundary checks PostgreSQL and auth. Official broker startup is tested
    # separately; do not contact a deployed subscription from a unit test.
    production.setattr(dispatch.Dispatch, "from_env", lambda db: None)
    app = server.create_app()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/state").status_code == 401
        assert client.get("/worker/status", params={"worker": "mac"}).status_code == 401


@pytest.mark.parametrize("value", ["", "bad/name", "goog-reserved"])
def test_invalid_job_subscription_fails_before_creating_cloud_run_state(production, value):
    for name, setting in {
        "MOBILE_DEV_DATABASE_URL": "host=db dbname=mobile_dev",
        "MOBILE_DEV_PUBSUB_PROJECT": "example-project",
        "MOBILE_DEV_PUBSUB_TOPIC": "mobile-dev-jobs",
        "MOBILE_DEV_PUBSUB_SUBSCRIPTION": value,
        "MOBILE_DEV_PUBSUB_REGION": "us-central1",
    }.items():
        production.setenv(name, setting)
    production.setattr(server.store, "Store", unexpected_storage)
    with pytest.raises(ValueError, match="Pub/Sub"):
        server.create_app()
