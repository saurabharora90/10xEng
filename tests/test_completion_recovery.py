"""Durable completion delivery without replaying coding work."""

import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import device_test_support
import httpx
import pytest
from app_support import FENCE, create_app
from execution_support import begin_execution
from job_support import start_job
from test_worker import make_worker

from mobile_dev import (
    agent_response,
    capabilities,
    failures,
    github_app,
    github_repository,
    job_logs,
    job_results,
    provider_sdk,
    server,
    store,
    worker,
    worker_credentials,
)


def test_background_result_command_owns_logs_and_ignores_foreground_cancellation(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        previous = dict(id="a" * 32, session="b" * 32, lease="old-lease")
        current = dict(id="c" * 32, session="d" * 32, lease="current-lease")
        (instance.root / previous["session"]).mkdir()
        context = instance.results(previous, background=True)
        instance.job = current
        instance.stop.set()
        progress = []
        instance.activity = SimpleNamespace(feed=progress.append)
        try:
            assert (
                await context.command([sys.executable, "-c", "print('previous job result')"])
            ).strip() == "previous job result"
            assert (
                instance.root / previous["session"] / (previous["id"] + ".log")
            ).read_text() == ("previous job result\n")
            assert not (instance.root / current["session"]).exists()
            assert progress == [] and instance.stop.is_set()
            assert instance.job is current and not instance.shutdown.is_set()
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_enrichment_respects_saved_provider_retry_across_worker_restart(tmp_path, monkeypatch):
    async def run():
        clock = [time.time()]
        monkeypatch.setattr(
            worker, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic)
        )
        instance = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, kind="agent", lease="private")
        begin_execution(instance, job)
        instance.save_completion(job, "succeeded", "Done", finalized=False)
        calls = []
        limited, completed = asyncio.Event(), asyncio.Event()

        async def external(_transport, request):
            calls.append(request.url.path)
            if request.url.path.endswith("/reconcile"):
                return httpx.Response(200, json={"state": "running"})
            if request.url.path.endswith("/publish-check"):
                if not limited.is_set():
                    limited.set()
                    return httpx.Response(502, headers={"Retry-After": "120"})
                return httpx.Response(200, json={"pr": None, "proof_jobs": []})
            if request.url.path.endswith("/enrich"):
                if not json.loads(request.content).get("enrichment_pending"):
                    completed.set()
            return httpx.Response(200, json={})

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", external)
        task, restarted = None, None
        try:
            await instance.finish_pending()
            task = asyncio.create_task(instance.enrich_pending())
            await asyncio.wait_for(limited.wait(), 3)
            # Let the consumer finish handling the response and save its retry.
            await asyncio.sleep(0)
            pending = instance.root / "enrichment" / (job["id"] + ".json")
            saved = json.loads(pending.read_text())
            assert saved["retry_at"] == clock[0] + 120
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            instance.lock.close()
            restarted = worker.Worker(instance.args)
            restarted.lock = (restarted.root / "worker.lock").open("w")
            before = list(calls)
            task = asyncio.create_task(restarted.enrich_pending())
            await asyncio.sleep(0)
            assert calls == before
            clock[0] += 119
            restarted.enrichment_wakeup.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert calls == before and pending.exists()
            clock[0] += 2
            restarted.enrichment_wakeup.set()
            await asyncio.wait_for(completed.wait(), 3)
            await asyncio.sleep(0)
            assert not pending.exists()
            assert sum(path.endswith("/publish-check") for path in calls) == 2
            assert sum(path.endswith("/finish") for path in calls) == 1
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()
            if restarted is not None:
                await restarted.client.aclose()
                restarted.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("error_type", [KeyError, TypeError, AssertionError])
def test_foreground_programming_failure_recovers_as_failed_without_reexecution(
    tmp_path, monkeypatch, error_type
):
    async def run():
        instance = make_worker(tmp_path)
        name = instance.args.worker
        credential = tmp_path / "device.token"
        credential.write_text(device_test_support.token(name))
        credential.chmod(0o600)
        monkeypatch.setenv("MOBILE_DEV_WORKER_TOKEN_FILE", str(credential))
        instance.credentials = worker_credentials.from_env()
        app = create_app("u" * 32, workers=(name,))
        db = app.state.store

        async def attach(target):
            await target.client.aclose()
            target.run_id = FENCE["X-Mobile-Dev-Run"]
            target.client = httpx.AsyncClient(
                base_url="http://testserver",
                transport=httpx.ASGITransport(app),
                auth=target.credentials,
                headers={"X-Mobile-Dev-Worker": name, **FENCE},
            )

        await attach(instance)
        executions = []

        async def diagnostic(source, session):
            executions.append(session)
            (source / "unfinished.txt").write_text("preserve the user's partial work")
            raise error_type("synthetic programming failure")

        instance.diagnostic = diagnostic
        restarted = None
        try:
            submitted = db.submit("Task", "owner", "source", "work", "diagnostic", "request")
            await instance.post("/worker/presence", {"worker": name, "accept_jobs": True})
            assigned = db.assign(name)
            with pytest.raises(error_type, match="synthetic programming failure"):
                await instance.accept_assignment(assigned)
            assert db.snapshot()["jobs"][0]["state"] == "running"
            instance.lock.close()
            await instance.client.aclose()
            restarted = worker.Worker(instance.args)
            restarted.lock = (restarted.root / "worker.lock").open("w")
            await attach(restarted)
            await restarted.finish_pending()
            await restarted.finish_pending()
            persisted = db.snapshot()["jobs"][0]
            assert persisted["state"] == "failed" and "recovery required" in persisted["result"]
            assert executions == [submitted["session"]]
            assert (
                restarted.root / submitted["session"] / "source" / "unfinished.txt"
            ).read_text() == "preserve the user's partial work"
        finally:
            await instance.client.aclose()
            instance.lock.close()
            if restarted is not None:
                await restarted.client.aclose()
                restarted.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("reconciled_state", ["running", "succeeded"])
@pytest.mark.parametrize(
    "failure", [OSError("Read-only log directory"), RuntimeError("Bad marker")]
)
def test_acknowledged_completion_clears_pending_when_log_marker_fails(
    tmp_path, monkeypatch, reconciled_state, failure
):
    async def run():
        instance = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, kind="agent", lease="private")
        begin_execution(instance, job)
        instance.save_completion(job, "succeeded", "Done", finalized=True)
        calls, warnings = [], []

        async def post(path, body):
            calls.append(path)
            if path.endswith("/reconcile"):
                return {"state": reconciled_state}
            return {}

        def marker(*args):
            raise failure

        instance.post = post
        instance.log = lambda event, **fields: warnings.append((event, fields))
        monkeypatch.setattr(job_logs, "completed", marker)
        try:
            await instance.finish_pending()
            assert not (instance.root / "completion/pending.json").exists()
            assert instance.pending_finish is None
            assert warnings == [("log_retention_marker_failed", {"severity": "WARNING"})]
            assert sum(path.endswith("/finish") for path in calls) == (
                reconciled_state == "running"
            )
            before = list(calls)
            await instance.finish_pending()
            assert calls == before
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_saved_completion_survives_restart_and_lost_ack(tmp_path):
    async def run():
        original = make_worker(tmp_path)
        job = dict(
            id="b" * 32,
            session="a" * 32,
            kind="agent",
            lease="private",
            completion_summary="Which date range should I analyze?",
            summary_outcome="needs_input",
        )
        response = "Earlier findings.\n" * 2000 + "Which date range should I analyze?"
        begin_execution(original, job)
        original.save_completion(job, "succeeded", response, finalized=False)
        original.lock.close()
        await original.client.aclose()
        restarted = worker.Worker(original.args)
        reports = []
        accepted = False

        async def post(path, body):
            nonlocal accepted
            if path.endswith("/reconcile"):
                return {"state": "succeeded" if accepted else "running"}
            if path.endswith("/finish"):
                reports.append(body)
                accepted = True
                raise httpx.ConnectError("Reply lost after commit")
            return {"cancel": False}

        restarted.post = post
        path = restarted.root / "completion/pending.json"
        try:
            with pytest.raises(httpx.ConnectError):
                await restarted.finish_pending()
            assert path.exists() and path.stat().st_mode & 0o777 == 0o600
            await restarted.finish_pending()
            assert not path.exists()
            assert len(reports) == 1
            assert reports[0]["summary"] == "Which date range should I analyze?"
            assert reports[0]["summary_outcome"] == "needs_input"
            assert reports[0]["message"] == response
            queued = json.loads((restarted.root / "enrichment" / (job["id"] + ".json")).read_text())
            assert queued["result"] == response
            assert queued["job"]["completion_summary"] == reports[0]["summary"]
        finally:
            await restarted.client.aclose()

    asyncio.run(run())


def test_failed_reconnection_preserves_unfinalized_result(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        instance.save_completion(
            dict(id="b" * 32, session="a" * 32, kind="agent", lease="private"),
            "succeeded",
            "finished",
            finalized=False,
        )

        async def offline(*args):
            raise httpx.ConnectError("offline")

        instance.post = offline
        try:
            with pytest.raises(httpx.ConnectError):
                await instance.finish_pending()
            assert (instance.root / "completion/pending.json").exists()
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["connection", "server", "rate_limit", "secondary_limit"])
def test_github_outage_preserves_pending_publication(tmp_path, monkeypatch, failure):
    async def run():
        instance = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, kind="agent", lease="private")
        begin_execution(instance, job)
        instance.save_completion(job, "succeeded", "finished", finalized=False)

        def call(operation, **parameters):
            raise provider_sdk.APIError(
                "github",
                "rate_limited" if "limit" in failure else "unavailable",
                429 if "limit" in failure else 503,
                time.time() + 120 if "limit" in failure else 0,
            )

        repository = github_app.GitHubApp(
            github_app.Credentials("1", "2", tmp_path / "unused-key"),
            None,
            SimpleNamespace(call=call),
            config=instance.repository_config,
        )

        async def post(*args):
            return {"state": "running", "cancel": False}

        failed = asyncio.Event()

        async def collect(saved):
            await asyncio.to_thread(
                repository.pull_request,
                saved["session"],
                branch=instance.repository_config.branch(saved["session"]),
            )
            raise AssertionError("Transient publication must remain pending")

        instance.post = post

        async def external(_transport, request):
            return httpx.Response(200, json={"state": "running", "cancel": False})

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", external)
        monkeypatch.setattr(job_results.Results, "collect_results", staticmethod(collect))
        instance.log = lambda event, **fields: (
            failed.set() if event == "enrichment_pending" else None
        )
        task = None
        try:
            await instance.finish_pending()
            task = asyncio.create_task(instance.enrich_pending())
            await asyncio.wait_for(failed.wait(), 3)
            assert not (instance.root / "completion/pending.json").exists()
            pending = json.loads((instance.root / "enrichment" / (job["id"] + ".json")).read_text())
            assert pending["finalized"] is False and pending["result"] == "finished"
            assert not pending["job"].get("artifacts_collected")
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("background", [False, True])
def test_recording_confirmation_is_saved_before_local_deletion(tmp_path, monkeypatch, background):
    async def run():
        instance = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, kind="agent", lease="private")
        begin_execution(instance, job)
        instance.save_completion(job, "succeeded", "finished", finalized=False)
        if background:
            saved = json.loads(instance.completion_file.read_text())
            saved["retry_at"] = 120
            instance.completion_file = instance.root / "enrichment" / (job["id"] + ".json")
            instance.completion_file.parent.mkdir(mode=0o700)
            instance.completion_file.write_text(json.dumps(saved))
            instance.completion_file.chmod(0o600)
        recording = instance.root / job["session"] / "proofs" / job["id"] / "after.mp4"
        recording.parent.mkdir(parents=True)
        recording.write_bytes(b"synthetic recording")
        sha = hashlib.sha256(recording.read_bytes()).hexdigest()

        async def prepare(path, _sha):
            return path

        async def post(*args):
            return dict(id="c" * 32, state="attached", sha256=sha, size=recording.stat().st_size)

        monkeypatch.setattr(job_results.Results, "prepare_proof", staticmethod(prepare))
        instance.post = post
        try:
            await instance.results(job).publish_proofs(job, job["id"])
            assert not recording.exists()
            pending = json.loads(instance.completion_file.read_text())
            assert pending["job"]["recording_uploaded"] is True
            assert pending["finalized"] is False
            if background:
                assert pending["retry_at"] == 120
            assert "already confirmed" in await instance.results(pending["job"]).publish_proofs(
                pending["job"], job["id"]
            )
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "capture_error", [None, worker.Aborted("Stopped"), worker.CommandTimeout("Timed out")]
)
def test_cancelled_completion_stops_local_capture_without_publication(tmp_path, capture_error):
    async def run():
        instance = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, kind="agent", lease="private")
        source = instance.root / job["session"] / "source"
        source.parent.mkdir(mode=0o700)
        source.mkdir()
        begin_execution(instance, job)
        instance.save_metadata(job["session"], {"branch": job["branch"], "simulator": "device"})
        socket = Path(instance.xcode_environment(job)["XCODEBUILDMCP_SOCKET"])
        socket.touch()
        instance.save_completion(job, "succeeded", "finished", finalized=False)
        cleaned = []

        async def post(path, body):
            assert path.endswith("/reconcile")
            return {"state": "cancelled"}

        async def command(argv, **options):
            assert options["cwd"] == source
            assert (instance.root / "completion/pending.json").exists()
            if argv == ["xcodebuildmcp", "daemon", "stop"]:
                cleaned.append(job["id"])
                socket.unlink()
            else:
                assert argv[:3] == ["xcodebuildmcp", "simulator", "record-video"]
                if capture_error is not None:
                    raise capture_error
            return ""

        instance.post, instance.command = post, command
        try:
            await instance.finish_pending()
            assert cleaned == [job["id"]]
            assert not (instance.root / "completion/pending.json").exists()
            assert instance.job is None
        finally:
            await instance.client.aclose()
            instance.lock.close()
            socket.unlink(missing_ok=True)

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure",
    [worker.CommandTimeout("Native stop timed out"), OSError("Native control unavailable")],
)
def test_unconfirmed_native_shutdown_preserves_completion_until_restart(tmp_path, failure):
    async def run():
        instance = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, kind="agent", lease="private")
        begin_execution(instance, job)
        source = instance.root / job["session"] / "source"
        source.mkdir(parents=True)
        instance.save_metadata(job["session"], {"branch": job["branch"], "simulator": "device"})
        instance.save_completion(job, "succeeded", "Coding finished", finalized=False)
        socket = Path(instance.xcode_environment(job)["XCODEBUILDMCP_SOCKET"])
        socket.touch()
        reports, captures, previews = [], [], []
        accepted, repaired = False, False

        async def post(path, body):
            nonlocal accepted
            if path.endswith("/reconcile"):
                return {"state": "succeeded" if accepted else "running"}
            assert path.endswith("/finish")
            reports.append(body)
            accepted = True
            return {}

        async def command(argv, **options):
            if argv == ["xcodebuildmcp", "daemon", "stop"]:
                if not repaired:
                    raise failure
                socket.unlink()
            else:
                assert argv[:3] == ["xcodebuildmcp", "simulator", "record-video"]
                captures.append(job["id"])
                Path(argv[-1]).write_bytes(b"completed recording")
            return ""

        async def preview(*args):
            previews.append(job["id"])

        instance.post, instance.command, instance.save_preview = post, command, preview
        restarted = None
        try:
            with pytest.raises(failures.InvariantViolation, match="Native daemon shutdown"):
                await instance.finish_pending()
            assert instance.shutdown.is_set() and instance.stop.is_set()
            assert instance.executions.read(job["id"])["phase"] == "executing"
            assert json.loads(instance.completion_file.read_text())["result"] == "Coding finished"
            assert not previews and socket.exists()
            assert len(reports) == 1 and reports[0]["state"] == "succeeded"
            await instance.client.aclose()
            instance.lock.close()
            repaired = True
            restarted = worker.Worker(instance.args)
            restarted.post, restarted.command, restarted.save_preview = post, command, preview
            await restarted.finish_pending()
            assert not restarted.completion_file.exists() and not socket.exists()
            assert restarted.executions.read(job["id"]) is None
            assert not restarted.shutdown.is_set()
            assert captures == [job["id"]] and previews == [job["id"]]
            assert len(reports) == 1
        finally:
            await instance.client.aclose()
            instance.lock.close()
            if restarted is not None:
                await restarted.client.aclose()
            socket.unlink(missing_ok=True)

    asyncio.run(run())


def test_corrupt_native_metadata_stops_daemon_and_preserves_completion(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, kind="agent", lease="private")
        begin_execution(instance, job)
        source = instance.root / job["session"] / "source"
        source.mkdir(parents=True)
        instance.metadata(job["session"]).write_text("{invalid")
        instance.save_completion(job, "succeeded", "Coding finished", finalized=False)
        socket = Path(instance.xcode_environment(job)["XCODEBUILDMCP_SOCKET"])
        socket.touch()
        stopped = []

        async def post(path, body):
            assert path.endswith("/reconcile")
            return {"state": "succeeded"}

        async def command(argv, **options):
            assert argv == ["xcodebuildmcp", "daemon", "stop"]
            stopped.append(job["id"])
            socket.unlink()
            return ""

        instance.post, instance.command = post, command
        try:
            with pytest.raises(json.JSONDecodeError):
                await instance.finish_pending()
            assert stopped == [job["id"]]
            assert json.loads(instance.completion_file.read_text())["result"] == "Coding finished"
            assert instance.executions.read(job["id"])["phase"] == "executing"
            assert instance.metadata(job["session"]).read_text() == "{invalid"
        finally:
            await instance.client.aclose()
            instance.lock.close()
            socket.unlink(missing_ok=True)

    asyncio.run(run())


def test_reconcile_expired_job_preserves_ownership_and_cancellation():
    db = store.Store()
    submitted = db.submit("Task", "User", "source", "fix", "agent", "request")
    job = start_job(db, "mac", "test")
    with db.connect() as connection:
        connection.execute("UPDATE jobs SET deadline=0 WHERE id=%s", (job["id"],))
    assert db.snapshot()["jobs"][0]["state"] == "interrupted"
    for owner, lease in [("other", job["lease"]), ("mac", "wrong")]:
        with pytest.raises(store.Conflict):
            db.reconcile_completion(job["id"], owner, lease)
    assert db.reconcile_completion(job["id"], "mac", job["lease"]) == {"state": "running"}
    db.finish(job["id"], "mac", job["lease"], "succeeded", "Saved final result")
    assert db.reconcile_completion(job["id"], "mac", job["lease"]) == {"state": "succeeded"}
    db.finish(job["id"], "mac", job["lease"], "succeeded", "duplicate")
    assert db.snapshot()["jobs"][0]["result"] == "Saved final result"

    db.submit("Task", "User", "source", "more", "agent", "followup", submitted["session"])
    next_job = start_job(db, "mac", "test")
    db.cancel(next_job["id"])
    with db.connect() as connection:
        connection.execute("UPDATE jobs SET deadline=0 WHERE id=%s", (next_job["id"],))
    assert db.snapshot()["jobs"][-1]["state"] == "interrupted"
    assert db.reconcile_completion(next_job["id"], "mac", next_job["lease"]) == {
        "state": "cancelling"
    }
    db.finish(next_job["id"], "mac", next_job["lease"], "succeeded", "late")
    assert db.reconcile_completion(next_job["id"], "mac", next_job["lease"]) == {
        "state": "cancelled"
    }


@pytest.mark.parametrize("action", ["cancel", "close", "close-reopen"])
def test_disconnected_execution_cancellation_waits_for_worker_stop_confirmation(action):
    db = store.Store()
    submitted = db.submit("Task", "User", "source", "fix", "agent", "request")
    job = start_job(db, "mac", "test")
    with db.connect() as connection:
        connection.execute("UPDATE jobs SET deadline=0 WHERE id=%s", (job["id"],))
    assert db.snapshot()["jobs"][0]["state"] == "interrupted"
    if action == "cancel":
        db.cancel(job["id"])
    else:
        db.set_session_state(job["session"], "closed")
        if action == "close-reopen":
            db.set_session_state(job["session"], "open")
    pending = db.snapshot()["jobs"][0]
    assert pending["state"] == "interrupted" and pending["cancel_requested"]
    assert db.assign("mac") is None
    assert db.reconcile_completion(job["id"], "mac", job["lease"]) == {"state": "cancelling"}
    db.finish(job["id"], "mac", job["lease"], "cancelled", "Worker confirmed stopped")
    assert db.snapshot()["jobs"][0]["state"] == "cancelled"
    assert submitted["session"] == job["session"]


@pytest.mark.parametrize("error_kind", ["permanent", "transient", "unmarked"])
def test_background_publication_retries_expected_failures_without_losing_pending_evidence(
    tmp_path, monkeypatch, error_kind
):
    async def run():
        instance = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, kind="agent", lease="private")
        video = instance.root / job["session"] / "proofs" / job["id"] / "after.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"recording")
        finishes, uploads, updates = [], [], []
        completed = asyncio.Event()

        async def external(_transport, request):
            body = json.loads(request.content) if request.method == "POST" else {}
            if request.url.path.endswith("/reconcile"):
                return httpx.Response(200, json={"state": "running"})
            if request.url.path.endswith("/publish-check"):
                return httpx.Response(
                    200,
                    json={
                        "pr": {
                            "state": "open",
                            "html_url": "https://github.com/example/mobile-app/pull/42",
                        },
                        "proof_jobs": [job["id"]],
                    },
                )
            if request.url.path.endswith("/proofs"):
                return httpx.Response(200, json={"id": "proof", "state": "pending", "url": ""})
            if request.method == "PUT":
                uploads.append(await request.aread())
                if len(uploads) == 1:
                    evidence = json.loads(
                        (instance.root / "enrichment" / (job["id"] + ".json")).read_text()
                    )
                    assert not evidence["job"].get("artifacts_collected")
                    assert finishes[0]["summary"] == "Done"
                    assert finishes[0]["state"] == "succeeded"
                    assert finishes[0]["enrichment_pending"]
                    headers = (
                        {}
                        if error_kind == "unmarked"
                        else {"X-Mobile-Dev-GitHub-Error": error_kind}
                    )
                    return httpx.Response(502, headers=headers)
                return httpx.Response(
                    200,
                    json={
                        "id": "proof",
                        "state": "attached",
                        "sha256": hashlib.sha256(b"recording").hexdigest(),
                        "size": len(b"recording"),
                    },
                )
            if request.url.path.endswith("/finish"):
                finishes.append(body)
            if request.url.path.endswith("/enrich"):
                updates.append(body)
                if not body.get("enrichment_pending"):
                    completed.set()
            return httpx.Response(200, json={})

        async def prepare(path, _sha):
            return path

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", external)
        monkeypatch.setattr(job_results.Results, "prepare_proof", staticmethod(prepare))
        begin_execution(instance, job)
        job.update(completion_summary="Done", summary_outcome="completed")
        instance.save_completion(job, "succeeded", "Done", finalized=False)
        background = None
        try:
            await instance.finish_pending()
            background = asyncio.create_task(instance.enrich_pending())
            await asyncio.wait_for(completed.wait(), 10)
            assert len(finishes) == 1 and finishes[0]["state"] == "succeeded"
            assert uploads == [b"recording"] * 2
            assert not video.exists()
            assert updates[-1]["summary"] == "Done"
            assert updates[-1]["message"] == "Done"
            assert updates[-1]["summary_outcome"] == "completed"
            assert not list((instance.root / "enrichment").glob("*.json"))
        finally:
            if background:
                background.cancel()
                await asyncio.gather(background, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_permanent_github_failure_during_execution_is_reported(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        instance.args.job_timeout = 30
        job = dict(id="b" * 32, session="a" * 32, kind="agent", lease="private", prompt="Fix it")
        finishes = []

        async def prepare(session):
            raise github_repository.GitHubAppError("Repository access rejected")

        async def post(path, body):
            if path.endswith("/reconcile"):
                return {"state": "running"}
            if path.endswith("/finish"):
                finishes.append(body)
            return {"cancel": False}

        instance.prepare, instance.post = prepare, post
        try:
            job.update(
                repository=instance.repository_config.repository,
                branch=instance.repository_config.branch(job["session"]),
            )
            begin_execution(instance, job)
            await instance.execute(job)
            assert len(finishes) == 1 and finishes[0]["state"] == "failed"
            assert "Repository access rejected" in finishes[0]["message"]
            assert not (instance.root / "completion/pending.json").exists()
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_slow_enrichment_does_not_hold_execution_completion_or_next_turn(tmp_path, monkeypatch):
    async def run():
        name = "mac-a"
        credential = tmp_path / "device.token"
        credential.write_text(device_test_support.token(name))
        credential.chmod(0o600)
        monkeypatch.setenv("MOBILE_DEV_WORKER_TOKEN_FILE", str(credential))
        monkeypatch.setenv("MOBILE_DEV_WORKER_NAME", name)
        monkeypatch.setenv("MOBILE_DEV_RENDER_ACTIVITY_FILE", "")
        monkeypatch.setenv("MOBILE_DEV_MIN_AVAILABLE_MEMORY_GIB", "0")
        app = server.create_app("test-ui-" + "a" * 32)
        db = app.state.store
        db.register_worker(name)
        device_test_support.enroll(db, name)
        db.set_worker_drain(name, False)
        instance = make_worker(tmp_path / "native", worker_name=name)
        instance.lock.close()
        asgi = httpx.ASGITransport(app)

        async def coordinator(_transport, request):
            return await asgi.handle_async_request(request)

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", coordinator)
        collecting, release = asyncio.Event(), asyncio.Event()

        async def native_labels(_worker):
            return ["agent:claude", "platform:darwin", "simulator:ios"]

        async def simulator(_session):
            return "test-simulator"

        async def coding(*args):
            return agent_response.AgentResponse(
                response="First task completed", summary="First summary", outcome="completed"
            )

        async def disk_ready():
            return True

        async def collect(*args):
            collecting.set()
            await release.wait()
            return "Artifact publication finished"

        monkeypatch.setattr(capabilities, "discover", native_labels)
        instance.ensure_simulator, instance.agent = simulator, coding
        instance.maintain_storage = disk_ready
        monkeypatch.setattr(job_results.Results, "collect_results", staticmethod(collect))
        first = db.submit("Task", "owner", "worker-test", "first", "agent", "first")
        runner = asyncio.create_task(instance.run())

        async def assign_next():
            while True:
                assigned = await asyncio.to_thread(db.assign, name)
                if assigned is not None:
                    return assigned
                if runner.done():
                    await runner
                    raise AssertionError("Worker exited before becoming ready")
                await asyncio.sleep(0.01)

        async def second_completed(job):
            while True:
                saved = next(j for j in db.snapshot()["jobs"] if j["id"] == job["id"])
                if saved["state"] in ("succeeded", "failed", "cancelled"):
                    return saved
                if runner.done():
                    await runner
                    raise AssertionError("Worker exited before executing the next job")
                await asyncio.sleep(0.01)

        try:
            assert (await asyncio.wait_for(assign_next(), 15))["id"] == first["id"]
            await asyncio.wait_for(collecting.wait(), 15)
            saved = next(j for j in db.snapshot()["jobs"] if j["id"] == first["id"])
            assert saved["state"] == "succeeded"
            assert saved["result"] == "First task completed"
            assert saved["summary"] == "First summary"
            assert saved["summary_outcome"] == "completed"
            second = db.submit(
                "Task", "owner", "worker-test", "second", "diagnostic", "second", first["session"]
            )
            assert (await asyncio.wait_for(assign_next(), 15))["id"] == second["id"]
            result = await asyncio.wait_for(second_completed(second), 15)
            assert result["state"] == "succeeded", result["result"]
            assert "Probe:" in result["result"]
            assert not release.is_set(), "The second job needed enrichment to finish"
        finally:
            release.set()
            instance.shutdown.set()
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)

    asyncio.run(run())


def test_preview_invariant_failure_preserves_pending_evidence_and_stops_worker(
    tmp_path, monkeypatch
):
    async def run():
        original_client = httpx.AsyncClient
        calls = []

        def transport(request):
            calls.append(request.url.path)
            if request.url.path.endswith("/preview-build"):
                return httpx.Response(500, headers={"X-Mobile-Dev-Invariant": "failed"})
            return httpx.Response(200, json={"state": "succeeded"})

        def client(**options):
            return original_client(**options, transport=httpx.MockTransport(transport))

        monkeypatch.setattr(worker.httpx, "AsyncClient", client)
        instance = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, kind="agent", lease="private")
        begin_execution(instance, job)
        instance.save_completion(job, "succeeded", "finished", finalized=False)
        source = instance.root / job["session"] / "source"
        source.mkdir(parents=True)

        async def no_recording(*args):
            return None

        async def preview(*args):
            await instance.post("/worker/preview-build", {})

        instance.finalize_recording = no_recording
        instance.save_preview = preview
        try:
            with pytest.raises(failures.InvariantViolation):
                await instance.finish_pending()
            evidence = json.loads(instance.completion_file.read_text())
            assert evidence["result"] == "finished"
            assert instance.stop.is_set() and instance.shutdown.is_set()
            assert instance.fatal_error is not None
            assert not any(path.endswith("/enrich") for path in calls)
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_upload_invariant_preserves_recording_and_stops_worker(tmp_path, monkeypatch):
    async def run():
        instance = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, lease="private")
        recording = instance.root / job["session"] / "proofs" / job["id"] / "after.mp4"
        recording.parent.mkdir(parents=True)
        recording.write_bytes(b"original recording")

        async def prepare(path, _sha):
            return path

        async def register(path, body):
            return dict(
                id="c" * 32,
                state="uploaded",
                url="https://recordings.example/object",
                sha256=body["sha256"],
                size=body["size"],
            )

        monkeypatch.setattr(job_results.Results, "prepare_proof", staticmethod(prepare))
        instance.post = register
        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url="http://coordinator",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(500, headers={"X-Mobile-Dev-Invariant": "failed"})
            ),
        )
        try:
            with pytest.raises(failures.InvariantViolation):
                await instance.results(job).publish_proofs(job, job["id"])
            assert recording.read_bytes() == b"original recording"
            assert instance.stop.is_set() and instance.shutdown.is_set()
            assert not job.get("recording_uploaded")
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["proof_protocol", "request_rejected"])
def test_enrichment_protocol_failure_stops_consumer_and_retains_evidence(
    tmp_path, monkeypatch, failure
):
    async def run():
        instance = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, kind="agent", lease="private")
        video = instance.root / job["session"] / "proofs" / job["id"] / "after.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"recording")
        begin_execution(instance, job)
        instance.save_completion(job, "succeeded", "Done", finalized=True)
        pending = instance.root / "enrichment" / (job["id"] + ".json")
        pending.parent.mkdir(mode=0o700)
        saved = json.loads(instance.completion_file.read_text())
        saved["retry_at"] = 0
        if failure == "request_rejected":
            saved["job"]["artifacts_collected"] = True
        instance.completion_file.write_text(json.dumps(saved))
        instance.completion_file.replace(pending)
        calls = []

        async def external(_transport, request):
            calls.append(request.url.path)
            if request.url.path.endswith("/enrich"):
                return httpx.Response(422 if failure == "request_rejected" else 200, json={})
            if request.url.path.endswith("/publish-check"):
                return httpx.Response(
                    200,
                    json={
                        "pr": {
                            "state": "open",
                            "html_url": "https://github.com/example/mobile-app/pull/42",
                        },
                        "proof_jobs": [job["id"]],
                    },
                )
            if request.url.path.endswith("/proofs"):
                return httpx.Response(200, json={"id": "proof", "state": "pending", "url": ""})
            assert request.method == "PUT"
            return httpx.Response(200, json={"state": "attached", "sha256": "conflict", "size": 9})

        async def prepare(path, _sha):
            return path

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", external)
        monkeypatch.setattr(job_results.Results, "prepare_proof", staticmethod(prepare))
        background = asyncio.create_task(instance.enrich_pending())
        background.add_done_callback(instance.consumer_finished)
        try:
            error_type = (
                RuntimeError if failure == "proof_protocol" else failures.InvariantViolation
            )
            with pytest.raises(error_type):
                await asyncio.wait_for(background, 10)
            assert instance.fatal_error is not None
            assert instance.shutdown.is_set() and instance.stop.is_set()
            assert video.read_bytes() == b"recording" and pending.exists()
            assert sum(path.endswith("/enrich") for path in calls) == (
                failure == "request_rejected"
            )
            assert len(calls) == (3 if failure == "proof_protocol" else 1)
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())
