"""Real lock contention cannot block unrelated media/input; stale authority fails closed."""

import asyncio
import concurrent.futures
import contextlib
import json
import threading
import time

import device_test_support
import psycopg
import pytest
import test_live
from app_support import start_job as claim_job
from google_test_support import ALICE
from google_test_support import google_login as google_login
from starlette.websockets import WebSocketDisconnect
from test_live import ORIGIN, setup_client
from test_preview_protocol import audio

from mobile_dev import database, live, session_lifecycle, worker_auth, worker_instances


@pytest.fixture(autouse=True)
def identity(monkeypatch):
    monkeypatch.setattr(test_live, "WORKER", device_test_support.token("mac"))
    monkeypatch.setattr(live, "REFRESH_SECONDS", 0.1)
    monkeypatch.setattr(live, "AUTHORIZATION_SECONDS", 0.5)


def test_status_authentication_and_fence_reads_bypass_the_scheduler_lock(tmp_path, database_url):
    client, session, headers = setup_client(tmp_path)
    db = client.app.state.store
    fence = worker_instances.Fence.from_headers(
        "mac", {key.lower(): value for key, value in headers.items()}
    )
    with client, concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        with psycopg.connect(database_url) as lock:
            lock.execute("SELECT pg_advisory_xact_lock(210031)")
            status = pool.submit(client.get, f"/api/preview-state?session={session}")
            credentials = pool.submit(
                worker_auth.WorkerAuth(db).authenticate, headers["Authorization"]
            )
            validation = pool.submit(worker_instances.validate, db, fence)
            assert status.result(timeout=1.5).status_code == 200
            assert credentials.result(timeout=1.5)["worker"] == "mac"
            validation.result(timeout=1.5)


def test_preview_admission_tolerates_scheduling_wait_without_extending_authority(
    tmp_path, database_url, monkeypatch
):
    client, session, _ = setup_client(tmp_path)
    entered, proceed = threading.Event(), threading.Event()
    original = session_lifecycle.view
    monkeypatch.setattr(live, "DEMAND_SECONDS", 4)

    def view(*args):
        entered.set()
        assert proceed.wait(3)
        return original(*args)

    monkeypatch.setattr(session_lifecycle, "view", view)
    with (
        client,
        client.websocket_connect(f"/api/sessions/{session}/live", headers=ORIGIN) as viewer,
    ):
        assert entered.wait(1.5)
        with psycopg.connect(database_url) as lock:
            lock.execute("SELECT pg_advisory_xact_lock(210031)")
            proceed.set()
            time.sleep(2.2)  # Longer than the cached authority as well as its read budget.
        assert viewer.receive_json()["preview_state"] == "queued"


def test_admission_rechecks_permissions_and_cleans_demand_when_access_is_lost(
    tmp_path, monkeypatch
):
    client, session, _ = setup_client(tmp_path)
    db = client.app.state.store
    original = session_lifecycle.view

    def view(*args):
        identity = original(*args)
        with db.connect() as connection:
            connection.execute("UPDATE sessions SET state='closed' WHERE id=%s", (session,))
        return identity

    monkeypatch.setattr(session_lifecycle, "view", view)
    with client:
        with client.websocket_connect(f"/api/sessions/{session}/live", headers=ORIGIN) as viewer:
            with pytest.raises(WebSocketDisconnect):
                viewer.receive_json()
        with db.read() as connection:
            assert not connection.execute(
                "SELECT 1 FROM preview_viewers WHERE session=%s", (session,)
            ).fetchone()


def test_google_session_reads_bypass_the_scheduler_lock(google_login, database_url):
    headers = google_login.headers(ALICE)
    with google_login.client() as client, concurrent.futures.ThreadPoolExecutor() as pool:
        with psycopg.connect(database_url) as lock:
            lock.execute("SELECT pg_advisory_xact_lock(210031)")
            response = pool.submit(client.get, "/api/preview-state", headers=headers)
            assert response.result(timeout=1.5).status_code == 200


def test_slow_worker_status_reads_do_not_hold_the_scheduler_lock(tmp_path, monkeypatch):
    client, _, _ = setup_client(tmp_path)
    db = client.app.state.store
    entered, release = threading.Event(), threading.Event()
    original = db.read

    @contextlib.contextmanager
    def slow_read():
        with original() as connection:
            entered.set()
            assert release.wait(3)
            yield connection

    monkeypatch.setattr(db, "read", slow_read)
    with concurrent.futures.ThreadPoolExecutor() as pool:
        status = pool.submit(db.worker_status, "mac")
        try:
            assert entered.wait(1.5)
            # Expiration still runs as a write, but the following status queries do not.
            with database.budget(0.5), db.connect() as connection:
                assert connection.execute("SELECT 1 AS ok").fetchone()["ok"] == 1
        finally:
            release.set()
        assert status.result(timeout=1.5)["worker"] == "mac"


def two_sessions(tmp_path):
    client, a, headers = setup_client(tmp_path)
    db = client.app.state.store
    first = db.snapshot()["jobs"][0]
    db.finish(first["id"], "mac", first["lease"], "succeeded", "done")
    b = client.post(
        "/api/requests", json={"owner": "B", "source": "b", "prompt": "B", "request_key": "b"}
    ).json()["session"]
    assert (
        claim_job(client, json={"worker": "mac", "max_active_sessions": 2}, headers=headers).json()[
            "assignment"
        ]["session"]
        == b
    )
    return client, a, b, headers


@pytest.mark.parametrize("operation", ["typing", "revoke"])
def test_global_database_lock_does_not_block_other_preview_or_touch(
    tmp_path, database_url, monkeypatch, operation
):
    client, a, b, headers = two_sessions(tmp_path)
    db = client.app.state.store
    entered = threading.Event()
    name = "enqueue_action" if operation == "typing" else "revoke_worker"
    original = getattr(db, name)

    def held(*args, **kwargs):
        entered.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(db, name, held)
    with (
        client,
        client.websocket_connect(f"/worker/live/{a}?worker=mac", headers=headers) as pa,
        client.websocket_connect(f"/worker/live/{b}?worker=mac", headers=headers) as pb,
        client.websocket_connect(f"/api/sessions/{a}/live", headers=ORIGIN) as va,
        client.websocket_connect(f"/api/sessions/{b}/live", headers=ORIGIN) as vb,
        concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool,
    ):
        assert va.receive_json() == vb.receive_json() == {"controller": True}
        assert pa.receive_json()["kind"] == pb.receive_json()["kind"] == "keyframe"
        video, sound = b"\x02" + b"\0" * 8 + b"frame", audio(timestamp=1)

        def healthy():
            pb.send_bytes(video)
            assert vb.receive_bytes() == video
            pb.send_bytes(sound)
            assert vb.receive_bytes() == sound
            vb.send_json({"kind": "home", "id": 22})
            return pb.receive_json()

        with psycopg.connect(database_url) as lock:
            lock.execute("SELECT pg_advisory_xact_lock(210031)")
            if operation == "typing":
                pending = pool.submit(va.send_json, {"kind": "text", "text": "hello", "id": 11})
            else:
                pending = pool.submit(
                    client.post,
                    "/api/workers/mac/revoke",
                    headers={"Authorization": "Bearer " + test_live.UI},
                    json={},
                )
            assert entered.wait(0.4)
            # All SQL transactions are blocked, but cached authorization still permits media/input.
            assert pool.submit(healthy).result(timeout=0.4)["id"] == 22
        pending.result(timeout=2)
        if operation == "typing":
            assert pool.submit(va.receive_json).result(timeout=2) == {
                "id": 11,
                "ok": True,
                "queued": True,
            }
            assert (
                db.preview_poll("mac")["actions"][0]["payload"]
                == '{"kind": "text", "text": "hello"}'
            )


@pytest.mark.parametrize("change", ["credential", "instance"])
def test_idle_producer_revocation_does_not_wait_for_media(tmp_path, change, monkeypatch):
    monkeypatch.setattr(live, "REFRESH_SECONDS", 0.1)
    monkeypatch.setattr(live, "AUTHORIZATION_SECONDS", 0.5)
    client, sid, headers = setup_client(tmp_path)
    db = client.app.state.store
    with (
        client,
        client.websocket_connect(f"/worker/live/{sid}?worker=mac", headers=headers) as producer,
        concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool,
    ):
        if change == "credential":
            # Bypass the HTTP relay-close shortcut: the periodic check must discover this itself.
            db.revoke_worker("mac")
        else:
            with db.connect() as connection:
                connection.execute("UPDATE worker_instances SET deadline=0 WHERE worker='mac'")

        def closed():
            with pytest.raises(WebSocketDisconnect):
                producer.receive_json()

        pool.submit(closed).result(timeout=2.3)


def test_worker_renewal_returns_retryable_failure_and_recovers_after_a_write_blocker(
    tmp_path, database_url
):
    client, _, headers = setup_client(tmp_path)
    headers = {**headers, "X-Mobile-Dev-Worker": "mac"}
    with client, concurrent.futures.ThreadPoolExecutor() as pool:
        with psycopg.connect(database_url) as blocker:
            blocker.execute("SELECT pg_advisory_xact_lock(210031)")
            response = pool.submit(client.post, "/worker/instance/renew", headers=headers).result(
                timeout=7
            )
            assert response.status_code == 503
            assert response.headers["Retry-After"] == "1"
            assert "X-Mobile-Dev-Fence-Lost" not in response.headers
        client.post("/worker/instance/renew", headers=headers).raise_for_status()
        status = client.get("/worker/status?worker=mac", headers=headers).json()
        assert status["instance"]["active"] and status["instance"]["epoch"] == 1


def test_lock_wait_budget_is_real_and_later_transactions_remain_usable(database_url):
    with psycopg.connect(database_url) as lock:
        lock.execute("SELECT pg_advisory_xact_lock(210031)")
        started = time.monotonic()
        with pytest.raises((psycopg.Error, TimeoutError)), database.budget(0.15):
            with database.connect(database_url):
                raise AssertionError("Lock unexpectedly acquired")
        assert time.monotonic() - started < 0.7
    with database.connect(database_url) as connection:
        assert connection.execute("SELECT 1 AS ready").fetchone()["ready"] == 1


def test_refresh_never_overlaps_or_reauthorizes_after_a_late_result(monkeypatch):
    monkeypatch.setattr(live, "REFRESH_SECONDS", 0.05)
    monkeypatch.setattr(live, "AUTHORIZATION_SECONDS", 0.15)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def check():
        calls.append(1)
        if len(calls) > 1:
            started.set()
            release.wait(2)
            finished.set()
        return True, True

    async def run():
        authorization = live.Authorization(check)
        assert await authorization.refresh()
        closed = asyncio.Event()

        async def disconnect(_ws, code):
            assert code == 1008
            closed.set()

        watcher = asyncio.create_task(authorization.watch(None, disconnect))
        try:
            await asyncio.wait_for(closed.wait(), 0.6)
            assert started.is_set() and not authorization.allowed()
            assert len(calls) == 2
            release.set()
            await asyncio.to_thread(finished.wait, 1)
            await asyncio.sleep(0.02)
            assert not authorization.allowed() and len(calls) == 2
        finally:
            release.set()
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    asyncio.run(run())


def test_explicit_invalidation_cannot_be_undone_by_an_inflight_check(monkeypatch):
    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def check(*args, **kwargs):
            started.set()
            await release.wait()
            return True, True

        monkeypatch.setattr(live, "database_work", check)
        authorization = live.Authorization(None)
        refresh = asyncio.create_task(authorization.refresh())
        await started.wait()
        authorization.invalidate()
        release.set()
        assert not await refresh
        assert not authorization.allowed()

    asyncio.run(run())


def test_read_only_preview_checks_skip_scheduling_lock_and_reject_writes(database_url):
    with psycopg.connect(database_url) as lock:
        lock.execute("SELECT pg_advisory_xact_lock(210031)")
        with database.budget(0.2), database.connect(database_url, read_only=True) as connection:
            assert connection.execute("SELECT 1 AS value").fetchone()["value"] == 1
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                connection.execute("CREATE TABLE forbidden_preview_write(id integer)")


def test_stream_survives_scheduling_contention_beyond_authority_expiry(
    tmp_path, database_url, monkeypatch
):
    monkeypatch.setattr(live, "REFRESH_SECONDS", 0.1)
    monkeypatch.setattr(live, "AUTHORIZATION_SECONDS", 0.5)
    client, sid, headers = setup_client(tmp_path)
    with (
        client,
        client.websocket_connect(f"/worker/live/{sid}?worker=mac", headers=headers) as producer,
        client.websocket_connect(f"/api/sessions/{sid}/live", headers=ORIGIN) as viewer,
    ):
        assert viewer.receive_json() == {"controller": True}
        assert producer.receive_json()["kind"] == "keyframe"
        with psycopg.connect(database_url) as lock:
            lock.execute("SELECT pg_advisory_xact_lock(210031)")
            # Read authority must refresh despite an unrelated scheduling transaction.
            time.sleep(live.AUTHORIZATION_SECONDS + 0.3)
            packet = b"\x02" + b"\0" * 8 + b"still-live"
            producer.send_bytes(packet)
            for _ in range(5):
                message = viewer.receive()
                if message.get("bytes") == packet:
                    break
                assert json.loads(message["text"]) == {"heartbeat": True}
            else:
                raise AssertionError("Video did not survive scheduling contention")


def test_idle_framebuffer_remains_connected_without_video_packets(tmp_path):
    client, sid, headers = setup_client(tmp_path)
    with (
        client,
        client.websocket_connect(f"/worker/live/{sid}?worker=mac", headers=headers) as producer,
        client.websocket_connect(f"/api/sessions/{sid}/live", headers=ORIGIN) as viewer,
    ):
        assert viewer.receive_json() == {"controller": True}
        assert producer.receive_json()["kind"] == "keyframe"
        # Native capture may emit nothing for an unchanged screen. This exceeds the old
        # producer idle cutoff; transport/authorization liveness must still be independent.
        for _ in range(11):
            assert viewer.receive_json() == {"heartbeat": True}
        packet = b"\x02" + b"\0" * 8 + b"next-frame"
        producer.send_bytes(packet)
        assert viewer.receive_bytes() == packet
