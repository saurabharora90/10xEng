"""Worker capacity and live streaming remain independent of unrelated transactions."""

import asyncio
import concurrent.futures
import json
import threading
import time
import uuid

import device_test_support
import psycopg
import pytest
import test_live
from job_support import start_job
from psycopg.conninfo import make_conninfo
from test_live import ORIGIN, setup_client
from test_slack import SECRET, payload, signed

from mobile_dev import database, dispatch_store, live, session_lifecycle, slack, store


def test_busy_worker_does_not_block_another_worker_or_reads():
    db = store.Store()
    first = db.submit("A", "owner", "a", "test", "diagnostic", "a")
    job = start_job(db, "a", "test")
    db.finish(job["id"], "a", job["lease"], "succeeded", "done")
    db.submit("B", "owner", "b", "test", "diagnostic", "b")
    start_job(db, "b", "fixture", accept_jobs=False)
    with concurrent.futures.ThreadPoolExecutor() as pool:
        with db.connect(worker="a"):
            other = pool.submit(start_job, db, "b", "test")
            status = pool.submit(db.worker_status, "a")
            snapshot = pool.submit(db.snapshot)
            assert other.result(timeout=2)["session"] != first["session"]
            assert status.result(timeout=2)["active_jobs"] == 0
            assert len(snapshot.result(timeout=2)["jobs"]) == 2


def test_busy_worker_does_not_block_another_workers_cancellation():
    db = store.Store()
    db.submit("A", "owner", "a", "test", "diagnostic", "a")
    start_job(db, "a", "test")
    db.submit("B", "owner", "b", "test", "diagnostic", "b")
    other = start_job(db, "b", "test")
    with concurrent.futures.ThreadPoolExecutor() as pool:
        with db.connect(worker="a"):
            cancellation = pool.submit(db.cancel, other["id"])
            cancellation.result(timeout=2)
            assert db.worker_status("b")["active_jobs"] == 1
    assert next(j for j in db.snapshot()["jobs"] if j["id"] == other["id"])["state"] == "cancelling"


def test_provider_followup_and_completion_are_atomic_under_contention(tmp_path):
    db = store.Store()
    secret = tmp_path / "slack-signing-secret"
    secret.write_text(SECRET)
    adapter = slack.Slack(secret, "T123", "A123", "U999")

    def receive(target, event):
        body = json.dumps(event).encode()
        headers = signed(body)
        return adapter.ingest(
            body, headers["X-Slack-Request-Timestamp"], headers["X-Slack-Signature"], target
        )

    receive(db, payload())
    job = start_job(
        db, "mac", "test", capability_labels=("agent:claude", "platform:darwin", "simulator:ios")
    )
    names = ["intake-" + uuid.uuid4().hex, "finish-" + uuid.uuid4().hex]
    intake, finish = (
        store.Store(make_conninfo(db.database_url, application_name=name)) for name in names
    )

    def waiting(observer, name):
        until = time.monotonic() + 2
        while time.monotonic() < until:
            if observer.execute(
                "SELECT 1 FROM pg_stat_activity WHERE application_name=%s AND wait_event_type='Lock'",
                (name,),
            ).fetchone():
                return
            time.sleep(0.01)
        raise AssertionError("Expected the transaction to reach the held row")

    with (
        concurrent.futures.ThreadPoolExecutor() as pool,
        psycopg.connect(db.database_url, autocommit=True) as observer,
    ):
        with psycopg.connect(db.database_url) as blocker:
            blocker.execute(
                "SELECT session FROM session_lifecycle WHERE session=%s FOR UPDATE",
                (job["session"],),
            )
            followup = pool.submit(
                receive,
                intake,
                payload("Ev124", ts="1793521001.000002", thread_ts="1793521000.000001"),
            )
            waiting(observer, names[0])
            completion = pool.submit(
                finish.finish, job["id"], "mac", job["lease"], "succeeded", "done"
            )
            waiting(observer, names[1])
        followup.result(timeout=3)
        completion.result(timeout=3)
    assert next(j for j in db.snapshot()["jobs"] if j["id"] == job["id"])["state"] == "succeeded"


def test_simultaneous_workers_cannot_split_one_sessions_jobs():
    db = store.Store()
    for index in range(6):
        db.submit("A", "owner", "a", "test", "diagnostic", str(index))
    barrier = threading.Barrier(8)

    def claim(worker):
        barrier.wait(timeout=5)
        return start_job(db, worker, "test")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        jobs = list(pool.map(claim, [f"mac-{index}" for index in range(8)]))
    claimed = [job for job in jobs if job]
    assert len(claimed) == 1
    assert len({row["worker"] for row in db.snapshot()["jobs"] if row["worker"]}) == 1


@pytest.mark.parametrize("recover", [True, False])
def test_authorization_retries_transient_failure_without_extending_permission(monkeypatch, recover):
    monkeypatch.setattr(live, "REFRESH_SECONDS", 0.01)
    monkeypatch.setattr(live, "AUTHORIZATION_SECONDS", 0.4)

    async def run():
        attempts = 0
        disconnected = []
        check = live.Authorization(lambda: (True, True))
        assert await check.refresh()
        original_deadline = check.state[2]

        def permissions():
            nonlocal attempts
            attempts += 1
            if attempts == 1 or not recover:
                raise TimeoutError("Transient database delay")
            return True, True

        async def disconnect(ws, *, code):
            disconnected.append(code)

        check.check = permissions
        task = asyncio.create_task(check.watch(None, disconnect))
        await asyncio.sleep(0.32)
        if recover:
            assert attempts >= 2 and check.allowed() and not disconnected
            # A real negative result must still revoke immediately.
            check.check = lambda: (False, False)
        else:
            assert check.state[2] == original_deadline
        await asyncio.wait_for(task, 1)
        assert disconnected == [1008] and not check.allowed()

    asyncio.run(run())


def test_stream_survives_publisher_contention_and_transient_authorization_failure(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(test_live, "WORKER", device_test_support.token("mac"))
    monkeypatch.setattr(live, "REFRESH_SECONDS", 0.1)
    monkeypatch.setattr(live, "AUTHORIZATION_SECONDS", 1)
    client, session, headers = setup_client(tmp_path)
    original = live.Relay.permissions
    checks = 0

    def permissions(*args):
        nonlocal checks
        checks += 1
        if checks in (5, 6):
            raise TimeoutError("Transient database delay")
        return original(*args)

    monkeypatch.setattr(live.Relay, "permissions", permissions)

    db = client.app.state.store
    with (
        client,
        client.websocket_connect(f"/worker/live/{session}?worker=mac", headers=headers) as producer,
        client.websocket_connect(f"/api/sessions/{session}/live", headers=ORIGIN) as viewer,
    ):
        assert viewer.receive_json() == {"controller": True}
        assert producer.receive_json()["kind"] == "keyframe"
        # Model a stalled publisher without inheriting its operation budget into
        # TestClient's separate HTTP requests via Python's context variables.
        with database.connect(db.database_url, resource="slack-replies"):
            for index in range(80):
                frame = b"\x02" + index.to_bytes(8, "big") + b"frame"
                producer.send_bytes(frame)
                assert viewer.receive_bytes() == frame
                if index % 20 == 0:
                    client.post(
                        "/worker/preview", headers=headers, json={"worker": "mac"}
                    ).raise_for_status()
                time.sleep(0.05)
        assert checks > 8
        viewer.send_json({"kind": "home", "id": 101})
        assert producer.receive_json()["id"] == 101


def test_idle_simulator_keeps_connection_and_resumes_frames(tmp_path, monkeypatch):
    monkeypatch.setattr(test_live, "WORKER", device_test_support.token("mac"))
    monkeypatch.setattr(live, "REFRESH_SECONDS", 0.1)
    monkeypatch.setattr(live, "AUTHORIZATION_SECONDS", 0.5)
    client, session, headers = setup_client(tmp_path)
    with (
        client,
        client.websocket_connect(f"/worker/live/{session}?worker=mac", headers=headers) as producer,
        client.websocket_connect(f"/api/sessions/{session}/live", headers=ORIGIN) as viewer,
    ):
        assert viewer.receive_json() == {"controller": True}
        assert producer.receive_json()["kind"] == "keyframe"
        # Longer than both the former producer timeout and browser silence timeout.
        started = time.monotonic()
        while time.monotonic() - started < 11:
            assert viewer.receive_json() == {"heartbeat": True}
        frame = b"\x02" + b"\0" * 8 + b"resumed"
        producer.send_bytes(frame)
        assert viewer.receive_bytes() == frame
        viewer.send_json({"kind": "home", "id": 4})
        assert producer.receive_json()["id"] == 4


def test_worker_poll_restores_connected_viewer_demand_after_expiry():
    db = store.Store()
    db.submit("A", "owner", "a", "test", "diagnostic", "a")
    job = start_job(db, "a", "test")
    db.finish(job["id"], "a", job["lease"], "succeeded", "done")
    identity = session_lifecycle.view(db, job["session"])
    with db.connect() as connection:
        connection.execute("DELETE FROM preview_viewers WHERE id=%s", (identity,))
        connection.execute("UPDATE preview_requests SET keep_until=0")
    viewers = [(identity, job["session"])]
    assert session_lifecycle.plan(db, "other", viewers=viewers) == []
    assert session_lifecycle.plan(db, "a", viewers=viewers) == [job["session"]]
    with db.read() as connection:
        row = connection.execute(
            "SELECT * FROM preview_viewers WHERE id=%s", (identity,)
        ).fetchone()
    assert row["session"] == job["session"] and row["deadline"] > time.time()
    session_lifecycle.acknowledge(db, "a", job["session"], "error", "Native preview failed")
    assert session_lifecycle.plan(db, "a", viewers=viewers) == []
    with db.read() as connection:
        assert connection.execute("SELECT error FROM preview_requests").fetchone()["error"] == (
            "Native preview failed"
        )
    session_lifecycle.leave(db, identity)
    with db.read() as connection:
        assert connection.execute("SELECT * FROM preview_viewers").fetchone() is None


def test_expired_status_is_read_only_and_stale_completion_is_rejected():
    db = store.Store()
    db.submit("A", "owner", "a", "test", "diagnostic", "a")
    job = start_job(db, "a", "test")
    with db.connect() as connection:
        connection.execute("UPDATE jobs SET deadline=0")
    assert db.worker_status("a")["interrupted_jobs"] == 1
    assert db.snapshot()["jobs"][0]["state"] == "interrupted"
    with db.read() as connection:
        assert connection.execute("SELECT state FROM jobs").fetchone()["state"] == "running"
    with pytest.raises(store.Conflict):
        db.finish(job["id"], "a", job["lease"], "succeeded", "late")
    assert dispatch_store.Outbox(db).claim() is None
