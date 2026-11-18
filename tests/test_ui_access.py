"""Google browser sessions preserve provider linking and live session authorization."""

import json
import time
from types import SimpleNamespace

import pytest
from app_support import FENCE
from google_test_support import ADMIN, ALICE, BOB, ORIGIN
from google_test_support import google_login as google_login
from job_support import start_job
from starlette.websockets import WebSocketDisconnect

from mobile_dev import google_signin, live, ui_access

WORKER = "w" * 30


def request(client, account_headers, key="one", **extra):
    response = client.post(
        "/api/requests",
        headers=account_headers,
        json={
            "source": "slack:T123:C123:123.456",
            "prompt": "Private task " + key,
            "request_key": key,
            "owner": "spoofed-owner",
            **extra,
        },
    )
    response.raise_for_status()
    return response.json()


@pytest.mark.parametrize("permission", ["read", "deny"])
def test_implicit_source_and_idempotent_requests_obey_session_write_permission(
    google_login, permission
):
    with google_login.client() as client:
        body = {"source": "original", "prompt": "private task", "request_key": "original"}
        initial = client.post("/api/requests", headers=google_login.headers(), json=body)
        initial.raise_for_status()
        job = initial.json()
        db = client.app.state.store
        with db.connect() as connection:
            connection.execute(
                "UPDATE jobs SET result=%s WHERE id=%s", ("private output", job["id"])
            )
        path = f"/api/sessions/{job['session']}/access"
        assert (
            client.post(
                path,
                headers=google_login.headers(ADMIN),
                json={"email": ALICE, "access": permission},
            ).status_code
            == 200
        )
        for candidate in (body, body | {"request_key": "fresh"}, body | {"source": "other"}):
            response = client.post("/api/requests", headers=google_login.headers(), json=candidate)
            assert response.status_code == 404
            assert "private output" not in response.text
        assert len(db.snapshot()["jobs"]) == 1
        assert (
            client.post(
                path, headers=google_login.headers(ADMIN), json={"email": ALICE, "access": "write"}
            ).status_code
            == 200
        )
        assert (
            client.post("/api/requests", headers=google_login.headers(), json=body).json()["id"]
            == job["id"]
        )
        assert (
            client.post(
                "/api/requests",
                headers=google_login.headers(),
                json=body | {"request_key": "fresh"},
            ).status_code
            == 200
        )


def test_session_link_shares_activity_and_results_but_keeps_write_controls(
    google_login,
):
    with google_login.client() as client:
        a = request(client, google_login.headers(ALICE))
        b = request(client, google_login.headers(BOB))
        assert a["id"] != b["id"] and a["session"] != b["session"]
        assert a["request_key"].startswith("user:" + ALICE + ":")
        db = client.app.state.store
        with db.connect() as connection:
            connection.execute(
                "INSERT INTO proofs(id,session,job,name,sha256,size,created,url) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    "p" * 32,
                    b["session"],
                    b["id"],
                    "after.mp4",
                    "a" * 64,
                    50,
                    1,
                    "private-bob-proof",
                ),
            )
            db.add_event(connection, b["session"], "private-bob-log", b["id"])
        result = client.get(
            f"/api/preview-state?session={a['session']}", headers=google_login.headers(ALICE)
        ).json()
        assert [x["id"] for x in result["sessions"]] == [a["session"]]
        assert set(result["sessions"][0]) == {
            "id",
            "title",
            "state",
            "writable",
            "preview_available",
            "preview_busy",
            "provider",
            "created",
            "worker",
            "pr_url",
            "recording_url",
        }
        assert (
            client.get("/api/preview-state", headers=google_login.headers(ALICE)).json()["sessions"]
            == []
        )
        shared = client.get(
            f"/api/preview-state?session={b['session']}", headers=google_login.headers(ALICE)
        ).json()
        assert [row["id"] for row in shared["sessions"]] == [b["session"]]
        assert [job["id"] for job in shared["jobs"]] == [b["id"]]
        assert "private-bob-log" in json.dumps(shared["events"])
        assert shared["proofs"] == []
        assert not shared["sessions"][0]["writable"]
        assert "lease" not in shared["jobs"][0]
        assert (
            client.get(
                "/api/preview-state?session=" + "0" * 32, headers=google_login.headers(ALICE)
            ).json()["sessions"]
            == []
        )
        assert result["sessions"][0]["writable"]
        assert [job["id"] for job in result["jobs"]] == [a["id"]]
        assert all(event["session"] == a["session"] for event in result["events"])
        assert result["proofs"] == [] and "private-bob" not in json.dumps(result)
        assert result["viewer"] == {"mode": "google", "email": ALICE, "admin": False}
        assert (
            len(client.get("/api/state", headers=google_login.headers(ADMIN)).json()["sessions"])
            == 2
        )
        for path, body in (
            (f"/api/sessions/{b['session']}/context", {"instructions": "change"}),
            (f"/api/sessions/{b['session']}", {"state": "closed"}),
            (f"/api/jobs/{b['id']}/cancel", {}),
            (
                "/api/requests",
                {
                    "session_id": b["session"],
                    "source": "other",
                    "prompt": "steal",
                    "request_key": "steal",
                },
            ),
        ):
            assert (
                client.post(path, headers=google_login.headers(ALICE), json=body).status_code == 404
            )
        assert len(db.snapshot()["jobs"]) == 2


def test_regular_users_cannot_manage_fleet_bindings_or_delivery_recovery(google_login):
    with google_login.client() as client:
        for path in (
            "/api/state",
            "/api/access/bindings",
            "/api/integrations/slack/replies",
            "/api/integrations/linear/replies",
        ):
            assert client.get(path, headers=google_login.headers()).status_code == 403
        for path, body in (
            ("/api/workers/mac/drain", {"draining": True}),
            ("/api/workers/mac/drain", {"draining": False}),
            ("/api/workers/register", {"worker": "mac"}),
            ("/api/workers/mac/revoke", {}),
            ("/api/access/bindings", {"alias": "slack:T123:U123", "email": ALICE}),
        ):
            assert client.post(path, headers=google_login.headers(), json=body).status_code == 403


def test_work_domain_collaborators_share_preview_with_one_controller_and_handoff(
    google_login, monkeypatch
):
    monkeypatch.setattr(live, "REFRESH_SECONDS", 0.1)
    monkeypatch.setattr(live, "AUTHORIZATION_SECONDS", 0.5)
    with google_login.client() as client:
        sid = request(client, google_login.headers())["session"]
        db = client.app.state.store
        claimed = start_job(db, "mac", "test")
        db.finish(claimed["id"], "mac", claimed["lease"], "succeeded", "done")
        # Task grants do not restrict simulator collaboration.
        client.post(
            f"/api/sessions/{sid}/access",
            headers=google_login.headers(ADMIN),
            json={"email": BOB, "access": "deny"},
        ).raise_for_status()
        bob = google_login.headers(BOB)
        assert not client.get(f"/api/preview-state?session={sid}", headers=bob).json()["sessions"][
            0
        ]["writable"]
        with (
            client.websocket_connect(
                f"/worker/live/{sid}?worker=mac",
                headers={"Authorization": "Bearer " + WORKER, **FENCE},
            ) as producer,
            client.websocket_connect(
                f"/api/sessions/{sid}/live", headers={**ORIGIN, **google_login.headers(ALICE)}
            ) as first,
        ):
            assert first.receive_json() == {"controller": True}
            assert producer.receive_json()["kind"] == "keyframe"
            with client.websocket_connect(
                f"/api/sessions/{sid}/live", headers={**ORIGIN, **bob}
            ) as second:
                assert second.receive_json() == {"controller": False}
                assert producer.receive_json()["kind"] == "keyframe"
                packet = b"\x02" + b"\0" * 8 + b"shared-preview"
                producer.send_bytes(packet)
                assert first.receive_bytes() == second.receive_bytes() == packet
                second.send_json({"kind": "home", "id": 70})
                first.send_json({"kind": "home", "id": 71})
                assert producer.receive_json()["id"] == 71
                first.close()
                assert producer.receive_json()["kind"] == "release"
                assert second.receive_json() == {"controller": True}
                second.send_json({"kind": "home", "id": 72})
                assert producer.receive_json()["id"] == 72
                # Logout revokes collaboration on the next background authorization check.
                client.post("/logout", headers=bob, json={}).raise_for_status()
                with pytest.raises(WebSocketDisconnect):
                    second.receive_json()


def test_open_websocket_is_closed_when_verified_identity_expires(google_login):
    google_login.monkeypatch.setattr(
        live, "time", SimpleNamespace(time=ui_access.time.time, monotonic=time.monotonic)
    )
    with google_login.client() as client:
        sid = request(client, google_login.headers())["session"]
        db = client.app.state.store
        start_job(db, "mac", "test")
        with (
            client.websocket_connect(
                f"/worker/live/{sid}?worker=mac",
                headers={"Authorization": "Bearer " + WORKER, **FENCE},
            ) as producer,
            client.websocket_connect(
                f"/api/sessions/{sid}/live", headers={**ORIGIN, **google_login.headers()}
            ) as viewer,
        ):
            assert viewer.receive_json()["controller"]
            producer.receive_json()
            google_login.clock["offset"] += google_signin.SESSION_SECONDS + 1
            with pytest.raises(WebSocketDisconnect):
                viewer.receive_json()


def test_session_preview_availability_requires_a_saved_build(google_login):
    with google_login.client() as client:
        db = client.app.state.store
        job = db.submit("preview", "owner", "preview-source", "task", "agent", "preview-key")
        running = start_job(db, "mac", "test")
        assert running["id"] == job["id"]
        headers = google_login.headers(ADMIN)
        path = f"/api/preview-state?session={job['session']}"
        assert not client.get(path, headers=headers).json()["sessions"][0]["preview_available"]
        with db.connect() as connection:
            connection.execute(
                "UPDATE session_lifecycle SET build=%s WHERE session=%s",
                ('{"job_id":"saved-job"}', job["session"]),
            )
        for endpoint in (path, "/api/state"):
            session = client.get(endpoint, headers=headers).json()["sessions"][0]
            assert session["preview_available"] is True
            assert "build" not in session
            assert session["preview_busy"] is True
        with db.connect() as connection:
            connection.execute("UPDATE jobs SET state='succeeded' WHERE id=%s", (job["id"],))
        assert not client.get(path, headers=headers).json()["sessions"][0]["preview_busy"]
        # Older active requests still fence simulator access when newer follow-ups exist.
        for index in range(21):
            db.submit(
                "preview",
                "owner",
                "preview-source",
                "follow-up",
                "agent",
                str(index),
                session_id=job["session"],
            )
        with db.connect() as connection:
            connection.execute(
                "UPDATE jobs SET state='cancelled' WHERE session=%s", (job["session"],)
            )
        for state in ("queued", "assigned", "running", "cancelling", "interrupted"):
            with db.connect() as connection:
                connection.execute(
                    "UPDATE jobs SET state=%s,start_run=%s,start_epoch=%s WHERE id=%s",
                    (
                        state,
                        None if state in ("queued", "assigned") else running["start_run"],
                        None if state in ("queued", "assigned") else running["start_epoch"],
                        job["id"],
                    ),
                )
            result = client.get(path, headers=headers).json()
            assert len(result["jobs"]) == 20
            assert job["id"] not in {row["id"] for row in result["jobs"]}
            assert result["sessions"][0]["preview_busy"] is True
