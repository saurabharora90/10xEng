"""Cloud Run process-mode preview isolation and reconnect after controlled restart."""

import pytest
from app_support import FENCE
from google_test_support import ALICE, BOB
from google_test_support import google_login as google_login
from job_support import start_job
from starlette.websockets import WebSocketDisconnect

from mobile_dev import dispatch, live

WORKER = "w" * 30


def configure(monkeypatch, database_url):
    monkeypatch.setattr(dispatch.Dispatch, "from_env", lambda db: None)
    monkeypatch.setattr(live, "REFRESH_SECONDS", 0.05)
    monkeypatch.setattr(live, "AUTHORIZATION_SECONDS", 1)
    for key, value in {
        "K_SERVICE": "mobile-dev-api",
        "MOBILE_DEV_DATABASE_URL": database_url,
        "MOBILE_DEV_PUBSUB_PROJECT": "example-project",
        "MOBILE_DEV_PUBSUB_TOPIC": "mobile-dev-new-sessions",
        "MOBILE_DEV_PUBSUB_SUBSCRIPTION": "mobile-dev-assigned-sessions",
        "MOBILE_DEV_PUBSUB_REGION": "us-central1",
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("MOBILE_DEV_REDIS_URL", "MOBILE_DEV_REDIS_CA_PATH", "PUBSUB_EMULATOR_HOST"):
        monkeypatch.delenv(key, raising=False)


def test_process_preview_with_google_sessions_survives_controlled_restart(
    google_login, database_url
):
    configure(google_login.monkeypatch, database_url)
    worker_headers = {"Authorization": "Bearer " + WORKER, **FENCE}
    with google_login.client() as client:
        db = client.app.state.store
        jobs = []
        for account in (ALICE, BOB):
            job = db.submit(
                "Preview", "user:" + account, "provider:" + account, "test", "diagnostic", account
            )
            claimed = start_job(db, "mac", "test", max_active_sessions=2)
            db.finish(claimed["id"], "mac", claimed["lease"], "succeeded", "kept after restart")
            jobs.append(job)
        a, b = [job["session"] for job in jobs]
        alice, bob = google_login.headers(ALICE), google_login.headers(BOB)
        assert (
            client.get("/api/preview-state", headers=alice).json()["features"]["local_test_driver"]
            is False
        )
        shared = client.get(f"/api/preview-state?session={b}", headers=alice).json()
        assert shared["sessions"][0]["id"] == b
        with (
            client.websocket_connect(
                "/worker/live/" + a + "?worker=mac", headers=worker_headers
            ) as pa,
            client.websocket_connect(
                "/worker/live/" + b + "?worker=mac", headers=worker_headers
            ) as pb,
            client.websocket_connect("/api/sessions/" + a + "/live", headers=alice) as va,
            client.websocket_connect("/api/sessions/" + b + "/live", headers=bob) as vb,
        ):
            assert va.receive_json() == vb.receive_json() == {"controller": True}
            assert pa.receive_json()["kind"] == pb.receive_json()["kind"] == "keyframe"
            frame_a = b"\x02" + b"\0" * 8 + b"alice-frame"
            frame_b = b"\x02" + b"\0" * 8 + b"bob-frame"
            pa.send_bytes(frame_a)
            pb.send_bytes(frame_b)
            assert va.receive_bytes() == frame_a and vb.receive_bytes() == frame_b
            va.send_json({"kind": "home", "id": 10})
            vb.send_json({"kind": "home", "id": 20})
            assert pa.receive_json()["id"] == 10 and pb.receive_json()["id"] == 20
            assert client.post("/logout", headers=alice, json={}).status_code == 200
            with pytest.raises(WebSocketDisconnect):
                while True:
                    assert va.receive_json() == {"heartbeat": True}
            vb.send_json({"kind": "home", "id": 21})
            assert pb.receive_json()["id"] == 21

    # The media relay is intentionally empty in a new process, but session identities,
    # job results, browser sessions and Mac affinity remain in PostgreSQL.
    with google_login.client() as restarted:
        result = restarted.get(f"/api/preview-state?session={b}", headers=bob).json()
        assert [s["id"] for s in result["sessions"]] == [b]
        assert [job["session"] for job in result["jobs"]] == [b]
        assert result["jobs"][0]["result"] == "kept after restart"
        assert "lease" not in result["jobs"][0]
        snapshot = restarted.app.state.store.snapshot()
        assert all(row["worker"] == "mac" for row in snapshot["sessions"])
        assert all(row["result"] == "kept after restart" for row in snapshot["jobs"])
        with (
            restarted.websocket_connect(
                "/worker/live/" + b + "?worker=mac", headers=worker_headers
            ) as producer,
            restarted.websocket_connect("/api/sessions/" + b + "/live", headers=bob) as viewer,
        ):
            assert viewer.receive_json() == {"controller": True}
            assert producer.receive_json()["kind"] == "keyframe"
            producer.send_bytes(frame_b)
            assert viewer.receive_bytes() == frame_b
