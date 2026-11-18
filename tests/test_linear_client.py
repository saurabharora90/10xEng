"""Our OAuth identity and credential policy around the official Linear SDK."""

import concurrent.futures
import dataclasses
import time
import uuid
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from mobile_dev import linear_client, provider_sdk

ORG = str(uuid.UUID(int=1))
BOT = str(uuid.UUID(int=2))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    path = tmp_path / "client-secret"
    path.write_text("test-client-secret-not-real")
    config = linear_client.Config(path, "client_internal-123", ORG, BOT)
    clock = [1000.0]
    monkeypatch.setattr(linear_client.time, "monotonic", lambda: clock[0])
    grants, calls = [], []
    behavior = {"unauthorized": 0}

    def handle(request):
        grants.append(request)
        assert str(request.url) == "https://api.linear.app/oauth/token"
        body = parse_qs(request.content.decode())
        assert body["grant_type"] == ["client_credentials"]
        assert body["client_id"] == [config.client_id]
        assert set(body["scope"][0].split(",")) == set(linear_client.SCOPES)
        return behavior.get("grant_response") or httpx.Response(
            200,
            json={
                "access_token": f"opaque-app-token-number-{len(grants)}",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": "read write app:mentionable app:assignable",
            },
        )

    def call(operation, **parameters):
        calls.append((operation, parameters))
        if operation == "linear.identity":
            return behavior.get(
                "viewer", {"id": BOT, "app": True, "active": True, "organization": {"id": ORG}}
            )
        if behavior["unauthorized"]:
            behavior["unauthorized"] -= 1
            raise provider_sdk.APIError("linear", "unauthorized", 401, 0)
        if behavior.get("error"):
            raise behavior["error"]
        return behavior.get("result", {"success": True, "activityId": "activity"})

    sdk = SimpleNamespace(call=call)
    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        yield SimpleNamespace(
            path=path,
            config=config,
            grants=grants,
            calls=calls,
            behavior=behavior,
            clock=clock,
            http=http,
            sdk=sdk,
            client=linear_client.Client(config, http, sdk),
        )


def send(s):
    return s.client.create_activity("native-session", {"type": "response"}, not_after=12345)


def test_verified_tokens_are_reused_and_assigned_session_is_forwarded(setup):
    s = setup
    send(s)
    send(s)
    assert len(s.grants) == 1
    assert s.client.identity()["app_user"] == BOT
    assert s.calls[-1] == (
        "linear.create_activity",
        {
            "accessToken": "opaque-app-token-number-1",
            "input": {"agentSessionId": "native-session", "content": {"type": "response"}},
            "notAfter": 12345,
        },
    )
    assert list(s.path.parent.iterdir()) == [s.path]
    assert "opaque-app-token" not in repr(s.client)


def test_rotation_expiry_and_unauthorized_reverify_identity(setup):
    s = setup
    send(s)
    s.path.write_text("rotated-client-secret-not-real")
    send(s)
    s.clock[0] += 3541
    send(s)
    s.behavior["unauthorized"] = 1
    send(s)
    assert len(s.grants) == 4
    assert sum(op == "linear.identity" for op, _ in s.calls) == 4


@pytest.mark.parametrize(
    "viewer",
    [
        {"id": BOT, "app": False, "active": True, "organization": {"id": ORG}},
        {"id": str(uuid.UUID(int=3)), "app": True, "active": True, "organization": {"id": ORG}},
        {"id": BOT, "app": True, "active": True, "organization": {"id": str(uuid.UUID(int=4))}},
    ],
)
def test_other_identity_never_reaches_mutation(setup, viewer):
    s = setup
    s.behavior["viewer"] = viewer
    with pytest.raises(linear_client.APIError, match="identity_mismatch"):
        send(s)
    assert [op for op, _ in s.calls] == ["linear.identity"]


def test_discovery_cannot_mutate(setup):
    s = setup
    discovery = linear_client.Client(dataclasses.replace(s.config, app_user=None), s.http, s.sdk)
    with pytest.raises(linear_client.APIError, match="identity_unconfigured"):
        discovery.issue("HOO-1")
    assert s.calls == s.grants == []
    assert discovery.identity()["app_user"] == BOT


def test_sdk_quota_hint_reaches_durable_scheduler_without_replay(setup):
    s = setup
    s.behavior["error"] = provider_sdk.APIError("linear", "rate_limited", 429, time.time() + 120)
    with pytest.raises(linear_client.APIError) as error:
        send(s)
    assert error.value.kind == "rate_limited"
    assert 119 <= error.value.retry_after <= 120
    assert sum(op == "linear.create_activity" for op, _ in s.calls) == 1


def test_concurrent_callers_share_one_verified_grant(setup):
    s = setup
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(lambda _: send(s)["success"], range(16)))
    assert len(s.grants) == 1


def test_missing_secret_and_invalid_grant_fail_closed(setup):
    s = setup
    s.behavior["grant_response"] = httpx.Response(200, json={"token_type": 123})
    with pytest.raises(linear_client.APIError, match="invalid_response"):
        send(s)
    assert s.calls == []
    s.path.unlink()
    with pytest.raises(linear_client.APIError, match="credential_unavailable"):
        send(s)
    assert len(s.grants) == 1


@pytest.mark.parametrize(
    "viewer",
    [
        None,
        {},
        {"id": BOT},
        {"id": BOT, "app": True, "active": "true", "organization": {"id": ORG}},
        {"id": BOT, "app": True, "active": False, "organization": {"id": ORG}},
    ],
)
def test_incomplete_or_inactive_identity_recovers_without_sending(setup, viewer):
    s = setup
    s.behavior["viewer"] = viewer
    with pytest.raises(linear_client.APIError):
        send(s)
    assert all(op == "linear.identity" for op, _ in s.calls)
    del s.behavior["viewer"]
    assert send(s)["success"]
