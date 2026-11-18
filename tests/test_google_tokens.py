"""Google token scopes, lease fencing, renewal and cleanup without real credentials."""

import asyncio
import datetime
import json
import time
from types import SimpleNamespace

import device_test_support
import httpx
import pytest
from app_support import FENCE, create_app
from fastapi.testclient import TestClient
from job_support import start_job
from test_cloud_reads import Credentials

from mobile_dev import google_tokens, job_google

ACCOUNT = "coordinator@example-project.iam.gserviceaccount.com"


def token(seconds=900):
    return {
        "token": "ya29.synthetic",
        "expires_at": datetime.datetime.fromtimestamp(
            time.time() + seconds, datetime.UTC
        ).isoformat(),
    }


def test_mint_uses_fixed_read_scopes_and_lifetime():
    def handle(request):
        assert request.url.host == "iamcredentials.googleapis.com"
        assert request.url.path.endswith(ACCOUNT + ":generateAccessToken")
        assert json.loads(request.content) == {
            "scope": [
                "https://www.googleapis.com/auth/logging.read",
                "https://www.googleapis.com/auth/devstorage.read_only",
            ],
            "lifetime": "900s",
        }
        value = token()
        return httpx.Response(
            200, json={"accessToken": value["token"], "expireTime": value["expires_at"]}
        )

    broker = google_tokens.Broker(
        ACCOUNT, credentials=Credentials(), transport=httpx.MockTransport(handle)
    )
    assert broker.mint()["token"] == "ya29.synthetic"


@pytest.mark.parametrize("status", [302, 403, 500])
def test_mint_errors_never_expose_provider_body(status):
    broker = google_tokens.Broker(
        ACCOUNT,
        credentials=Credentials(),
        transport=httpx.MockTransport(lambda _r: httpx.Response(status, text="PRIVATE upstream")),
    )
    with pytest.raises(google_tokens.Unavailable) as error:
        broker.mint()
    assert "PRIVATE" not in str(error.value)


@pytest.mark.parametrize("seconds", [-1, 30, 3600])
def test_rejects_expired_or_long_lived_credentials(seconds):
    with pytest.raises(google_tokens.Unavailable):
        google_tokens.validate(token(seconds))


@pytest.mark.parametrize(
    "change", ["none", "cancel", "expire", "wrong_worker", "wrong_lease", "diagnostic"]
)
def test_route_requires_current_active_agent_lease(monkeypatch, change):
    calls = []

    def mint():
        calls.append(True)
        if change == "cancel":
            db.cancel(job["id"])
        if change == "expire":
            with db.connect() as connection:
                connection.execute("UPDATE jobs SET deadline=0 WHERE id=%s", (job["id"],))
        return token()

    monkeypatch.setattr(google_tokens, "from_env", lambda: SimpleNamespace(mint=mint))
    app = create_app("u" * 32)
    db = app.state.store
    db.submit(
        "Task",
        "owner",
        "source",
        "Investigate",
        "diagnostic" if change == "diagnostic" else "agent",
        "first",
    )
    job = start_job(db, "mac", "test")
    headers = {"Authorization": "Bearer " + device_test_support.token("mac"), **FENCE}
    body = {
        "worker": "other" if change == "wrong_worker" else "mac",
        "lease": "wrong" if change == "wrong_lease" else job["lease"],
    }
    with TestClient(app) as client:
        path = f"/worker/jobs/{job['id']}/google-token"
        assert client.post(path, json=body).status_code == 401
        response = client.post(path, json=body, headers=headers)
        assert response.status_code == (
            200 if change == "none" else 401 if change == "wrong_worker" else 409
        )
        assert len(calls) == (1 if change in ("none", "cancel", "expire") else 0)
        if change == "none":
            assert response.json()["enabled"] is True
            assert response.headers["cache-control"] == "no-store"
        else:
            assert "ya29" not in response.text


@pytest.mark.parametrize(
    "fail_initial,fail_refresh", [(False, False), (True, False), (False, True)]
)
def test_worker_renewal_and_cleanup(tmp_path, fail_initial, fail_refresh):
    async def run():
        calls, redactions = [], []

        async def post(_path, _body):
            calls.append(True)
            if fail_initial or fail_refresh and len(calls) > 1:
                raise RuntimeError("private upstream error")
            return {"enabled": True, **token(121 if len(calls) == 1 else 900)}

        worker = SimpleNamespace(
            job={"id": "a" * 32, "lease": "lease"},
            args=SimpleNamespace(worker="mac"),
            post=post,
            log=lambda *_a, **_k: None,
        )
        directory = tmp_path / "credentials"
        async with job_google.credentials(worker, directory, redactions) as env:
            if fail_initial:
                assert env == {} and redactions == []
            else:
                assert env["CLOUDSDK_AUTH_ACCESS_TOKEN_FILE"] == str(directory / "access-token")
                deadline = time.monotonic() + 5
                while len(calls) < 2:
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.01)
                assert len(redactions) == (1 if fail_refresh else 2)
                assert (directory / "access-token").stat().st_mode & 0o777 == 0o600
        assert not (directory / "access-token").exists()

    asyncio.run(run())
