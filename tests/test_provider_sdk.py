"""Real companion lifecycle and coordinator health, without provider traffic."""

import asyncio
import concurrent.futures
import hashlib
import hmac
import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from mobile_dev import failures, pubsub_config, replies, server, store


def configured_app(tmp_path, monkeypatch):
    key = tmp_path / "key.pem"
    key.write_text("unused: these lifecycle checks never call GitHub")
    monkeypatch.setenv("MOBILE_DEV_GITHUB_APP_ID", "1")
    monkeypatch.setenv("MOBILE_DEV_GITHUB_INSTALLATION_ID", "2")
    monkeypatch.setenv("MOBILE_DEV_GITHUB_KEY_PATH", str(key))
    monkeypatch.delenv("MOBILE_DEV_GITHUB_WEBHOOK_SECRET_PATH", raising=False)
    return server.create_app("test-administrator-" + "a" * 30)


def test_child_exit_fails_health_without_changing_jobs_and_is_reaped(tmp_path, monkeypatch):
    app = configured_app(tmp_path, monkeypatch)
    db = app.state.store
    db.submit("Task", "owner", "source", "Make change", "agent", "first")
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        before = db.snapshot()["jobs"]
        sdk = app.state.provider_sdk
        directory = sdk.socket.parent
        sdk.process.kill()
        until = time.monotonic() + 5
        while client.get("/health").status_code == 200:
            assert time.monotonic() < until
            time.sleep(0.01)
        assert client.get("/health").status_code == 503
        assert db.snapshot()["jobs"] == before
    assert sdk.process.returncode is not None
    assert not directory.exists()


def test_internal_sdk_protocol_fault_remains_unhealthy_and_preserves_work(tmp_path, monkeypatch):
    app = configured_app(tmp_path, monkeypatch)
    db = app.state.store
    db.submit("Task", "owner", "source", "Make change", "agent", "first")
    with TestClient(app) as client:
        before = db.snapshot()["jobs"]
        with pytest.raises(failures.InvariantViolation):
            app.state.provider_sdk.call("unknown.internal.operation")
        assert client.get("/health").status_code == 503
        assert db.snapshot()["jobs"] == before


def test_empty_signing_credentials_recover_without_faulting_the_shared_process(
    tmp_path, monkeypatch
):
    app = configured_app(tmp_path, monkeypatch)
    path = tmp_path / "webhook-secret"
    path.write_text("")
    body = json.dumps({"webhookTimestamp": int(time.time() * 1000)}).encode()
    with TestClient(app) as client:
        sdk = app.state.provider_sdk
        for provider in ("github", "linear"):
            with pytest.raises(RuntimeError, match="credential unavailable"):
                sdk.verify(provider, path, body, "invalid")
            assert client.get("/health").status_code == 200
        path.write_text("synthetic-signing-secret")
        signature = hmac.new(path.read_bytes(), body, hashlib.sha256).hexdigest()
        for provider in ("github", "linear"):
            value = "sha256=" + signature if provider == "github" else signature
            assert sdk.verify(provider, path, body, value)
        assert client.get("/health").status_code == 200


@pytest.mark.parametrize("phase", ["startup", "shutdown"])
def test_dispatch_failure_preserves_error_and_closes_every_resource(tmp_path, monkeypatch, phase):
    failure = RuntimeError("synthetic subscription failure")
    future = concurrent.futures.Future()
    future.set_exception(failure)
    closed = []
    config = pubsub_config.Config("test-project", "jobs", "jobs-coordinator", "us-central1")

    class Subscriber:
        def subscription_path(self, project, subscription):
            return f"projects/{project}/subscriptions/{subscription}"

        def get_subscription(self, **_kwargs):
            return SimpleNamespace(topic="projects/test-project/topics/jobs", filter="")

        def test_iam_permissions(self, **_kwargs):
            return SimpleNamespace(permissions=["pubsub.subscriptions.consume"])

        def subscribe(self, *_args, **_kwargs):
            if phase == "startup":
                raise failure
            return future

        def close(self):
            closed.append("subscriber")

    monkeypatch.setattr(
        server.dispatch.Dispatch,
        "from_env",
        lambda db: server.dispatch.Dispatch(
            db,
            config,
            publisher=SimpleNamespace(close=lambda: closed.append("publisher")),
            subscriber=Subscriber(),
        ),
    )
    app = configured_app(tmp_path, monkeypatch)
    sdk = app.state.provider_sdk
    directory = sdk.socket.parent
    with pytest.raises(RuntimeError) as raised:
        with TestClient(app) as client:
            assert phase == "shutdown"
            assert client.get("/health").status_code == 503
    assert raised.value is failure
    assert sorted(closed) == ["publisher", "subscriber"]
    assert sdk.process.returncode is not None
    assert sdk.client.is_closed and not directory.exists()


def test_sdk_cleanup_failure_still_reaps_child_and_removes_socket(tmp_path, monkeypatch):
    app = configured_app(tmp_path, monkeypatch)
    sdk = app.state.provider_sdk
    directory = sdk.socket.parent
    close = sdk.client.close
    failure = RuntimeError("synthetic HTTP cleanup failure")

    def failing_close():
        close()
        raise failure

    monkeypatch.setattr(sdk.client, "close", failing_close)
    with pytest.raises(RuntimeError) as raised:
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
    assert raised.value is failure
    assert sdk.process.returncode is not None
    assert sdk.client.is_closed and not directory.exists()


def test_partial_provider_startup_closes_started_threads_and_owned_resources(monkeypatch):
    runner = replies.Replies(
        [
            replies.Adapter("slack", lambda _: False),
            replies.Adapter("linear", lambda _: False),
        ],
        store.Store(),
    )
    closed, created = [], []
    failure = RuntimeError("synthetic thread startup failure")
    runner.resources.callback(lambda: closed.append(True))

    def thread_factory(*args, **kwargs):
        thread = threading.Thread(*args, **kwargs)
        created.append(thread)
        if len(created) == 2:

            def fail():
                raise failure

            thread.start = fail
        return thread

    monkeypatch.setattr(replies, "threading", SimpleNamespace(Thread=thread_factory))
    monkeypatch.setattr(replies.Replies, "from_env", lambda db, sdk: runner)

    async def start():
        async with replies.lifespan(runner.db, None):
            raise AssertionError("Failed startup must not serve requests")

    with pytest.raises(RuntimeError) as raised:
        asyncio.run(start())
    assert raised.value is failure
    assert closed == [True]
    assert not any(thread.is_alive() for thread in created)
