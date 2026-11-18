"""Real HTTP/SQL fencing with per-Mac credentials, without fleet access."""

import asyncio
import concurrent.futures
import sys
import threading
import time
from types import SimpleNamespace

import device_test_support
import httpx
import pytest
from app_support import start_job as claim_job
from fastapi.testclient import TestClient
from job_support import start_job
from starlette.websockets import WebSocketDisconnect
from test_worker import make_worker

from mobile_dev import device_credentials, server, store, worker_instances
from mobile_dev.execution import Aborted

UI, WORKER = "u" * 32, ""
INSTALLATION, FIRST, SECOND = "a" * 32, "b" * 32, "c" * 32


@pytest.fixture
def setup(tmp_path, request, monkeypatch):
    monkeypatch.setenv("MOBILE_DEV_DATABASE_URL", request.getfixturevalue("database_url"))
    app = server.create_app(UI)
    db = app.state.store
    db.register_worker("mac")
    device_test_support.enroll(db, "mac")
    db.set_worker_drain("mac", False)
    with TestClient(app) as client:
        yield SimpleNamespace(app=app, db=db, client=client)


def headers(run=FIRST, epoch=1):
    return {
        "Authorization": "Bearer " + WORKER,
        "X-Mobile-Dev-Worker": "mac",
        "X-Mobile-Dev-Run": run,
        "X-Mobile-Dev-Epoch": str(epoch),
    }


def acquire(s, run=FIRST, installation=INSTALLATION):
    return s.client.post(
        "/worker/instance/acquire",
        headers=headers(),
        json={"worker": "mac", "installation": installation, "run": run},
    )


def expire(s):
    with s.db.connect() as connection:
        connection.execute("UPDATE worker_instances SET deadline=0 WHERE worker='mac'")


@pytest.mark.parametrize("stop", ["cancel", "close", "close-reopen", "session-expired"])
def test_expired_leases_allow_only_authenticated_explicit_stop_reads(setup, stop):
    s = setup
    acquire(s).raise_for_status()
    s.db.submit("test", "user", "test", "task", "diagnostic", "test")
    job = claim_job(s.client, headers=headers(), json={"worker": "mac"}).json()["assignment"]
    with s.db.connect() as connection:
        connection.execute("UPDATE jobs SET deadline=0 WHERE id=%s", (job["id"],))
        s.db.expire(connection)
    expire(s)
    body = {"worker": "mac", "lease": job["lease"]}
    path = f"/worker/jobs/{job['id']}/stop-request"
    assert s.client.post(path, json=body).status_code == 401
    assert s.client.post(path, headers=headers(), json=body | {"lease": "wrong"}).status_code == 409
    assert s.client.post(path, headers=headers(), json=body).json() == {"cancel": False}
    with s.db.connect() as connection:
        assert (
            connection.execute("SELECT deadline FROM jobs WHERE id=%s", (job["id"],)).fetchone()[
                "deadline"
            ]
            == 0
        )
        assert (
            connection.execute(
                "SELECT deadline FROM worker_instances WHERE worker='mac'"
            ).fetchone()["deadline"]
            == 0
        )
    assert (
        s.client.post(
            f"/worker/jobs/{job['id']}/heartbeat", headers=headers(), json=body
        ).status_code
        == 409
    )
    if stop == "cancel":
        s.db.cancel(job["id"])
    else:
        s.db.set_session_state(job["session"], "expired" if stop == "session-expired" else "closed")
        if stop == "close-reopen":
            s.db.set_session_state(job["session"], "open")
    assert s.client.post(path, headers=headers(), json=body).json() == {"cancel": True}


def test_racing_processes_cannot_share_a_worker_name_and_retries_are_idempotent(setup):
    s = setup
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda run: acquire(s, run), (FIRST, SECOND)))
    assert sorted(r.status_code for r in responses) == [200, 409]
    lease = next(r.json() for r in responses if r.status_code == 200)
    assert lease["epoch"] == 1 and lease["ttl"] == 60
    assert acquire(s, lease["run"]).json() == lease
    expire(s)
    assert acquire(s, installation="d" * 32).json() == {"detail": "worker_state_mismatch"}
    assert acquire(s, SECOND if lease["run"] == FIRST else FIRST).json()["epoch"] == 2


def test_new_instance_delivers_saved_completion_without_claiming_again(setup):
    s = setup
    acquire(s).raise_for_status()
    s.db.submit("task", "user", "source", "fix", "agent", "request")
    job = claim_job(s.client, headers=headers(), json={"worker": "mac"}).json()["assignment"]
    with s.db.connect() as connection:
        connection.execute("UPDATE jobs SET deadline=0 WHERE id=%s", (job["id"],))
        s.db.expire(connection)
    expire(s)
    path = f"/worker/jobs/{job['id']}/reconcile"
    body = {"worker": "mac", "lease": job["lease"]}
    assert s.client.post(path, headers=headers(), json=body).status_code == 409
    acquire(s, SECOND).raise_for_status()
    current = headers(SECOND, 2)
    assert s.client.post(path, headers=current, json=body).json() == {"state": "running"}
    response = s.client.post(
        f"/worker/jobs/{job['id']}/finish",
        headers=current,
        json=body | {"state": "succeeded", "message": "Saved final result"},
    )
    response.raise_for_status()
    assert s.client.post(path, headers=current, json=body).json() == {"state": "succeeded"}
    assert s.db.snapshot()["jobs"][0]["result"] == "Saved final result"


def test_heartbeat_discards_output_and_finish_preserves_response(setup):
    s = setup
    acquire(s).raise_for_status()
    s.db.submit("test", "user", "test", "task", "diagnostic", "test")
    job = claim_job(s.client, headers=headers(), json={"worker": "mac"}).json()["assignment"]
    before = s.db.snapshot()["events"]
    response = s.client.post(
        f"/worker/jobs/{job['id']}/heartbeat",
        headers=headers(),
        json={"worker": "mac", "lease": job["lease"], "message": "raw output\x00"},
    )
    assert response.status_code == 200 and response.json() == {"cancel": False}
    assert s.db.snapshot()["events"] == before
    response = s.client.post(
        f"/worker/jobs/{job['id']}/finish",
        headers=headers(),
        json={
            "worker": "mac",
            "lease": job["lease"],
            "state": "succeeded",
            "message": "Final response\x00 https://github.com/example/mobile-app/pull/42",
        },
    )
    response.raise_for_status()
    assert s.db.snapshot()["jobs"][0]["result"] == (
        "Final response https://github.com/example/mobile-app/pull/42"
    )


def test_process_coordination_fields_do_not_replace_device_authentication(setup):
    s = setup
    acquire(s).raise_for_status()
    s.db.submit("T", "O", "S", "task", "diagnostic", "one")
    public_headers = {key: value for key, value in headers().items() if key != "Authorization"}
    assert claim_job(s.client, headers=public_headers, json={"worker": "mac"}).status_code == 401
    assert (
        s.client.post(
            "/worker/instance/acquire",
            headers=public_headers,
            json={"worker": "mac", "installation": INSTALLATION, "run": FIRST},
        ).status_code
        == 401
    )
    assert s.db.snapshot()["jobs"][0]["state"] == "queued"


def test_stale_process_cannot_mutate_jobs_recover_or_consume_preview_actions(setup):
    s = setup
    assert acquire(s).status_code == 200
    job = s.db.submit("T", "O", "S", "task", "diagnostic", "one")
    claim = claim_job(s.client, headers=headers(), json={"worker": "mac"}).json()["assignment"]
    expire(s)
    assert acquire(s, SECOND).json()["epoch"] == 2
    for path, body in (
        ("/worker/recover", {"worker": "mac"}),
        ("/worker/preview", {"worker": "mac"}),
        ("/worker/presence", {"worker": "mac", "admitted": True}),
        ("/worker/instance/renew", {"worker": "mac"}),
        ("/worker/instance/release", {"worker": "mac"}),
        (f"/worker/jobs/{job['id']}/heartbeat", {"worker": "mac", "lease": claim["lease"]}),
        (
            f"/worker/jobs/{job['id']}/finish",
            {
                "worker": "mac",
                "lease": claim["lease"],
                "state": "succeeded",
                "message": "stale",
            },
        ),
    ):
        response = s.client.post(path, headers=headers(), json=body)
        assert response.status_code == 409 and response.headers["X-Mobile-Dev-Fence-Lost"] == "1"
    assert s.db.snapshot()["jobs"][0]["state"] == "running"
    # The check is also inside the serialized mutation transaction, not just
    # in an HTTP dependency that could race with a replacement process.
    with worker_instances.scope(s.db, worker_instances.Fence("mac", FIRST, 1)):
        with pytest.raises(worker_instances.Lost):
            s.db.set_worker_drain("mac", True)
    assert not s.db.worker_status("mac")["draining"]
    assert (
        s.client.post(
            "/worker/recover", headers=headers(SECOND, 2), json={"worker": "mac"}
        ).status_code
        == 200
    )
    assert s.db.snapshot()["jobs"][0]["state"] == "cancelled"
    assert len(s.db.snapshot()["jobs"]) == 1  # Recovery never replays the agent.


def test_release_and_disable_permanently_fence_old_generations(setup):
    s = setup
    assert acquire(s).status_code == 200
    assert s.client.post("/worker/instance/release", headers=headers()).status_code == 200
    assert acquire(s, SECOND).json()["epoch"] == 2
    s.db.revoke_worker("mac")
    s.db.enable_worker("mac")
    assert s.client.post("/worker/instance/renew", headers=headers(SECOND, 2)).status_code == 401
    ticket = device_credentials.issue(s.db, "mac")["ticket"]
    replacement = device_credentials.new_token()
    device_credentials.enroll(s.db, ticket, replacement, expected_worker="mac")
    result = s.client.post(
        "/worker/instance/acquire",
        headers=headers() | {"Authorization": "Bearer " + replacement},
        json={"worker": "mac", "installation": INSTALLATION, "run": SECOND},
    )
    assert result.json()["epoch"] == 4
    assert s.db.worker_status("mac")["draining"]


def test_http_start_cannot_commit_after_instance_changes_past_authorization(setup, monkeypatch):
    s = setup
    acquire(s).raise_for_status()
    job = s.db.submit("T", "O", "S", "task", "diagnostic", "one")
    s.client.post(
        "/worker/presence", headers=headers(), json={"worker": "mac", "admitted": True}
    ).raise_for_status()
    assigned = s.db.assign("mac")
    assert assigned["id"] == job["id"]
    entered, resume = threading.Event(), threading.Event()
    original = s.db.start_assignment

    def stalled(*args, **kwargs):
        entered.set()
        assert resume.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(s.db, "start_assignment", stalled)
    with concurrent.futures.ThreadPoolExecutor() as pool:
        future = pool.submit(
            s.client.post,
            f"/worker/jobs/{job['id']}/start",
            headers=headers(),
            json={"worker": "mac", "lease": assigned["lease"]},
        )
        try:
            assert entered.wait(5)
            expire(s)
            acquire(s, SECOND).raise_for_status()
        finally:
            resume.set()
        assert future.result(timeout=5).status_code == 409
    assert s.db.snapshot()["jobs"][0]["state"] == "assigned"


def test_preview_replacement_closes_old_producer_and_rejects_old_handshake(setup):
    s = setup
    acquire(s).raise_for_status()
    job = s.db.submit("T", "O", "S", "task", "diagnostic", "one")
    start_job(s.db, "mac", "test")
    path = f"/worker/live/{job['session']}?worker=mac"
    with s.client.websocket_connect(path, headers=headers()) as producer:
        expire(s)
        acquire(s, SECOND).raise_for_status()
        with pytest.raises(WebSocketDisconnect):
            producer.receive_json()
    with pytest.raises(WebSocketDisconnect):
        with s.client.websocket_connect(path, headers=headers()):
            pass
    with s.client.websocket_connect(path, headers=headers(SECOND, 2)):
        pass


def test_credential_response_is_withheld_if_instance_is_replaced_during_mint(monkeypatch):
    entered, resume = threading.Event(), threading.Event()

    def mint():
        entered.set()
        assert resume.wait(5)
        return SimpleNamespace(payload=lambda: {"token": "must-not-be-returned"})

    monkeypatch.setattr(
        server.github_app.GitHubApp, "from_env", lambda db, sdk: SimpleNamespace(agent_token=mint)
    )
    app = server.create_app(UI)
    s = SimpleNamespace(app=app, db=app.state.store)
    s.db.register_worker("mac")
    device_test_support.enroll(s.db, "mac")
    s.db.set_worker_drain("mac", False)
    with TestClient(app) as client:
        s.client = client
        acquire(s).raise_for_status()
        job = s.db.submit("T", "O", "S", "task", "agent", "one")
        claim = start_job(s.db, "mac", "test", ["agent"])
        with concurrent.futures.ThreadPoolExecutor() as pool:
            future = pool.submit(
                client.post,
                f"/worker/jobs/{job['id']}/github-token",
                headers=headers(),
                json={"worker": "mac", "lease": claim["lease"]},
            )
            try:
                assert entered.wait(5)
                expire(s)
                acquire(s, SECOND).raise_for_status()
            finally:
                resume.set()
            response = future.result(timeout=5)
    assert response.status_code == 409 and "must-not-be-returned" not in response.text


def test_database_restart_preserves_state_binding_and_generation(database_url, monkeypatch):
    original = store.Store()
    original.register_worker("mac")
    worker_instances.acquire(original, "mac", INSTALLATION, FIRST)
    worker_instances.release(original, worker_instances.Fence("mac", FIRST, 1))
    migrated = store.Store(database_url=database_url)
    with pytest.raises(worker_instances.Lost, match="worker_state_mismatch"):
        worker_instances.acquire(migrated, "mac", "d" * 32, SECOND)
    assert worker_instances.acquire(migrated, "mac", INSTALLATION, SECOND)["epoch"] == 2


@pytest.mark.parametrize("failure", ["fenced"])
def test_native_lease_loss_preserves_active_command_and_prevents_new_work(tmp_path, failure):
    async def run():
        instance = make_worker(tmp_path)
        await instance.client.aclose()

        async def transport(request):
            if request.url.path.endswith("/acquire"):
                return httpx.Response(200, json={"run": instance.run_id, "epoch": 1, "ttl": 15})
            if request.url.path.endswith("/release"):
                return httpx.Response(409, json={"detail": "worker_instance_lost"})
            assert request.url.path.endswith("/renew")
            if failure == "fenced":
                return httpx.Response(
                    409,
                    json={"detail": "worker_instance_lost"},
                    headers={"X-Mobile-Dev-Fence-Lost": "1"},
                )
            if failure == "unavailable":
                raise httpx.ConnectError("synthetic coordinator outage")
            if failure == "late_ack":
                instance.instance_deadline = time.monotonic() - 1
                return httpx.Response(200, json={"ttl": 15})
            # The client cannot extend its deadline on an unconfirmed renewal,
            # even if a server might have committed it before losing the reply.
            return httpx.Response(503)

        instance.client = httpx.AsyncClient(
            base_url="http://coordinator.test", transport=httpx.MockTransport(transport)
        )
        task = None
        try:
            await instance.acquire_instance(INSTALLATION)
            instance.job = {"id": "d" * 32, "session": "e" * 32}
            marker = tmp_path / "command-started"
            release = tmp_path / "release-command"
            task = asyncio.create_task(
                instance.command(
                    [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; import time; "
                        f"Path({str(marker)!r}).touch(); p = Path({str(release)!r}); "
                        "exec('while not p.exists(): time.sleep(0.01)'); print('finished')",
                    ]
                )
            )
            deadline = time.monotonic() + 5
            while not marker.exists():
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)
            instance.instance_deadline = time.monotonic() + 0.15
            await instance.renew_instance()
            assert instance.shutdown.is_set() and not instance.stop.is_set()
            assert not task.done()
            release.touch()
            assert (await asyncio.wait_for(task, 3)).strip() == "finished"
            instance.job = None
            with pytest.raises(Aborted):
                await instance.command([sys.executable, "-c", "print('must not run')"])
            with pytest.raises(Aborted):
                await instance.command(
                    [sys.executable, "-c", "print('must not run')"], job_bound=False
                )
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await instance.stop_instance(None)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_same_process_can_renew_after_expiry_but_takeover_and_release_are_fenced(setup):
    s = setup
    db = s.db
    acquire(s)
    fence = worker_instances.Fence("mac", FIRST, 1)
    with db.connect() as connection:
        connection.execute("UPDATE worker_instances SET deadline=1 WHERE worker='mac'")
    assert worker_instances.renew(db, fence) == {"ttl": 60}
    worker_instances.release(db, fence)
    with pytest.raises(worker_instances.Lost):
        worker_instances.renew(db, fence)
    worker_instances.acquire(db, "mac", INSTALLATION, SECOND)
    with pytest.raises(worker_instances.Lost):
        worker_instances.renew(db, fence)


@pytest.mark.parametrize("failure", ["network", "unavailable", "rate_limited", "request_timeout"])
def test_worker_reconnects_after_network_outage_without_restarting_local_work(tmp_path, failure):
    async def run():
        instance = make_worker(tmp_path)
        await instance.client.aclose()
        attempts, restored = [], asyncio.Event()

        async def transport(request):
            attempts.append(request.url.path)
            if len(attempts) == 1:
                if failure == "network":
                    raise httpx.ConnectError("offline")
                return httpx.Response(
                    {"unavailable": 503, "rate_limited": 429, "request_timeout": 408}[failure]
                )
            restored.set()
            return httpx.Response(200, json={"ttl": 60})

        instance.client = httpx.AsyncClient(
            base_url="http://coordinator.test", transport=httpx.MockTransport(transport)
        )
        instance.instance = {"epoch": 1, "ttl": 60}
        instance.instance_deadline = time.monotonic() - 1
        instance.job = {"id": "a" * 32, "session": "b" * 32}
        renewal = asyncio.create_task(instance.renew_instance())
        try:
            await asyncio.wait_for(restored.wait(), 5)
            assert instance.instance_deadline > time.monotonic()
            assert not instance.shutdown.is_set() and not instance.stop.is_set()
            instance.check_instance_deadline()
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("ownership", ["renewal_pending", "fenced"])
def test_preview_reconnect_preserves_running_command(tmp_path, monkeypatch, ownership):
    async def run():
        instance = make_worker(tmp_path)
        instance.instance = {"epoch": 1, "ttl": 60}
        instance.instance_deadline = time.monotonic() + 60
        instance.job = {"id": "d" * 32, "session": "e" * 32}
        marker, release = tmp_path / "started", tmp_path / "release"
        command = asyncio.create_task(
            instance.command(
                [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; import time; "
                    f"Path({str(marker)!r}).touch(); p = Path({str(release)!r}); "
                    "exec('while not p.exists(): time.sleep(0.01)'); print('finished')",
                ]
            )
        )
        streaming = None
        try:
            async with asyncio.timeout(5):
                while not marker.exists():
                    await asyncio.sleep(0.01)
            reconnecting = asyncio.Event()
            instance.log = lambda event, **fields: (
                reconnecting.set() if event == "live_stream_reconnecting" else None
            )
            starting, credentials_ready = threading.Event(), threading.Event()

            def headers():
                starting.set()
                assert credentials_ready.wait(3)
                return {}

            monkeypatch.setattr(instance.credentials, "headers", headers)
            instance.previews = {instance.job["session"]: "simulator"}
            instance.preview_ready = set(instance.previews)
            streaming = asyncio.create_task(instance.live_preview(), name="streaming")
            streaming.add_done_callback(instance.consumer_finished)
            assert await asyncio.to_thread(starting.wait, 2)
            if ownership == "renewal_pending":
                instance.instance_deadline = time.monotonic() - 1
            else:
                instance.lose_instance()
            credentials_ready.set()
            await asyncio.wait_for(reconnecting.wait(), 3)
            assert not streaming.done() and not command.done()
            assert not instance.stop.is_set() and instance.fatal_error is None
            assert instance.shutdown.is_set() == (ownership == "fenced")
            release.touch()
            assert (await asyncio.wait_for(command, 3)).strip() == "finished"
        finally:
            instance.shutdown.set()
            release.touch()
            if streaming is not None:
                streaming.cancel()
                await asyncio.gather(streaming, return_exceptions=True)
            if not command.done():
                command.cancel()
            await asyncio.gather(command, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())
