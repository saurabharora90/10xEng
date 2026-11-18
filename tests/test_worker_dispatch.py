"""Workers retry lost start acknowledgements without replaying execution."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from app_support import FENCE, create_app
from execution_support import begin_execution
from job_support import start_job
from test_worker import make_worker

from mobile_dev import capabilities, execution_journal, failures, private_files, worker

WORKER_NAME = "test-worker"


class LoseFirstStart(httpx.AsyncBaseTransport):
    def __init__(self, app):
        self.inner = httpx.ASGITransport(app=app)
        self.lost = False

    async def handle_async_request(self, request):
        response = await self.inner.handle_async_request(request)
        if request.url.path.endswith("/start") and not self.lost:
            self.lost = True
            await response.aclose()
            raise httpx.ReadError("Start committed but acknowledgement was lost", request=request)
        return response

    async def aclose(self):
        await self.inner.aclose()


def test_lost_start_acknowledgement_reuses_prepared_journal_and_launches_once(tmp_path):
    async def run():
        app = create_app("u" * 32, workers=(WORKER_NAME,))
        db = app.state.store
        instance = make_worker(tmp_path)
        await instance.client.aclose()
        instance.run_id = FENCE["X-Mobile-Dev-Run"]
        instance.client = httpx.AsyncClient(
            base_url="http://testserver",
            transport=LoseFirstStart(app),
            auth=instance.credentials,
            headers={"X-Mobile-Dev-Worker": WORKER_NAME, **FENCE},
        )
        executed = []

        async def execute(job):
            executed.append(job["id"])

        instance.execute = execute
        try:
            db.submit("t", "owner", "source", "work", "diagnostic", "key")
            await instance.post("/worker/presence", {"worker": WORKER_NAME, "accept_jobs": True})
            assigned = db.assign(WORKER_NAME)
            with pytest.raises(httpx.ReadError):
                await instance.accept_assignment(assigned)
            assert executed == []
            assert instance.executions.read(assigned["id"])["phase"] == "prepared"
            reply = await instance.post("/worker/presence", {"worker": WORKER_NAME})
            assert reply["assignment"]["state"] == "running"
            await instance.accept_assignment(reply["assignment"])
            assert executed == [assigned["id"]]
            assert instance.executions.read(assigned["id"])["phase"] == "executing"
            with pytest.raises(failures.InvariantViolation, match="local execution evidence"):
                await instance.accept_assignment(reply["assignment"])
            assert executed == [assigned["id"]]
        finally:
            instance.lock.close()
            await instance.client.aclose()

    asyncio.run(run())


def test_missing_local_evidence_cannot_authorize_already_started_job(tmp_path):
    journal = execution_journal.Journal(tmp_path)
    job = {
        "id": "a" * 32,
        "session": "b" * 32,
        "worker": WORKER_NAME,
        "lease": "c" * 32,
        "repository": "example/repository",
        "branch": "bot/session",
        "state": "running",
    }
    with pytest.raises(failures.InvariantViolation, match="no local pre-launch evidence"):
        journal.prepare(job, "d" * 32)
    assert not journal.directory.exists()


def test_prepared_assignment_can_cross_process_restart_but_execution_cannot(tmp_path):
    journal = execution_journal.Journal(tmp_path)
    job = {
        "id": "a" * 32,
        "session": "b" * 32,
        "worker": WORKER_NAME,
        "lease": "c" * 32,
        "repository": "example/repository",
        "branch": "bot/session",
        "state": "assigned",
    }
    journal.prepare(job, "d" * 32)
    restarted = execution_journal.Journal(tmp_path)
    assert restarted.protected_sessions() == {job["session"]}
    restarted.prepare(job, "e" * 32)
    restarted.transition(job, "executing")
    with pytest.raises(failures.InvariantViolation):
        restarted.prepare(job, "f" * 32)
    with pytest.raises(failures.InvariantViolation):
        restarted.remove_confirmed(job["id"])
    restarted.transition(job, "confirmed")
    restarted.remove_confirmed(job["id"])
    assert restarted.protected_sessions() == set()


@pytest.mark.parametrize("shutdown_fails", [False, True])
def test_journal_only_restart_finalizes_native_state_before_admission(
    tmp_path, monkeypatch, shutdown_fails
):
    async def run():
        labels = ["agent:claude", "platform:darwin", "simulator:ios"]
        monkeypatch.setenv("MOBILE_DEV_RENDER_ACTIVITY_FILE", "")
        monkeypatch.setenv("MOBILE_DEV_MIN_AVAILABLE_MEMORY_GIB", "0")
        app = create_app("u" * 32, workers=(WORKER_NAME,))
        db = app.state.store
        first = db.submit("Task", "owner", "source", "First", "agent", "first")
        job = start_job(db, WORKER_NAME, "ready", capability_labels=labels)
        original = make_worker(tmp_path)
        original.root.chmod(0o700)
        original.run_id = FENCE["X-Mobile-Dev-Run"]
        begin_execution(original, job)
        source = original.root / job["session"] / "source"
        source.mkdir(parents=True)
        original.save_metadata(job["session"], {"branch": job["branch"], "simulator": "device"})
        private_files.save_private(
            original.root / "identity.json",
            json.dumps(
                {
                    "worker": WORKER_NAME,
                    "repo": str(original.repo),
                    "server": original.args.server,
                    "installation": "a" * 32,
                    "run": original.run_id,
                }
            ),
        )
        socket = Path(original.xcode_environment(job)["XCODEBUILDMCP_SOCKET"])
        socket.touch()
        second = db.submit(
            "Task", "owner", "source", "Next", "diagnostic", "second", job["session"]
        )
        with db.connect() as connection:
            connection.execute(
                "UPDATE worker_instances SET deadline=0 WHERE worker=%s", (WORKER_NAME,)
            )
        await original.client.aclose()
        original.lock.close()
        restarted = worker.Worker(original.args)
        entered, release = asyncio.Event(), asyncio.Event()
        admissions, executions = [], []
        asgi = httpx.ASGITransport(app)

        async def coordinator(_transport, request):
            response = await asgi.handle_async_request(request)
            if request.url.path.endswith("/presence"):
                assert not socket.exists() and restarted.executions.read(job["id"]) is None
                admissions.append((await asyncio.to_thread(db.assign, WORKER_NAME))["id"])
                restarted.shutdown.set()
            return response

        async def native_labels(_instance):
            return labels

        async def command(argv, **options):
            if argv == ["xcodebuildmcp", "daemon", "stop"]:
                entered.set()
                await release.wait()
                if shutdown_fails:
                    raise worker.CommandTimeout("Native shutdown unavailable")
                socket.unlink()
            else:
                assert argv[:3] == ["xcodebuildmcp", "simulator", "record-video"]
                Path(argv[-1]).write_bytes(b"interrupted recording")
            return ""

        async def disk_ready():
            return True

        async def stop_preview(*args):
            return True

        async def execute(assignment):
            executions.append(assignment["id"])

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", coordinator)
        monkeypatch.setattr(capabilities, "discover", native_labels)
        restarted.command, restarted.maintain_storage = command, disk_ready
        restarted.stop_preview, restarted.execute = stop_preview, execute
        runner = asyncio.create_task(restarted.run())

        async def native_shutdown_started():
            while not entered.is_set():
                if runner.done():
                    await runner
                    raise AssertionError("Worker exited without native finalization")
                await asyncio.sleep(0.01)

        try:
            await asyncio.wait_for(native_shutdown_started(), 10)
            assert restarted.executions.read(job["id"])["phase"] == "executing"
            assert not restarted.completion_file.exists()
            assert not admissions and not executions
            assert await asyncio.to_thread(db.assign, WORKER_NAME) is None
            assert (
                next(row for row in db.snapshot()["jobs"] if row["id"] == first["id"])["state"]
                == "cancelled"
            )
            release.set()
            if shutdown_fails:
                with pytest.raises(failures.InvariantViolation, match="Native daemon shutdown"):
                    await asyncio.wait_for(runner, 10)
                assert socket.exists() and restarted.executions.read(job["id"])
                assert not admissions
            else:
                await asyncio.wait_for(runner, 10)
                assert admissions == [second["id"]]
            assert not executions
        finally:
            release.set()
            restarted.shutdown.set()
            if not runner.done():
                runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
            socket.unlink(missing_ok=True)

    asyncio.run(run())
