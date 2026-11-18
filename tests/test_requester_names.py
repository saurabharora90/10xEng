"""Requester attribution is per turn; profile failures never prevent dashboard state."""

import asyncio
import threading
from types import SimpleNamespace

import pytest
from app_support import create_app
from fastapi.testclient import TestClient

from mobile_dev import linear_client, requester_names, slack_api, slack_replies


@pytest.mark.parametrize("provider", ["slack", "linear"])
def test_provider_names_are_cached_and_bound_to_configured_organization(monkeypatch, provider):
    calls = []
    if provider == "slack":
        alias = "slack:T123:U123"
        config = SimpleNamespace(team="T123")
        monkeypatch.setattr(slack_replies.Config, "from_env", lambda: config)

        def call(self, method, **arguments):
            calls.append((method, arguments))
            return {"user": {"id": "U123", "profile": {"display_name": "Alex"}}}

        monkeypatch.setattr(slack_api.Client, "call", call)
        foreign = "slack:T999:U123"
    else:
        organization, user = "a" * 36, "b" * 36
        alias = f"linear:{organization}:{user}"
        monkeypatch.setattr(
            linear_client.Config,
            "from_env",
            lambda: SimpleNamespace(organization=organization),
        )

        def lookup(self, identity):
            calls.append(identity)
            return {"id": user, "displayName": "Alex", "name": "Other name"}

        monkeypatch.setattr(linear_client.Client, "user", lookup)
        foreign = f"linear:{'c' * 36}:{user}"
    names = requester_names.Names(object())
    assert asyncio.run(names.get(alias)) == "Alex"
    assert asyncio.run(names.get(alias)) == "Alex"
    assert asyncio.run(names.get(foreign)) is None
    assert len(calls) == 1


def test_failed_lookup_is_cached_briefly_and_recovers(monkeypatch):
    clock = [0]
    calls = []
    monkeypatch.setattr(requester_names.time, "monotonic", lambda: clock[0])

    def lookup(self, alias):
        calls.append(alias)
        if len(calls) == 1:
            raise slack_api.Unavailable("Missing users:read")
        return "Recovered"

    monkeypatch.setattr(requester_names.Names, "lookup", lookup)
    names = requester_names.Names(None)
    assert asyncio.run(names.get("slack:T123:U123")) is None
    assert asyncio.run(names.get("slack:T123:U123")) is None
    assert len(calls) == 1
    clock[0] = 61
    assert asyncio.run(names.get("slack:T123:U123")) == "Recovered"
    assert len(calls) == 2


def test_dashboard_uses_each_turn_author_and_retains_unknown_history(monkeypatch):
    monkeypatch.setattr(requester_names.Names, "lookup", lambda self, alias: alias.split(":")[-1])
    token = "local-test-" + "a" * 30
    app = create_app(token)
    db = app.state.store
    first = db.submit("Task", "slack:T123:U123", "test", "First", "agent", "first")
    second = db.submit("Task", "slack:T123:U456", "test", "Next", "agent", "second")
    assert first["requester"] == "slack:T123:U123"
    assert second["requester"] == "slack:T123:U456"
    legacy = db.submit("Task", "legacy", "test", "Old request", "agent", "legacy")
    with db.connect() as connection:
        connection.execute("UPDATE jobs SET requester=NULL WHERE id=%s", (legacy["id"],))
    with TestClient(app) as client:
        path = f"/api/sessions/{first['session']}/requesters"
        assert client.get(path).status_code == 401
        assert client.post("/login", json={"token": token}).status_code == 200
        assert client.get(path).json() == {
            first["id"]: "U123",
            second["id"]: "U456",
            legacy["id"]: None,
        }
        snapshot = client.get("/api/state", params={"session": first["session"]}).json()
        assert next(job for job in snapshot["jobs"] if job["id"] == second["id"])["requester"] == (
            "slack:T123:U456"
        )
        assert client.get("/api/sessions/" + "f" * 32 + "/requesters").status_code == 404


def test_slow_profile_deduplicates_without_blocking_other_authors(monkeypatch):
    started, release = threading.Event(), threading.Event()
    calls = []

    def lookup(self, alias):
        calls.append(alias)
        if alias == "slow":
            started.set()
            assert release.wait(5)
        return alias

    monkeypatch.setattr(requester_names.Names, "lookup", lookup)

    async def run():
        names = requester_names.Names(None)
        assert await names.get("cached") == "cached"
        slow = asyncio.create_task(names.get("slow"))
        duplicate = asyncio.create_task(names.get("slow"))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert await asyncio.wait_for(names.get("cached"), 1) == "cached"
            assert await asyncio.wait_for(names.get("other"), 1) == "other"
        finally:
            release.set()
            assert await slow == await duplicate == "slow"
            await names.close()
        assert calls.count("slow") == 1

    asyncio.run(run())


@pytest.mark.parametrize("name,expected", [("Alice Example", "Alice Example"), (None, "alice")])
def test_github_profile_uses_the_turn_author_id(name, expected):
    calls = []

    def request(operation, **parameters):
        calls.append((operation, parameters))
        return {"id": 123, "name": name, "login": "alice"}

    names = requester_names.Names(None, github=SimpleNamespace(request=request))
    assert asyncio.run(names.get("github:123")) == expected
    assert asyncio.run(names.get("github:123")) == expected
    assert calls == [("user", {"id": 123})]
