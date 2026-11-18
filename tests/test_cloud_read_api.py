"""Cloud reads require device identity, explicit resources and active job leases."""

from types import SimpleNamespace

import pytest
from app_support import FENCE, create_app
from fastapi.testclient import TestClient
from google_test_support import google_login as google_login
from job_support import start_job
from test_cloud_reads import URI, policy, reader, response

from mobile_dev import cloud_reads

UI, WORKER = "u" * 32, ""


@pytest.fixture
def setup(tmp_path, monkeypatch):
    calls = []
    after = []

    def google(request):
        calls.append(request)
        for callback in after:
            callback()
        if request.url.host == "storage.googleapis.com":
            return response(
                206, b"a", **{"content-range": "bytes 0-0/123", "x-goog-generation": "123"}
            )
        return response(200, b'{"entries":[{"textPayload":"diagnostic"}]}')

    monkeypatch.setattr(cloud_reads, "from_env", lambda: reader(google))
    app = create_app(UI)
    db = app.state.store
    queued = db.submit("Fix", "owner", "source", "fix bug", "agent", "first")
    job = start_job(db, "mac", "test")
    assert job["id"] == queued["id"]
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, db=db, job=job, calls=calls, after=after)


def headers():
    return {"Authorization": "Bearer " + WORKER, **FENCE}


def test_bootstrap_only_allows_explicit_resources_without_a_process_lease(setup):
    s = setup
    body = {"worker": "mac", "uri": URI, "length": 1}
    path = "/worker/cloud/bootstrap-object"
    assert s.client.post(path, json=body).status_code == 401
    assert not s.calls
    result = s.client.post(path, headers={"Authorization": "Bearer " + WORKER}, json=body)
    assert result.status_code == 200 and result.json()["data"] == "YQ=="
    assert "synthetic-google" not in result.text
    assert (
        s.client.post(
            path, headers=headers(), json=body | {"uri": "gs://unapproved/path"}
        ).status_code
        == 400
    )
    assert len(s.calls) == 1
    assert (
        s.client.post(path, headers=headers(), json=body | {"worker": "other"}).status_code == 401
    )


def test_bootstrap_cannot_download_job_only_objects():
    rules = policy()
    prefix, pattern, size, _ = rules.objects[0]
    rules.objects[0] = prefix, pattern, size, False
    broker = reader(lambda _request: pytest.fail("Unexpected Google request"), rules)
    with pytest.raises(cloud_reads.Rejected, match="bootstrap"):
        broker.object(URI, 0, 1, bootstrap=True)


def test_cloud_configuration_absence_keeps_other_routes_working(monkeypatch):
    monkeypatch.delenv("MOBILE_DEV_CLOUD_READS_PATH", raising=False)
    with TestClient(create_app(UI)) as client:
        assert client.get("/health").status_code == 200
        assert (
            client.post(
                "/worker/cloud/bootstrap-object",
                headers=headers(),
                json={"worker": "mac", "uri": URI},
            ).status_code
            == 503
        )


def test_google_browser_cookie_cannot_authorize_cloud_worker_routes(monkeypatch, google_login):
    with google_login.client() as client:
        assert (
            client.post(
                "/worker/cloud/bootstrap-object", headers=google_login.headers(), json={}
            ).status_code
            == 401
        )
