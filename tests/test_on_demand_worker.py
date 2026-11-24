"""Native command boundary tests for retained apps, shutdown and expiry."""

import asyncio
import json
import os
import plistlib
import threading
import time

import httpx
import pytest
from execution_support import begin_execution
from test_worker import make_worker

from mobile_dev import agent_response, preview_build
from mobile_dev.execution import Aborted, CommandTimeout


@pytest.mark.parametrize("dirty", [False, True])
@pytest.mark.parametrize("has_pr", [False, True])
def test_retention_does_not_require_a_clean_tree_or_pr(tmp_path, dirty, has_pr):
    async def run():
        worker = make_worker(tmp_path)
        worker.args.runtime, worker.args.device_type = "ios-26", "iphone"
        session = "a" * 32
        worker.job = {"id": "b" * 32, "session": session, "lease": "job-lease"}
        worker.save_metadata(
            session,
            {
                "branch": worker.repository_config.branch(session),
            },
        )
        revision = (await worker.command(["git", "rev-parse", "HEAD"], cwd=worker.repo)).strip()
        installed = tmp_path / "installed.app"
        installed.mkdir()
        (installed / "Info.plist").write_bytes(
            plistlib.dumps(
                {
                    "CFBundleIdentifier": "example.app",
                    "CFBundleSupportedPlatforms": ["iPhoneSimulator"],
                }
            )
        )
        worker.save_metadata(
            session,
            {
                "simulator": "device",
                "pr_url": "https://github.com/example/app/pull/1" if has_pr else "",
            },
        )
        if dirty:
            (worker.repo / "uncommitted").write_text("unfinished change")
        command = worker.command
        reports = []

        async def native(argv, **kwargs):
            if argv[:3] == ["xcrun", "simctl", "listapps"]:
                return plistlib.dumps({"example.app": {"ApplicationType": "User"}}).decode()
            if argv[0] == "plutil":
                return json.dumps(plistlib.loads(kwargs["stdin"].encode()))
            if argv[:3] == ["xcrun", "simctl", "get_app_container"]:
                assert argv[3:] == ["device", "example.app", "app"]
                return str(installed)
            return await command(argv, **kwargs)

        async def post(path, body):
            if path.endswith("/reconcile"):
                return {"state": "running"}
            reports.append((path, body))
            return {"ok": True}

        worker.command, worker.post = native, post
        try:
            result = json.loads(await worker.save_preview(session, worker.repo))
            assert result["revision"] == revision
            assert result["verification"] == "not_verified"
            assert result["source_dirty"] == dirty
            assert result["preview_url"].endswith("/preview/" + session)
            assert worker.read_metadata(session)["preview_job"] == worker.job["id"]
            assert (worker.root / result["path"]).is_dir()
            assert reports[0][0] == f"/worker/jobs/{worker.job['id']}/preview-build"
            assert reports[0][1]["build"]["sha256"] == result["sha256"]
            assert "path" not in reports[0][1]["build"]
            previous = worker.root / result["path"]
            (installed / "binary").write_bytes(b"follow-up app")
            worker.job["id"] = "c" * 32
            followup = json.loads(await worker.save_preview(session, worker.repo))
            current = worker.root / followup["path"]
            assert not previous.parent.exists()
            assert (current / "binary").read_bytes() == b"follow-up app"
            assert worker.read_metadata(session)["preview_build"]["path"] == followup["path"]
            assert list(current.parent.parent.glob("build-*")) == [current.parent]
        finally:
            await worker.client.aclose()
            worker.lock.close()

    asyncio.run(run())


def test_preview_resume_uses_saved_app_without_agent_or_build(tmp_path):
    async def run():
        worker = make_worker(tmp_path)
        worker.args.runtime = "ios-26"
        worker.args.device_type = "iphone"
        session = "a" * 32
        app = tmp_path / "installed.app"
        app.mkdir()
        (app / "Info.plist").write_bytes(
            plistlib.dumps(
                {
                    "CFBundleIdentifier": "example.app",
                    "CFBundleSupportedPlatforms": ["iPhoneSimulator"],
                }
            )
        )
        (app / "binary").write_bytes(b"compiled app")
        build = preview_build.save(
            worker.root, session, app, revision="b" * 40, runtime="ios-26", device_type="iphone"
        )
        worker.save_metadata(
            session,
            {
                "branch": worker.repository_config.branch(session),
                "simulator": "device",
                "preview_build": build,
            },
        )
        commands = []

        async def command(argv, **kwargs):
            commands.append([str(v) for v in argv])
            assert argv[:2] == ["xcrun", "simctl"]
            if argv[2] == "list":
                return json.dumps(
                    {"devices": {"ios-26": [{"udid": "device", "state": "Shutdown"}]}}
                )
            return ""

        worker.command = command
        try:
            assert await worker.restore_preview(session)
            assert [c[2] for c in commands] == ["list", "boot", "bootstatus", "install", "launch"]
            assert commands[-1][-1] == "example.app"
            assert worker.job is None and worker.previews == {session: "device"}
        finally:
            await worker.client.aclose()
            worker.lock.close()

    asyncio.run(run())


def test_shutdown_cannot_interrupt_active_job(tmp_path):
    async def run():
        worker = make_worker(tmp_path)
        session = "a" * 32
        worker.job = {"session": session}
        worker.previews[session] = "device"
        try:
            assert await worker.stop_preview(session) is False
            assert worker.previews[session] == "device"
        finally:
            await worker.client.aclose()
            worker.lock.close()

    asyncio.run(run())


def test_stopping_preview_starts_its_idle_cache_retention_period(tmp_path):
    async def run():
        worker = make_worker(tmp_path)
        session = "a" * 32
        worker.save_metadata(session, {"simulator": "device"})
        directory = worker.root / session
        old = time.time() - 10 * 86400
        os.utime(directory, (old, old))
        worker.previews[session] = "device"
        shutdown_finished = asyncio.Event()

        async def shutdown(device):
            assert device == "device"
            shutdown_finished.set()

        worker.shutdown_device = shutdown
        try:
            async with worker.storage_lock:
                stopping = asyncio.create_task(worker.stop_preview(session))
                await asyncio.wait_for(shutdown_finished.wait(), 2)
                assert not stopping.done()
                assert directory.stat().st_mtime == old
                assert session in worker.previews
            assert await asyncio.wait_for(stopping, 2)
            assert time.time() - directory.stat().st_mtime < 2
            assert session not in worker.previews
        finally:
            await worker.client.aclose()
            worker.lock.close()

    asyncio.run(run())


def test_expiry_removes_local_session_but_preserves_pending_recording(tmp_path, monkeypatch):
    async def run():
        worker = make_worker(tmp_path)
        session = "a" * 32
        worker.save_metadata(
            session, {"branch": worker.repository_config.branch(session), "simulator": "device"}
        )
        directory = worker.root / session
        derived_data = tmp_path / "home/Library/Developer/Xcode/DerivedData"
        build = derived_data / "App-session"
        build.mkdir(parents=True)
        (build / "info.plist").write_bytes(
            plistlib.dumps({"WorkspacePath": str(directory / "source/App.xcodeproj")})
        )
        monkeypatch.setattr("mobile_dev.storage.Path.home", lambda: tmp_path / "home")
        (directory / "claude").mkdir()
        (directory / "claude" / "history").write_text("conversation")
        await worker.prepare(session)
        cached = worker.root / "preview-builds" / session
        cached.mkdir(parents=True)
        (cached / "app").write_bytes(b"old app")
        proof = directory / "proofs" / ("b" * 32) / "after.mp4"
        proof.parent.mkdir(parents=True)
        proof.write_bytes(b"pending proof")
        commands = []
        reports = []
        git_command = worker.command

        async def command(argv, **kwargs):
            commands.append([str(v) for v in argv])
            if argv[0] == "git":
                return await git_command(argv, **kwargs)
            if argv[:4] == ["xcrun", "simctl", "list", "devices"]:
                return json.dumps(
                    {"devices": {"runtime": [{"udid": "device", "state": "Shutdown"}]}}
                )
            return ""

        async def post(path, body):
            if path.endswith("/reconcile"):
                return {"state": "running"}
            reports.append((path, body))
            return {"ok": True}

        worker.command, worker.post = command, post
        try:
            assert (
                await worker.expire_local_session(
                    session,
                    assignment={
                        "id": session,
                        "repository": worker.repository_config.repository,
                        "branch": worker.repository_config.branch(session),
                    },
                )
                is False
            )
            assert proof.exists() and commands == [] and build.exists()
            proof.unlink()
            assert await worker.expire_local_session(
                session,
                assignment={
                    "id": session,
                    "repository": worker.repository_config.repository,
                    "branch": worker.repository_config.branch(session),
                },
            )
            assert not directory.exists() and not cached.exists() and not build.exists()
            assert ["xcrun", "simctl", "delete", "device"] in commands
            assert reports[-1][1]["state"] == "cleaned"
        finally:
            await worker.client.aclose()
            worker.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("interrupted_after", [None, "worktree", "branch", "acknowledgement"])
def test_expiry_deletes_only_its_branch_and_retries_partial_cleanup(tmp_path, interrupted_after):
    async def run():
        worker = make_worker(tmp_path)
        session = "a" * 32
        branch = f"10xEng/{session}"
        command = worker.command
        reports = []
        interrupted = False

        async def interrupt_command(argv, **kwargs):
            nonlocal interrupted
            result = await command(argv, **kwargs)
            phase = "worktree" if argv[:3] == ["git", "worktree", "remove"] else "branch"
            if (
                not interrupted
                and interrupted_after == phase
                and argv[:3] in (["git", "worktree", "remove"], ["git", "branch", "-D"])
            ):
                interrupted = True
                raise RuntimeError("Cleanup interrupted")
            return result

        async def post(path, body):
            if path.endswith("/reconcile"):
                return {"state": "running"}
            nonlocal interrupted
            if interrupted_after == "acknowledgement" and not interrupted:
                interrupted = True
                raise RuntimeError("Cleanup interrupted")
            reports.append((path, body))
            return {"ok": True}

        async def branches():
            return (
                await command(
                    ["git", "for-each-ref", "--format=%(refname)", "refs/heads"], cwd=worker.repo
                )
            ).splitlines()

        try:
            source = await worker.prepare(session)
            other_source = await worker.prepare("b" * 32)
            (source / "change.txt").write_text("session-only commit")
            await command(["git", "add", "change.txt"], cwd=source)
            await command(
                [
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-qm",
                    "session work",
                ],
                cwd=source,
            )
            await command(["git", "branch", branch + "-keep", "HEAD"], cwd=worker.repo)
            original = set(await branches())
            worker.command, worker.post = interrupt_command, post
            if interrupted_after is not None:
                with pytest.raises(RuntimeError, match="Cleanup interrupted"):
                    await worker.expire_local_session(
                        session,
                        assignment={
                            "id": session,
                            "repository": worker.repository_config.repository,
                            "branch": worker.repository_config.branch(session),
                        },
                    )
                assert reports == []
            assert await worker.expire_local_session(
                session,
                assignment={
                    "id": session,
                    "repository": worker.repository_config.repository,
                    "branch": worker.repository_config.branch(session),
                },
            )
            assert set(await branches()) == original - {f"refs/heads/{branch}"}
            assert not source.exists() and not (worker.root / session).exists()
            assert other_source.exists()
            assert reports[-1][1]["state"] == "cleaned"
            assert await worker.expire_local_session(
                session,
                assignment={
                    "id": session,
                    "repository": worker.repository_config.repository,
                    "branch": worker.repository_config.branch(session),
                },
            )
        finally:
            await worker.client.aclose()
            worker.lock.close()

    asyncio.run(run())


def test_shutdown_ack_is_retried_after_local_preview_entry_was_removed(tmp_path):
    async def run():
        worker = make_worker(tmp_path)
        sid = "a" * 32
        worker.save_metadata(sid, {"simulator": "device"})
        worker.previews[sid] = "device"
        acknowledgements = []
        completed = asyncio.Event()

        async def command(argv, **kwargs):
            return json.dumps({"devices": {"runtime": [{"udid": "device", "state": "Shutdown"}]}})

        async def post(path, body):
            if path.endswith("/reconcile"):
                return {"state": "running"}
            if path == "/worker/preview":
                return {"desired": [], "stopping": [sid], "actions": [], "expired": []}
            acknowledgements.append(body)
            if len(acknowledgements) == 1:
                raise httpx.ConnectError("Lost acknowledgement")
            completed.set()
            return {"ok": True}

        worker.command, worker.post = command, post
        task = asyncio.create_task(worker.preview())
        try:
            await asyncio.wait_for(completed.wait(), 4)
            assert len(acknowledgements) == 2 and worker.previews == {}
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await worker.client.aclose()
            worker.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["network", "shutdown"])
def test_completed_execution_is_reported_despite_preview_teardown_failures(tmp_path, failure):
    async def run():
        worker = make_worker(tmp_path)
        worker.args.job_timeout = 10
        sid = "a" * 32
        job = {
            "id": "b" * 32,
            "session": sid,
            "kind": "agent",
            "lease": "private",
            "prompt": "implement",
        }
        worker.previews[sid] = "device"
        executions = []
        reports = []

        async def prepare(session):
            source = worker.root / session / "source"
            source.mkdir(parents=True, exist_ok=True)
            return source

        async def agent(*args):
            executions.append(True)
            return agent_response.AgentResponse(
                response="implemented", summary="Implemented", outcome="completed"
            )

        async def shutdown(*args, **kwargs):
            raise RuntimeError("Shutdown unavailable")

        async def post(path, body):
            if path.endswith("/publish-check"):
                return {"pr": None}
            if path.endswith("/reconcile"):
                return {"state": "running"}
            if path == "/worker/preview":
                if failure == "network":
                    raise httpx.ConnectError("Coordinator unavailable")
                return {"desired": []}
            if path.endswith("/finish"):
                reports.append(body)
                if len(reports) == 1:
                    raise httpx.ConnectError("Lost finish")
            return {"ok": True, "cancel": False}

        worker.ensure_simulator = prepare
        worker.prepare, worker.agent, worker.shutdown_device, worker.post = (
            prepare,
            agent,
            shutdown,
            post,
        )
        try:
            job.update(
                repository=worker.repository_config.repository,
                branch=worker.repository_config.branch(job["session"]),
            )
            begin_execution(worker, job)
            await worker.execute(job)
            assert worker.job is None and worker.pending_finish is not None
            await worker.finish_pending()
            assert worker.pending_finish is None and executions == [True]
            assert len(reports) == 2 and all(r["simulator_active"] for r in reports)
        finally:
            await worker.client.aclose()
            worker.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("count", [0, 2])
def test_retention_requires_an_unambiguous_installed_app(tmp_path, count):
    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        instance.job = {"session": session, "id": "b" * 32}
        instance.save_metadata(session, {"simulator": "device"})

        async def command(argv, **kwargs):
            if argv[0] == "plutil":
                return json.dumps(
                    {f"example.app{i}": {"ApplicationType": "User"} for i in range(count)}
                )
            return "native plist"

        instance.command = command
        try:
            with pytest.raises(RuntimeError, match=f"found {count}"):
                await instance.save_preview(session, instance.repo)
            assert "preview_build" not in instance.read_metadata(session)
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "outcome",
    [
        "succeeded",
        "failed",
        "cancelled",
        "retention_failed",
        "retention_timeout",
    ],
)
def test_execution_automatically_retains_app_without_replacing_task_outcome(
    tmp_path, monkeypatch, outcome
):
    async def run():
        instance = make_worker(tmp_path)
        instance.args.job_timeout = 10
        sid = "a" * 32
        job = {"session": sid, "id": "b" * 32, "kind": "agent", "lease": "lease", "prompt": "task"}
        retained, finished, enriched = [], [], []
        enrichment_done = asyncio.Event()

        async def prepare(*args):
            source = instance.root / sid / "source"
            source.mkdir(parents=True, exist_ok=True)
            return source

        async def agent(*args):
            if outcome == "failed":
                raise RuntimeError("agent failed")
            if outcome == "cancelled":
                instance.stop.set()
            return agent_response.AgentResponse(
                response="agent response", summary="Agent summary", outcome="completed"
            )

        async def retain(session, source):
            retained.append((session, source))
            if outcome == "retention_failed":
                raise RuntimeError("No installed app")
            if outcome == "retention_timeout":
                raise CommandTimeout("Command timed out")
            return "https://example/preview/" + session

        async def post(path, body):
            if path.endswith("/publish-check"):
                return {"pr": None}
            if path.endswith("/reconcile"):
                return {"state": "running"}
            if path.endswith("/finish"):
                finished.append(body)
            if path.endswith("/enrich"):
                enriched.append(body)
                if not body.get("enrichment_pending"):
                    enrichment_done.set()
            return {"desired": [], "cancel": False}

        instance.prepare = instance.ensure_simulator = prepare
        instance.agent, instance.save_preview, instance.post = agent, retain, post

        async def external(_transport, request):
            return httpx.Response(
                200, json=await post(request.url.path, json.loads(request.content))
            )

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", external)
        background = None
        try:
            job.update(
                repository=instance.repository_config.repository,
                branch=instance.repository_config.branch(job["session"]),
            )
            begin_execution(instance, job)
            await instance.execute(job)
            assert len(retained) == (outcome != "cancelled")
            assert finished[0]["state"] == (
                "succeeded" if outcome in ("retention_failed", "retention_timeout") else outcome
            )
            assert instance.activity is None
            if outcome != "cancelled":
                background = asyncio.create_task(instance.enrich_pending())
                await asyncio.wait_for(enrichment_done.wait(), 5)
                assert enriched[-1]["summary"] == finished[0]["summary"]
                assert enriched[-1]["summary_outcome"] == finished[0]["summary_outcome"]
                assert enriched[-1]["message"] == finished[0]["message"]
                if outcome != "failed":
                    assert finished[0]["summary"] == "Agent summary"
                    assert finished[0]["summary_outcome"] == "completed"
            # Retention is optional and follows the already-reported execution result.
            assert finished[0]["message"] == (
                "agent failed"
                if outcome == "failed"
                else "Execution stopped"
                if outcome == "cancelled"
                else "agent response"
            )
        finally:
            if background is not None:
                background.cancel()
                await asyncio.gather(background, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("interruption", ["cancel", "instance", "coordinator"])
def test_retention_preserves_previous_app_when_interrupted_during_copy(
    tmp_path, monkeypatch, interruption
):
    async def run():
        instance = make_worker(tmp_path)
        sid = "a" * 32
        instance.job = {"session": sid, "id": "b" * 32, "lease": "lease"}
        instance.args.runtime, instance.args.device_type = "ios", "iphone"
        installed = tmp_path / "installed.app"
        installed.mkdir()
        (installed / "Info.plist").write_bytes(
            plistlib.dumps(
                {
                    "CFBundleIdentifier": "example.app",
                    "CFBundleSupportedPlatforms": ["iPhoneSimulator"],
                }
            )
        )
        previous = {
            "simulator": "device",
            "preview_build": preview_build.save(
                instance.root,
                sid,
                installed,
                revision="b" * 40,
                runtime="ios",
                device_type="iphone",
            ),
            "preview_job": "old",
        }
        instance.save_metadata(sid, previous)
        command = instance.command

        async def native(argv, **kwargs):
            if argv[:3] == ["xcrun", "simctl", "listapps"]:
                return "native plist"
            if argv[0] == "plutil":
                return json.dumps({"example.app": {"ApplicationType": "User"}})
            if argv[:3] == ["xcrun", "simctl", "get_app_container"]:
                return str(installed)
            return await command(argv, **kwargs)

        reports = []

        async def post(path, body):
            if path.endswith("/publish-check"):
                return {"pr": None}
            if path.endswith("/reconcile"):
                return {"state": "running"}
            reports.append(path)
            response = httpx.Response(409, request=httpx.Request("POST", "http://test" + path))
            response.raise_for_status()

        instance.command, instance.post = native, post
        started, finish = threading.Event(), threading.Event()
        original = preview_build.save

        def copy(*args, **kwargs):
            started.set()
            assert finish.wait(5)
            return original(*args, **kwargs)

        monkeypatch.setattr(preview_build, "save", copy)
        task = asyncio.create_task(instance.save_preview(sid, instance.repo))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            if interruption == "cancel":
                instance.stop.set()
            elif interruption == "instance":
                instance.lose_instance()
            finish.set()
            with pytest.raises(httpx.HTTPStatusError if interruption == "coordinator" else Aborted):
                await task
            assert instance.read_metadata(sid) == previous
            assert (instance.root / previous["preview_build"]["path"]).is_dir()
            assert len(reports) == (interruption == "coordinator")
        finally:
            finish.set()
            await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())
