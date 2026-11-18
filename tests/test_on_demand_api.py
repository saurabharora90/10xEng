"""Authenticated browser demand wakes previews; ordinary link fetches never do."""

import device_test_support
import pytest
import test_live
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_live import ORIGIN, setup_client


@pytest.fixture(autouse=True)
def worker_identity(monkeypatch):
    monkeypatch.setattr(test_live, "WORKER", device_test_support.token("mac"))


def test_unfurl_and_unauthenticated_connections_do_not_create_demand(tmp_path):
    client, session, worker = setup_client(tmp_path)
    db = client.app.state.store
    with client:
        response = client.get("/preview/" + session, follow_redirects=False)
        assert response.status_code == 307
        with db.connect() as connection:
            assert (
                connection.execute("SELECT COUNT(*) AS n FROM preview_requests").fetchone()["n"]
                == 0
            )
        anonymous = TestClient(client.app)
        assert anonymous.get("/preview/" + session).status_code == 200
        with pytest.raises(WebSocketDisconnect):
            with anonymous.websocket_connect("/api/sessions/" + session + "/live", headers=ORIGIN):
                pass
        with db.connect() as connection:
            assert (
                connection.execute("SELECT COUNT(*) AS n FROM preview_requests").fetchone()["n"]
                == 0
            )


def test_open_waits_for_worker_and_streams_without_submitting_agent_job(tmp_path):
    client, session, headers = setup_client(tmp_path)
    db = client.app.state.store
    active = db.snapshot()["jobs"][0]
    db.finish(active["id"], "mac", active["lease"], "succeeded", "done")
    before = [j["id"] for j in db.snapshot()["jobs"]]
    with (
        client,
        client.websocket_connect("/api/sessions/" + session + "/live", headers=ORIGIN) as viewer,
    ):
        assert viewer.receive_json()["preview_status"].startswith("Queued")
        poll = client.post("/worker/preview", headers=headers, json={"worker": "mac"}).json()
        assert poll["desired"] == [session]
        assert db.worker_status("mac")["reserved_sessions"] == 1
        with client.websocket_connect(
            "/worker/live/" + session + "?worker=mac", headers=headers
        ) as producer:
            while "controller" not in viewer.receive_json():
                pass
            assert producer.receive_json()["kind"] == "keyframe"
            frame = b"\x02" + b"\0" * 8 + b"frame"
            producer.send_bytes(frame)
            assert viewer.receive_bytes() == frame
        assert [j["id"] for j in db.snapshot()["jobs"]] == before
