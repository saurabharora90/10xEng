"""Real git worktrees and subprocess cancellation, without model calls or Xcode."""

import argparse
import asyncio
import datetime
import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from execution_support import begin_execution

from mobile_dev import agent_response, failures, github_repository, worker


def make_worker(tmp_path, *, worker_name="test-worker"):
    skill = tmp_path / "skills/build-and-audit/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: build-and-audit\ndescription: Test workflow\n---\n# Workflow\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", repo], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    args = argparse.Namespace(
        state=str(tmp_path / "worker"),
        repo=str(repo),
        server="http://localhost:1",
        ref="HEAD",
        diagnostic_delay=0,
        # Worker behavior tests should not depend on production-sized host disk headroom.
        min_free_gib=1,
        worker=worker_name,
        build_and_audit_skill=skill,
        skills_directory=tmp_path / "skills",
        required_skill=[],
    )
    instance = worker.Worker(args)
    subprocess.run(
        ["git", "-C", repo, "remote", "add", "origin", instance.repository_config.remote],
        check=True,
    )
    instance.lock = (instance.root / "worker.lock").open("w")
    fcntl.flock(instance.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return instance


@pytest.mark.parametrize("failure", ["http", "timeout", "expired", "auth"])
def test_heartbeat_failure_does_not_stop_command(tmp_path, monkeypatch, failure):
    async def run():
        instance = make_worker(tmp_path)
        instance.args.job_timeout = 10
        output_ready = asyncio.Event()
        finished = []
        heartbeats = []
        release = tmp_path / "release-command"

        async def diagnostic(source, _session):
            return await instance.command(
                [
                    sys.executable,
                    "-u",
                    "-c",
                    "from pathlib import Path; import time; print('raw\\x00output'); "
                    f"p = Path({str(release)!r}); "
                    "exec('while not p.exists(): time.sleep(0.01)')",
                ],
                cwd=source,
                on_line=lambda _line: output_ready.set(),
            )

        async def handle(request):
            if request.url.path.endswith("/reconcile"):
                return httpx.Response(200, json={"state": "running"})
            if request.url.path.endswith("/heartbeat"):
                await asyncio.wait_for(output_ready.wait(), 5)
                heartbeats.append(json.loads(request.content))
                if len(heartbeats) == 1:
                    if failure == "timeout":
                        raise httpx.ReadTimeout("private timeout")
                    if failure == "auth":
                        raise httpx.RequestError("temporary credential failure", request=request)
                    return httpx.Response(409 if failure == "expired" else 500)
                release.touch()
                return httpx.Response(200, json={"cancel": False})
            if request.url.path.endswith("/stop-request"):
                return httpx.Response(200, json={"cancel": False})
            if request.url.path.endswith("/finish"):
                finished.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})

        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(handle)
        )
        monkeypatch.setattr(instance, "diagnostic", diagnostic)

        def broken_log(*_args, **_kwargs):
            raise TypeError("bad operational log")

        monkeypatch.setattr(worker.operations, "emit", broken_log)
        job = dict(id="a" * 32, session="b" * 32, kind="diagnostic", lease="lease")
        try:
            job.update(
                repository=instance.repository_config.repository,
                branch=instance.repository_config.branch(job["session"]),
            )
            begin_execution(instance, job)
            await asyncio.wait_for(instance.execute(job), 10)
            assert len(heartbeats) >= 2
            assert all(body == {"worker": "test-worker", "lease": "lease"} for body in heartbeats)
            assert finished[0]["state"] == "succeeded"
            assert not instance.stop.is_set()
            log = instance.root / job["session"] / f"{job['id']}.log"
            assert "raw\x00output" in log.read_text()
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_execution_log_failure_does_not_stop_child(tmp_path, monkeypatch):
    async def run():
        instance = make_worker(tmp_path)
        instance.job = {"id": "a" * 32, "session": "b" * 32}

        def broken_append(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(worker.job_logs, "append", broken_append)
        try:
            assert (
                await instance.command([sys.executable, "-c", "print('finished')"])
            ).strip() == ("finished")
            assert not instance.stop.is_set()
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_expired_instance_still_accepts_explicit_cancel(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        instance.job = {"id": "a" * 32, "session": "b" * 32, "lease": "lease"}
        ready = asyncio.Event()
        calls = []

        async def handle(request):
            if request.url.path.endswith("/reconcile"):
                return httpx.Response(200, json={"state": "running"})
            calls.append(request.url.path)
            assert request.url.path.endswith("/stop-request")
            return httpx.Response(200, json={"cancel": True})

        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(handle)
        )
        task = asyncio.create_task(
            instance.command(
                [sys.executable, "-u", "-c", "import time; print('ready'); time.sleep(30)"],
                on_line=lambda _line: ready.set(),
            )
        )
        try:
            await asyncio.wait_for(ready.wait(), 5)
            instance.instance = {"epoch": 1, "ttl": 15}
            instance.instance_deadline = time.monotonic() - 1
            await instance.heartbeat(instance.job)
            assert len(calls) == 1 and instance.stop_reason == "Cancellation requested"
            with pytest.raises(worker.Aborted):
                await asyncio.wait_for(task, 3)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


async def instance_rpc(instance):
    """Mock only the coordinator HTTP boundary for command/lifecycle unit tests."""

    async def transport(request):
        if request.url.path == "/worker/instance/acquire":
            body = json.loads(request.content)
            assert body["run"] == instance.run_id and len(body["installation"]) == 32
            return httpx.Response(200, json={"run": instance.run_id, "epoch": 1, "ttl": 15})
        if request.url.path == "/worker/instance/renew":
            return httpx.Response(200, json={"ttl": 15})
        assert request.url.path == "/worker/instance/release"
        return httpx.Response(200, json={"ok": True})

    await instance.client.aclose()
    instance.client = httpx.AsyncClient(
        base_url=instance.args.server,
        auth=instance.credentials,
        headers={"X-Mobile-Dev-Worker": instance.args.worker},
        transport=httpx.MockTransport(transport),
    )


def test_worktrees_and_reopen_preserve_changes(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        try:
            first = await instance.prepare("a" * 32)
            second = await instance.prepare("b" * 32)
            await instance.diagnostic(first, "a" * 32)
            assert not (second / "MOBILE_DEV_PROBE.txt").exists()
            reopened = await instance.prepare("a" * 32)
            assert reopened == first
            await instance.diagnostic(reopened, "a" * 32)
            assert (first / "MOBILE_DEV_PROBE.txt").read_text() == "created\nresumed\n"
            metadata = instance.read_metadata("a" * 32)
            base = metadata.pop("base_commit")
            (first / "committed.txt").write_text("existing session commit")
            await instance.command(["git", "add", "--", "committed.txt"], cwd=first)
            await instance.command(
                [
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    "commit",
                    "-qm",
                    "existing work",
                ],
                cwd=first,
            )
            instance.save_metadata("a" * 32, metadata)
            assert await instance.prepare("a" * 32) == first
            assert instance.read_metadata("a" * 32)["base_commit"] == base
            assert (first / "MOBILE_DEV_PROBE.txt").read_text() == "created\nresumed\n"
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_bootstrap_failure_releases_lock_and_client(tmp_path, monkeypatch):
    async def run():
        instance = make_worker(tmp_path)
        instance.lock.close()
        instance.args.bootstrap = True
        instance.args.worker = "test-mac"
        await instance_rpc(instance)

        async def fail(argv, **kwargs):
            assert "mobile_dev.git_access" in argv
            assert kwargs["env"] == {
                "MOBILE_DEV_WORKER_TOKEN_FILE": os.environ["MOBILE_DEV_WORKER_TOKEN_FILE"],
                "MOBILE_DEV_WORKER_NAME": "test-mac",
            }
            raise RuntimeError("source unavailable")

        monkeypatch.setattr(instance, "command", fail)
        with pytest.raises(RuntimeError, match="source unavailable"):
            await instance.run()
        assert instance.lock.closed
        assert instance.client.is_closed
        with (instance.root / "worker.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    asyncio.run(run())


def test_large_prompt_cancellation_while_child_does_not_read(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        pidfile = tmp_path / "unread.pid"
        script = f"import os,time,pathlib; pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(120)"
        task = asyncio.create_task(
            instance.command([sys.executable, "-c", script], stdin="😀" * 30000)
        )
        try:
            for _ in range(100):
                if pidfile.exists():
                    break
                await asyncio.sleep(0.05)
            assert pidfile.exists()
            instance.stop.set()
            with pytest.raises(worker.Aborted):
                await asyncio.wait_for(task, 3)
            result = subprocess.run(
                ["ps", "-o", "stat=", "-p", pidfile.read_text()], capture_output=True, text=True
            )
            assert result.returncode != 0 or result.stdout.strip().startswith("Z")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("text", ["hello 👋", "--help"])
def test_text_input_needs_no_coordinates(tmp_path, monkeypatch, text):
    axe = str(tmp_path / "private tools/axe")
    monkeypatch.setenv("XCODEBUILDMCP_AXE_PATH", axe)

    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        instance.previews[session] = "device-a"
        instance.save_metadata(
            session, {"branch": instance.repository_config.branch(session), "simulator": "device-a"}
        )
        calls = []

        async def command(argv, **kwargs):
            calls.append(argv)
            return ""

        monkeypatch.setattr(instance, "command", command)
        try:
            await instance.input(session, {"kind": "text", "text": text})
            assert calls == [
                [
                    axe,
                    "type",
                    "--udid",
                    "device-a",
                    "--",
                    text,
                ]
            ]
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("busy", [False, True])
def test_restart_targets_saved_app_and_cannot_interrupt_agent(tmp_path, busy):
    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        instance.previews[session] = "device-a"
        instance.preview_ready.add(session)
        instance.save_metadata(
            session,
            {
                "branch": instance.repository_config.branch(session),
                "preview_build": {"bundle_id": "com.example.app"},
            },
        )
        calls = []

        async def command(argv, **kwargs):
            calls.append((argv, kwargs))
            return ""

        instance.command = command
        if busy:
            instance.job = {"session": session}
        try:
            if busy:
                with pytest.raises(RuntimeError, match="not available"):
                    await instance.input(session, {"kind": "restart"})
                assert not calls
            else:
                await instance.input(session, {"kind": "restart"})
                assert calls == [
                    (
                        [
                            "xcrun",
                            "simctl",
                            "launch",
                            "--terminate-running-process",
                            "device-a",
                            "com.example.app",
                        ],
                        {"timeout": 30, "job_bound": False},
                    )
                ]
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_cancellation_stops_command_and_descendants(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        pidfile = tmp_path / "child.pid"
        script = (
            "import subprocess,time,pathlib; "
            "p=subprocess.Popen(['sleep','120']); "
            f"pathlib.Path({str(pidfile)!r}).write_text(str(p.pid)); time.sleep(120)"
        )
        task = asyncio.create_task(instance.command([sys.executable, "-c", script]))
        try:
            for _ in range(100):
                if pidfile.exists():
                    break
                await asyncio.sleep(0.05)
            assert pidfile.exists()
            instance.stop.set()
            with pytest.raises(worker.Aborted):
                await task
            # A terminated orphan may briefly be a zombie, but cannot keep executing.
            result = subprocess.run(
                ["ps", "-o", "stat=", "-p", pidfile.read_text()],
                capture_output=True,
                text=True,
            )
            assert result.returncode != 0 or result.stdout.strip().startswith("Z")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_watchdog_releases_lock_after_worker_crash(tmp_path):
    lock = tmp_path / "lock"
    marker = tmp_path / "child.pid"
    module_root = str(Path(worker.__file__).parent.parent)
    command = [
        sys.executable,
        "-c",
        f"import os,pathlib,time; pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(120)",
    ]
    launcher = (
        "import fcntl,os,subprocess,sys,time; "
        f"f=open({str(lock)!r},'w'); fcntl.flock(f,fcntl.LOCK_EX); "
        f"subprocess.Popen([sys.executable,'-m','mobile_dev.supervisor',str(os.getpid()),{json.dumps(command)!r}],pass_fds=(f.fileno(),)); "
        "time.sleep(120)"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", launcher],
        env={**os.environ, "PYTHONPATH": module_root},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(0.05)
        assert marker.exists()
        parent.kill()
        parent.wait()
        with lock.open("w") as handle:
            acquired = False
            for _ in range(100):
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    time.sleep(0.05)
            assert acquired
        result = subprocess.run(
            ["ps", "-o", "stat=", "-p", marker.read_text()], capture_output=True, text=True
        )
        assert result.returncode != 0 or result.stdout.strip().startswith("Z")
    finally:
        if parent.poll() is None:
            parent.send_signal(signal.SIGKILL)
            parent.wait()


def test_closing_preview_retries_shutdown_after_cancellation(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        instance.args.worker = "test"
        instance.previews["a" * 32] = "device-a"
        instance.stop.set()
        calls = []

        async def post(_path, _body):
            return {"sessions": [], "actions": []}

        async def command(argv, **_kwargs):
            if instance.stop.is_set():
                raise worker.Aborted("Cancelled")
            calls.append(argv)
            if argv[:4] == ["xcrun", "simctl", "list", "devices"]:
                return json.dumps(
                    {"devices": {"runtime": [{"udid": "device-a", "state": "Booted"}]}}
                )
            return ""

        instance.post, instance.command = post, command
        task = asyncio.create_task(instance.preview())
        try:
            await asyncio.sleep(0.1)
            assert instance.previews == {"a" * 32: "device-a"}
            instance.stop.clear()
            for _ in range(60):
                if not instance.previews:
                    break
                await asyncio.sleep(0.05)
            assert instance.previews == {}
            assert ["xcrun", "simctl", "shutdown", "device-a"] in calls
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_browser_coordinates_are_integer_points_within_device_bounds(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        instance.args.screen_width, instance.args.screen_height = 402, 874
        session = "a" * 32
        instance.previews[session] = "device-a"
        instance.save_metadata(
            session, {"branch": instance.repository_config.branch(session), "simulator": "device-a"}
        )
        calls = []

        async def command(argv, **_kwargs):
            calls.append(argv)
            return ""

        instance.command = command
        try:
            await instance.input(
                session, {"kind": "tap", "x": 0.488235, "y": 0.734, "x2": 0, "y2": 0}
            )
            await instance.input(session, {"kind": "swipe", "x": 0, "y": 1, "x2": 1, "y2": 0})
            await instance.input(session, {"kind": "home"})
            assert calls[0] == ["axe", "tap", "-x", "196", "-y", "642", "--udid", "device-a"]
            assert calls[1] == [
                "axe",
                "swipe",
                "--start-x",
                "0",
                "--start-y",
                "873",
                "--end-x",
                "401",
                "--end-y",
                "0",
                "--udid",
                "device-a",
            ]
            assert calls[2] == ["axe", "button", "home", "--udid", "device-a"]
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_cancel_during_simulator_boot_keeps_cleanup_ownership(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        instance.save_metadata(
            session, {"branch": instance.repository_config.branch(session), "simulator": "device-a"}
        )

        async def command(argv, **_kwargs):
            if argv[:4] == ["xcrun", "simctl", "list", "devices"]:
                return json.dumps(
                    {"devices": {"runtime": [{"udid": "device-a", "state": "Shutdown"}]}}
                )
            if argv[:3] == ["xcrun", "simctl", "bootstatus"]:
                raise worker.Aborted("Cancelled during boot")
            return ""

        instance.command = command
        try:
            with pytest.raises(worker.Aborted):
                await instance.ensure_simulator(session)
            assert instance.previews[session] == "device-a"
            assert instance.read_metadata(session)["simulator"] == "device-a"
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_watchdog_never_starts_command_for_dead_worker(tmp_path):
    marker = tmp_path / "must-not-run"
    departed = subprocess.Popen([sys.executable, "-c", "pass"])
    departed.wait()
    command = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"]
    result = subprocess.run(
        [sys.executable, "-m", "mobile_dev.supervisor", str(departed.pid), json.dumps(command)],
        env={**os.environ, "PYTHONPATH": str(Path(worker.__file__).parent.parent)},
        capture_output=True,
        timeout=5,
    )
    assert result.returncode == 130
    assert not marker.exists()


def test_missing_required_skill_stops_worker_before_registration_or_dispatch(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        instance.lock.close()
        instance.args.required_skill = ["mobile-tools"]

        async def unexpected(*_args, **_kwargs):
            pytest.fail("Missing required skills must fail before registration or commands")

        instance.acquire_instance = unexpected
        instance.command = unexpected
        with pytest.raises(RuntimeError, match="Install required user-level skills: mobile-tools"):
            await instance.run()
        assert instance.client.is_closed
        assert instance.lock.closed

    asyncio.run(run())


@pytest.mark.parametrize("slack_input", [False, True])
@pytest.mark.parametrize("media_source", ["none", "environment", "repository"])
@pytest.mark.parametrize("google_access", [False, True])
def test_claude_auto_mode_resume_and_discovered_skill(
    tmp_path, monkeypatch, slack_input, media_source, google_access
):
    async def run():
        instance = make_worker(tmp_path)
        media = str(tmp_path / "test media")
        monkeypatch.delenv("EXAMPLE_TEST_ASSETS", raising=False)
        if media_source == "environment":
            monkeypatch.setenv("EXAMPLE_TEST_ASSETS", media)
        elif media_source == "repository":
            instance.repository_environment["EXAMPLE_TEST_ASSETS"] = media
            monkeypatch.setenv("EXAMPLE_TEST_ASSETS", "parent-value-must-not-win")
        instance.args.worker = "mac"
        instance.args.model = None
        instance.args.job_timeout = 7200
        session = "a" * 32
        instance.job = dict(id="b" * 32, lease="lease", session=session)
        if slack_input:
            instance.job["request_key"] = "slack:T123:A123:Ev123"
        instance.save_metadata(
            session,
            {"branch": instance.repository_config.branch(session), "simulator": "test-device"},
        )
        extra = instance.args.skills_directory / "xcodebuildmcp-cli/SKILL.md"
        extra.parent.mkdir()
        extra.write_text(
            "---\nname: xcodebuildmcp-cli\ndescription: CLI procedure\n---\nInstructions\n"
        )
        available_skills = ["build-and-audit", "xcodebuildmcp-cli"]
        instance.args.required_skill = ["xcodebuildmcp-cli"]
        calls = []

        async def inputs(request):
            assert request.url.path.endswith("/slack-inputs")
            assert json.loads(request.content) == {"worker": "mac", "lease": "lease"}
            return httpx.Response(
                200,
                json={
                    "thread": [{"text": "thread context"}],
                    "files": [{"name": "F123-image.png", "content": "aW1hZ2U="}],
                },
            )

        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(inputs)
        )

        async def post(path, body):
            assert body == {"worker": "mac", "lease": "lease"}
            if path.endswith("/agent-token"):
                return {
                    "token": "sk-ant-oat01-test",
                    "stop_check_instructions": "Check this turn",
                }
            if path.endswith("/google-token"):
                return (
                    {
                        "enabled": True,
                        "token": "ya29.synthetic-job",
                        "expires_at": datetime.datetime.fromtimestamp(
                            time.time() + 900, datetime.UTC
                        ).isoformat(),
                    }
                    if google_access
                    else {"enabled": False}
                )
            assert path.endswith("/github-token")
            return {
                "token": "ghs_job",
                "repository": "example/mobile-app",
                "branch": "10xEng/" + instance.job["session"],
                "expires_at": datetime.datetime.fromtimestamp(
                    time.time() + 3600, datetime.UTC
                ).isoformat(),
            }

        async def command(argv, **kwargs):
            if argv[0] == "xcodebuild":
                return "Xcode 26.6"
            if argv[0] == "xcrun":
                return "26.5"
            calls.append((argv, kwargs))
            assert os.fstat(kwargs["extra_fds"][0]).st_mode & 0o777 == 0o600
            if slack_input and instance.job.get("request_key", "").startswith("slack:"):
                inputs_path = instance.root / session / "inputs" / instance.job["id"]
                assert str(inputs_path / "thread.json") in kwargs["stdin"]
                assert "thread context" in (inputs_path / "thread.json").read_text()
                assert (inputs_path / "F123-image.png").read_bytes() == b"image"
                assert not inputs_path.is_relative_to(instance.repo)
            assert str(instance.root / "dependency-cache") in kwargs["stdin"]
            assert "Recording output:" in kwargs["stdin"]
            hook_settings = json.loads(
                (Path(kwargs["env"]["CLAUDE_CONFIG_DIR"]) / "settings.json").read_text()
            )
            assert set(hook_settings["hooks"]) == {
                "Stop",
                "UserPromptSubmit",
                "PostToolUse",
                "PostToolUseFailure",
                "PostToolBatch",
            }
            hook_context = json.loads(
                (Path(kwargs["env"]["GH_CONFIG_DIR"]).parent / "stop-check.json").read_text()
            )
            assert hook_context["marker"] in kwargs["stdin"]
            assert hook_context["assignment"] in kwargs["stdin"]
            assert hook_context["checker"] == "Check this turn"
            assert hook_context["blocks"] == 0
            device = instance.read_metadata(instance.job["session"])["simulator"]
            assert f"Assigned simulator: {device}" in kwargs["stdin"]
            assert "Build, install and launch:" not in kwargs["stdin"]
            assert "mobile-app/scripts/build_run_simulator.py" not in kwargs["stdin"]
            assert media not in kwargs["stdin"]
            assert "simulator-testing.md" not in kwargs["stdin"]
            assert (
                kwargs["env"]["XCODEBUILDMCP_SOCKET"]
                == instance.xcode_environment(instance.job)["XCODEBUILDMCP_SOCKET"]
            )
            assert "GH_TOKEN" not in kwargs["env"]
            if google_access:
                google_file = Path(kwargs["env"]["CLOUDSDK_AUTH_ACCESS_TOKEN_FILE"])
                assert google_file.read_text().strip() == "ya29.synthetic-job"
                assert google_file.stat().st_mode & 0o777 == 0o600
                assert "gcloud storage cp" in kwargs["stdin"]
            else:
                assert "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE" not in kwargs["env"]
            hosts = Path(kwargs["env"]["GH_CONFIG_DIR"]) / "hosts.yml"
            assert "oauth_token: ghs_job" in hosts.read_text()
            assert hosts.stat().st_mode & 0o777 == 0o600
            assert kwargs["env"]["GIT_CONFIG_VALUE_1"] == "!gh auth git-credential"
            assert str(instance.args.build_and_audit_skill) not in kwargs["stdin"]
            assert str(extra) not in kwargs["stdin"]
            kwargs["on_line"](
                json.dumps(
                    dict(
                        type="system",
                        subtype="init",
                        session_id="conversation",
                        skills=available_skills,
                    )
                )
            )
            kwargs["on_line"](
                json.dumps(
                    dict(
                        type="result",
                        is_error=False,
                        structured_output={
                            "response": "done",
                            "summary": "done",
                            "outcome": "completed",
                        },
                    )
                )
            )
            kwargs["on_line"]("42")
            kwargs["on_line"](
                json.dumps(dict(type="result", subtype="success", is_error=False, result=""))
            )
            return ""

        revoked = []

        async def revoke(token):
            revoked.append(token)

        monkeypatch.setattr(instance, "revoke_github_token", revoke)
        monkeypatch.setattr(instance, "post", post)
        monkeypatch.setattr(instance, "command", command)
        try:
            assert (await instance.agent(instance.repo, session, "first")).model_dump() == {
                "response": "done",
                "summary": "done",
                "outcome": "completed",
            }
            assert (await instance.agent(instance.repo, session, "continue")).model_dump() == {
                "response": "done",
                "summary": "done",
                "outcome": "completed",
            }
            assert "--resume" not in calls[0][0]
            assert calls[1][0][calls[1][0].index("--resume") + 1] == "conversation"
            argv, options = calls[1]
            schema = json.loads(argv[argv.index("--json-schema") + 1])
            assert schema == agent_response.AgentResponse.model_json_schema()
            for field in schema["properties"].values():
                assert field["description"]
                assert field["description"] not in options["stdin"]
            assert argv[argv.index("--permission-mode") + 1] == "auto"
            assert "--dangerously-skip-permissions" not in argv
            assert argv[argv.index("--setting-sources") + 1] == "user"
            assert not {"--allowedTools", "--disallowedTools", "--settings", "--tools"} & set(argv)
            assert "MOBILE_DEV_WORKER_TOKEN" not in options["env"]
            assert options["redact"] == ["ghs_job"] + (
                ["ya29.synthetic-job"] if google_access else []
            )
            linked = Path(options["env"]["CLAUDE_CONFIG_DIR"]) / "skills/build-and-audit"
            assert (
                linked.is_symlink()
                and linked.resolve() == instance.args.build_and_audit_skill.parent
            )
            assert "sk-ant-oat01-test" not in options["stdin"]
            assert "ghs_job" not in options["stdin"]
            assert revoked == ["ghs_job", "ghs_job"]
            assert not Path(options["env"]["GH_CONFIG_DIR"]).parent.exists()
            extra_link = Path(options["env"]["CLAUDE_CONFIG_DIR"]) / "skills/xcodebuildmcp-cli"
            assert extra_link.is_symlink() and extra_link.resolve() == extra.parent
            available_skills.remove("xcodebuildmcp-cli")
            with pytest.raises(RuntimeError, match="xcodebuildmcp-cli"):
                await instance.agent(instance.repo, session, "missing discovery")
            available_skills.append("xcodebuildmcp-cli")
            assert (
                await instance.agent(instance.repo, session, "recovered discovery")
            ).model_dump() == {
                "response": "done",
                "summary": "done",
                "outcome": "completed",
            }
            other = "c" * 32
            instance.job = dict(id="d" * 32, lease="lease", session=other)
            instance.save_metadata(
                other,
                {"branch": instance.repository_config.branch(other), "simulator": "other-device"},
            )
            assert (
                await instance.agent(instance.repo, other, "separate conversation")
            ).model_dump() == {
                "response": "done",
                "summary": "done",
                "outcome": "completed",
            }
            assert "--resume" not in calls[-1][0]
            assert (
                Path(calls[0][1]["env"]["CLAUDE_CONFIG_DIR"]) == instance.root / session / "claude"
            )
            assert (
                Path(calls[-1][1]["env"]["CLAUDE_CONFIG_DIR"]) == instance.root / other / "claude"
            )
            extra.unlink()

            async def unexpected_post(*_args, **_kwargs):
                pytest.fail("Missing required skill must fail before requesting agent credentials")

            monkeypatch.setattr(instance, "post", unexpected_post)
            with pytest.raises(
                RuntimeError, match="Install required user-level skills: xcodebuildmcp-cli"
            ):
                await instance.agent(instance.repo, session, "missing installed prerequisite")
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_proof_recording_is_removed_only_after_matching_attachment_ack(tmp_path, monkeypatch):
    async def run():
        instance = make_worker(tmp_path)
        instance.args.worker = "mac"
        job = {"id": "b" * 32, "session": "a" * 32, "lease": "lease"}
        proof_job = "c" * 32
        path = instance.root / job["session"] / "proofs" / proof_job / "after.mp4"
        path.parent.mkdir(parents=True)
        video = b"\x00\x00\x00\x20ftypisom" + b"video" * 20
        path.write_bytes(video)
        response_kind = "http-error"

        async def register(_endpoint, body):
            return body | {"id": "proof", "state": "pending", "url": ""}

        async def transport(request):
            assert await request.aread() == video
            if response_kind == "http-error":
                return httpx.Response(502)
            acknowledgement = {
                "state": "attached",
                "sha256": hashlib.sha256(video).hexdigest(),
                "size": len(video),
            }
            if response_kind == "wrong-sha":
                acknowledgement["sha256"] = "0" * 64
            elif response_kind == "wrong-size":
                acknowledgement["size"] = len(video) + 1
            elif response_kind == "unattached":
                acknowledgement["state"] = "pending"
            elif response_kind == "changed-local":
                path.write_bytes(video + b"new recording")
            return httpx.Response(200, json=acknowledgement)

        async def prepare(path, _sha):
            return path

        monkeypatch.setattr(worker.job_results.Results, "prepare_proof", staticmethod(prepare))
        instance.post = register
        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(transport)
        )
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await instance.results(job).publish_proofs(job, proof_job)
            assert path.read_bytes() == video
            for response_kind in ("wrong-sha", "wrong-size", "unattached", "changed-local"):
                with pytest.raises(RuntimeError, match="preserved"):
                    await instance.results(job).publish_proofs(job, proof_job)
                expected = video + b"new recording" if response_kind == "changed-local" else video
                assert path.read_bytes() == expected
                path.write_bytes(video)
            response_kind = "matching"
            assert "Confirmed 1" in await instance.results(job).publish_proofs(job, proof_job)
            assert not path.exists()
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_proof_retry_preserves_source_and_does_not_push(tmp_path, monkeypatch):
    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        job = dict(id="b" * 32, session=session, lease="lease")
        source = await instance.prepare(session)
        (source / "feature.txt").write_text("unfinished edits")
        original = instance.command
        before = await original(["git", "rev-parse", "HEAD"], cwd=source)

        async def command(*_args, **_options):
            raise AssertionError("Proof retry must not commit, build, or push")

        async def post(path, _body):
            if path.endswith("publish-check"):
                return {
                    "ok": True,
                    "proof_job": "c" * 32,
                    "pr": {
                        "state": "open",
                        "html_url": "https://github.com/example/mobile-app/pull/42",
                    },
                }
            assert path.endswith("heartbeat")
            return {}

        monkeypatch.setattr(instance, "command", command)
        monkeypatch.setattr(instance, "post", post)
        try:
            assert "Draft PR open" in await instance.publish(source, job)
            assert (source / "feature.txt").read_text() == "unfinished edits"
            assert await original(["git", "rev-parse", "HEAD"], cwd=source) == before
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("exit_code", [0, 7])
def test_command_redacts_credentials_before_any_output_sink(tmp_path, exit_code):
    async def run():
        instance = make_worker(tmp_path)
        session, job = "a" * 32, "b" * 32
        (instance.root / session).mkdir()
        instance.job = {"id": job, "session": session, "lease": "synthetic-job-lease-value"}
        secrets = {
            "CLAUDE_CODE_OAUTH_TOKEN": "synthetic-claude-token-value",
            "ANTHROPIC_API_KEY": "synthetic-api-key-value",
            "GH_TOKEN": "synthetic-github-token-value",
            "CUSTOM_PASSWORD": "synthetic-password-value",
            "CUSTOM_SECRET": "synthetic-secret-value",
            "MULTILINE_SECRET": "synthetic-first-line\nsynthetic-second-line",
        }
        lines = []
        probe = (
            "import json,os,sys; "
            "print('app ready'); "
            "[print(os.environ[key]) for key in json.loads(sys.stdin.read())]; "
            "os.write(2, b'synthetic-job-lease-value explicit-overlapping-secret-value\\n'); "
            f"sys.exit({exit_code})"
        )
        try:
            command = instance.command(
                [sys.executable, "-c", probe],
                env=secrets,
                stdin=json.dumps(list(secrets)),
                on_line=lines.append,
                redact=("", "explicit-overlapping", "explicit-overlapping-secret-value"),
            )
            if exit_code:
                with pytest.raises(RuntimeError) as error:
                    await command
                output = str(error.value)
                assert f"Command failed ({exit_code})" in output
            else:
                output = await command
            log = instance.root / session / f"{job}.log"
            for sink in (output, log.read_text(), "".join(lines)):
                assert "[REDACTED]" in sink
                for value in (*secrets.values(), instance.job["lease"], "explicit-overlapping"):
                    assert value not in sink
                assert "synthetic-first-line" not in sink
                assert "synthetic-second-line" not in sink
                assert "-secret-value" not in sink
            assert "app ready" in output
            assert "app ready" in log.read_text()
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_worker_children_receive_only_explicit_service_credentials(tmp_path, monkeypatch):
    async def run():
        repository_environment = {"ACME_CACHE": str(tmp_path / "shared-cache")}
        monkeypatch.setenv("MOBILE_DEV_REPOSITORY_ENVIRONMENT", json.dumps(repository_environment))
        instance = make_worker(tmp_path)
        for key in (
            "MOBILE_DEV_UI_TOKEN",
            "MOBILE_DEV_WORKER_TOKEN",
            "MOBILE_DEV_JOB_LEASE",
            "MOBILE_DEV_GITHUB_KEY_PATH",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "ANTHROPIC_API_KEY",
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "OPENAI_API_KEY",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "CLOUDSDK_AUTH_ACCESS_TOKEN",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "CUSTOM_SERVICE_TOKEN",
            "EXAMPLE_FRAMEWORK_CACHE_DIR",
            "ACME_CACHE",
        ):
            monkeypatch.setenv(key, "inherited-secret-sentinel")
        probe = [
            sys.executable,
            "-c",
            "import json,os,sys; expected=json.load(sys.stdin); "
            "assert all(os.environ[key] == value for key,value in expected.items()); "
            "print(json.dumps(dict(os.environ)))",
        ]
        try:
            for explicit in (
                {},
                {"CLAUDE_CODE_OAUTH_TOKEN": "job-claude-token"},
                {"MOBILE_DEV_JOB_LEASE": "bridge-lease"},
            ):
                environment = json.loads(
                    await instance.command(probe, env=explicit, stdin=json.dumps(explicit))
                )
                assert "inherited-secret-sentinel" not in environment.values()
                assert "MOBILE_DEV_UI_TOKEN" not in environment
                assert "MOBILE_DEV_REPOSITORY_ENVIRONMENT" not in environment
                assert environment["ACME_CACHE"] == repository_environment["ACME_CACHE"]
                for key in explicit:
                    assert environment[key] == "[REDACTED]"
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "settings", ["not-json", "[1]", '{"GH_TOKEN":"accidental"}', '{"PATH":"/override"}']
)
def test_worker_rejects_invalid_repository_environment_before_starting(
    tmp_path, monkeypatch, settings
):
    monkeypatch.setenv("MOBILE_DEV_REPOSITORY_ENVIRONMENT", settings)
    with pytest.raises((ValueError, RuntimeError)):
        make_worker(tmp_path)
    assert not (tmp_path / "worker").exists()


@pytest.mark.parametrize("explicit_config", [False, True])
def test_local_launcher_loads_only_worker_credential_settings(tmp_path, explicit_config):
    launcher = tmp_path / "run.sh"
    launcher.write_text((Path(worker.__file__).parents[1] / "run.sh").read_text())
    (tmp_path / ".env").write_text(
        "MOBILE_DEV_UI_TOKEN=dashboard-sentinel\n"
        "MOBILE_DEV_WORKER_TOKEN=worker-sentinel\n"
        "MOBILE_DEV_WORKER_TOKEN_FILE=/configured/worker.token\n"
        "MOBILE_DEV_PUBSUB_PROJECT=configured-project\n"
        "MOBILE_DEV_REPO=/assigned/repository\n"
        'MOBILE_DEV_REPOSITORY_ENVIRONMENT={"ACME_MODE":"configured"}\n'
        'MOBILE_DEV_REPOSITORY_SETUP=["tools/prepare-configured"]\n'
        "MOBILE_DEV_GITHUB_KEY_FILE=/coordinator/private-key\n"
    )
    fake_uv = tmp_path / "uv"
    fake_uv.write_text(f"#!{sys.executable}\nimport json,os; print(json.dumps(dict(os.environ)))\n")
    fake_uv.chmod(0o755)
    result = subprocess.run(
        ["bash", str(launcher), "worker"],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "MOBILE_DEV_UI_TOKEN": "inherited-dashboard-sentinel",
            "MOBILE_DEV_WORKER_TOKEN": "",
            "MOBILE_DEV_WORKER_TOKEN_FILE": "/explicit/worker.token" if explicit_config else "",
            "MOBILE_DEV_REPO": "/explicit/repository" if explicit_config else "",
            "MOBILE_DEV_PUBSUB_PROJECT": "explicit-project" if explicit_config else "",
            "MOBILE_DEV_REPOSITORY_ENVIRONMENT": (
                '{"ACME_MODE":"explicit"}' if explicit_config else ""
            ),
            "MOBILE_DEV_REPOSITORY_SETUP": '["tools/prepare-explicit"]' if explicit_config else "",
        },
    )
    environment = json.loads(result.stdout)
    assert environment["PATH"].split(os.pathsep)[0] == str(tmp_path)
    assert not environment.get("MOBILE_DEV_WORKER_TOKEN")
    assert environment["MOBILE_DEV_WORKER_TOKEN_FILE"] == (
        "/explicit/worker.token" if explicit_config else "/configured/worker.token"
    )
    assert environment["MOBILE_DEV_REPO"] == (
        "/explicit/repository" if explicit_config else "/assigned/repository"
    )
    assert "MOBILE_DEV_UI_TOKEN" not in environment
    assert environment["MOBILE_DEV_PUBSUB_PROJECT"] == (
        "explicit-project" if explicit_config else ""
    )
    assert "MOBILE_DEV_GITHUB_KEY_FILE" not in environment
    assert json.loads(environment["MOBILE_DEV_REPOSITORY_ENVIRONMENT"]) == {
        "ACME_MODE": "explicit" if explicit_config else "configured"
    }
    assert json.loads(environment["MOBILE_DEV_REPOSITORY_SETUP"]) == [
        "tools/prepare-explicit" if explicit_config else "tools/prepare-configured"
    ]


def test_preview_does_not_boot_inactive_saved_sessions(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        instance.save_metadata(
            session,
            {"branch": instance.repository_config.branch(session), "simulator": "saved-device"},
        )
        polled = asyncio.Event()

        async def post(_path, _body):
            polled.set()
            return {"sessions": [{"id": session, "state": "open"}], "actions": [], "desired": []}

        async def command(*_args, **_kwargs):
            raise AssertionError("Inactive session must not boot a simulator")

        instance.post, instance.command = post, command
        task = asyncio.create_task(instance.preview())
        try:
            await asyncio.wait_for(polled.wait(), 2)
            await asyncio.sleep(0)
            assert instance.previews == {}
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_stale_preview_poll_cannot_shutdown_new_job_simulator(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        instance.args.worker = "test"
        old, new = "a" * 32, "b" * 32
        instance.save_metadata(
            old, {"branch": instance.repository_config.branch(old), "simulator": "old-device"}
        )
        instance.save_metadata(
            new, {"branch": instance.repository_config.branch(new), "simulator": "new-device"}
        )
        instance.max_active_sessions = 2
        instance.previews[old] = "old-device"
        states = {"old-device": "Booted", "new-device": "Shutdown"}
        shutdowns = []
        polling, release = asyncio.Event(), asyncio.Event()

        async def post(_path, _body):
            polling.set()
            await release.wait()
            return {"sessions": [{"id": old, "state": "closed"}], "actions": []}

        async def command(argv, **_kwargs):
            if argv[:4] == ["xcrun", "simctl", "list", "devices"]:
                return json.dumps(
                    {
                        "devices": {
                            "runtime": [
                                {"udid": device, "state": state} for device, state in states.items()
                            ]
                        }
                    }
                )
            if argv[:3] == ["xcrun", "simctl", "shutdown"]:
                assert states[argv[3]] == "Booted"
                shutdowns.append(argv[3])
                states[argv[3]] = "Shutdown"
            elif argv[:3] == ["xcrun", "simctl", "boot"]:
                states[argv[3]] = "Booted"
            elif argv[:3] == ["xcrun", "simctl", "bootstatus"]:
                assert states[argv[3]] == "Booted"
            else:
                raise AssertionError(argv)
            return ""

        instance.post, instance.command = post, command
        task = asyncio.create_task(instance.preview())
        try:
            await asyncio.wait_for(polling.wait(), 2)
            instance.job = {"id": "c" * 32, "session": new}
            await instance.ensure_simulator(new)
            release.set()
            await asyncio.sleep(0.1)
            assert shutdowns == ["old-device"]
            assert states["new-device"] == "Booted"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_two_live_previews_survive_other_job_cancellation_and_session_close(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        a, b = "a" * 32, "b" * 32
        instance.previews = {a: "device-a", b: "device-b"}
        instance.preview_ready.update((a, b))
        started, stopped = {}, {a: asyncio.Event(), b: asyncio.Event()}
        both = asyncio.Event()

        async def stream(session, device):
            started[session] = started.get(session, 0) + 1
            assert device == instance.previews[session]
            if len(started) == 2:
                both.set()
            try:
                await asyncio.Future()
            finally:
                stopped[session].set()

        instance.stream = stream
        task = asyncio.create_task(instance.live_preview())
        try:
            await asyncio.wait_for(both.wait(), 2)
            instance.stop.set()
            await asyncio.sleep(1.1)
            assert not stopped[a].is_set() and not stopped[b].is_set()
            instance.previews.pop(a)
            await asyncio.wait_for(stopped[a].wait(), 2)
            assert not stopped[b].is_set() and started[b] == 1
            calls = []

            async def command(argv, **options):
                assert options["job_bound"] is False
                calls.append(argv)
                return ""

            instance.command = command
            await instance.input(b, {"kind": "text", "text": "session B"})
            assert calls[0] == ["axe", "type", "--udid", "device-b", "--", "session B"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "error_type", [RuntimeError, OSError, ValueError, failures.InvariantViolation]
)
def test_stream_retries_availability_errors_and_propagates_unexpected_failures(
    tmp_path, error_type
):
    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        instance.previews[session] = "device-a"
        instance.preview_ready.add(session)
        resumed = asyncio.Event()
        attempts = []

        async def stream(session, device):
            attempts.append((session, device))
            if len(attempts) == 1:
                raise error_type("synthetic stream failure")
            resumed.set()
            await asyncio.Future()

        instance.stream = stream
        task = asyncio.create_task(instance.live_preview())
        try:
            if error_type in (RuntimeError, OSError):
                await asyncio.wait_for(resumed.wait(), 3)
                assert not task.done() and len(attempts) == 2
            else:
                with pytest.raises(error_type, match="synthetic stream failure"):
                    await asyncio.wait_for(task, 3)
                assert len(attempts) == 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_preview_commands_outlive_job_cancellation_but_stop_with_worker(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        instance.stop.set()
        try:
            assert (
                await instance.command(
                    [sys.executable, "-c", "print('preview still running')"], job_bound=False
                )
            ).strip() == "preview still running"
            with pytest.raises(worker.Aborted):
                await instance.command([sys.executable, "-c", "print('job')"])
            instance.shutdown.set()
            with pytest.raises(worker.Aborted):
                await instance.command([sys.executable, "-c", "print('preview')"], job_bound=False)
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_worker_dependency_lock_outlives_context_until_supervised_command_stops(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        real_command = instance.command
        started = asyncio.Event()
        task = None

        async def command(argv, **options):
            if argv == ["xcodebuild", "-version"]:
                return "Xcode 26.6"
            if argv == ["xcrun", "--sdk", "iphonesimulator", "--show-sdk-version"]:
                return "26.5"
            return await real_command(argv, **options)

        instance.command = command
        try:
            async with instance.dependency_downloads(instance.repo) as (directory, descriptor):
                lock_path = directory.parent / (directory.name + ".lock")
                task = asyncio.create_task(
                    instance.command(
                        [
                            sys.executable,
                            "-c",
                            "import time; print('ready', flush=True); time.sleep(60)",
                        ],
                        extra_fds=(descriptor,),
                        on_line=lambda line: started.set() if line.strip() == "ready" else None,
                    )
                )
                await asyncio.wait_for(started.wait(), 5)
            # The parent context has released its descriptor. Only the real command
            # supervisor can keep another process from corrupting the shared cache.
            contender = [
                sys.executable,
                "-c",
                'import fcntl,sys; f=open(sys.argv[1],"a"); fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)',
                str(lock_path),
            ]
            assert subprocess.run(contender, capture_output=True, timeout=5).returncode != 0
            instance.stop.set()
            with pytest.raises(worker.Aborted):
                await asyncio.wait_for(task, 5)
            assert subprocess.run(contender, capture_output=True, timeout=5).returncode == 0
            instance.stop.clear()
            instance.repository_environment = {"ACME_CHANNEL": "beta"}
            async with instance.dependency_downloads(instance.repo) as (configured, _):
                assert configured != directory
        finally:
            instance.stop.set()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["storage", "interrupted"])
def test_blocked_worker_posts_presence_without_pulling_jobs(tmp_path, monkeypatch, reason):
    monkeypatch.setenv("MOBILE_DEV_RENDER_ACTIVITY_FILE", "")
    monkeypatch.setenv("MOBILE_DEV_MIN_AVAILABLE_MEMORY_GIB", "0")
    identity = {"version": "v1.2.3", "commit": "a" * 40}
    monkeypatch.setattr(worker.build_info, "current", lambda: identity)

    async def run():
        instance = make_worker(tmp_path)
        instance.lock.close()
        instance.args.worker = "storage-test"
        await instance_rpc(instance)
        calls = []
        if reason == "storage":
            monkeypatch.setattr(
                worker.storage.shutil, "disk_usage", lambda _: argparse.Namespace(free=0)
            )

        async def post(path, body):
            if path == "/worker/instance/renew":
                return {"ttl": 15}
            if path == "/worker/recover":
                return {}
            if path == "/worker/preview":
                return {"sessions": [], "actions": []}
            assert path == "/worker/presence"
            calls.append(body)
            if reason == "interrupted" and len(calls) == 1:
                return {
                    "draining": False,
                    "active_jobs": 0,
                    "interrupted_jobs": 1,
                    "reserved_sessions": 0,
                    "assignment": None,
                }
            raise asyncio.CancelledError()

        instance.post = post
        with pytest.raises(asyncio.CancelledError):
            await instance.run()
        assert calls[0]["accept_jobs"] is (reason != "storage")
        assert all(body["version"] == identity["version"] for body in calls)
        assert all(body["commit"] == identity["commit"] for body in calls)
        if reason == "storage":
            assert "storage pressure" in calls[0]["detail"]
        else:
            assert len(calls) == 2
        assert instance.lock.closed and instance.client.is_closed

    asyncio.run(run())


def test_command_timeout_is_distinct_and_does_not_stop_subsequent_probes(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        try:
            with pytest.raises(worker.CommandTimeout):
                await instance.command(
                    [sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.1
                )
            assert not instance.stop.is_set()
            assert (
                await instance.command([sys.executable, "-c", "print('next probe')"])
            ).strip() == "next probe"
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("completed,capture_fails", [(False, False), (True, False), (False, True)])
def test_native_recording_cleanup_preserves_completed_proof_and_stops_cancelled_capture(
    tmp_path, completed, capture_fails
):
    async def run():
        instance = make_worker(tmp_path)
        sid = "a" * 32
        job = {"id": "b" * 32, "session": sid}
        instance.save_metadata(
            sid, {"branch": instance.repository_config.branch(sid), "simulator": "device"}
        )
        instance.stop.set()
        recording = instance.root / sid / "proofs" / job["id"] / "after.mp4"
        recording.parent.mkdir(parents=True)
        if completed:
            recording.write_bytes(b"completed proof")
        calls = []
        environment = instance.xcode_environment(job)
        socket = Path(environment["XCODEBUILDMCP_SOCKET"])
        socket.touch()

        async def command(argv, **kwargs):
            calls.append((argv, kwargs))
            assert kwargs["env"] == environment
            assert kwargs["job_bound"] is False
            if argv == ["xcodebuildmcp", "daemon", "stop"]:
                assert kwargs["shutdown_cleanup"] is True
                socket.unlink()
                return ""
            assert argv == [
                "xcodebuildmcp",
                "simulator",
                "record-video",
                "--simulator-id",
                "device",
                "--stop",
                "--output-file",
                recording,
            ]
            assert kwargs["job_bound"] is False
            if capture_fails:
                raise RuntimeError("native capture unavailable")
            recording.write_bytes(b"finalized native recording")

        instance.command = command
        try:
            await instance.finalize_recording(instance.repo, job)
            assert len(calls) == 1 + (not completed)
            assert calls[-1][0] == ["xcodebuildmcp", "daemon", "stop"]
            if not capture_fails:
                assert recording.read_bytes() == (
                    b"completed proof" if completed else b"finalized native recording"
                )
            else:
                assert not recording.exists()
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_standard_gh_credential_helper_uses_job_token_without_persistent_login(tmp_path):
    gh = shutil.which("gh")
    if not gh:
        pytest.skip("GitHub CLI required for native credential-helper acceptance")
    config = tmp_path / "gh"
    config.mkdir(mode=0o700)
    hosts = config / "hosts.yml"
    hosts.write_text("github.com:\n    oauth_token: ghs_synthetic_job_token\n")
    hosts.chmod(0o600)
    result = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        check=True,
        env={
            "PATH": str(Path(gh).parent) + os.pathsep + os.defpath,
            "HOME": str(tmp_path),
            "GH_CONFIG_DIR": str(tmp_path / "gh"),
            "GH_PROMPT_DISABLED": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
            "GIT_CONFIG_VALUE_1": "!gh auth git-credential",
        },
    )
    assert "password=ghs_synthetic_job_token" in result.stdout
    assert list(tmp_path.rglob("hosts.yml")) == [hosts]


def test_job_token_revocation_is_routed_through_coordinator(tmp_path, monkeypatch):
    async def run():
        instance = make_worker(tmp_path)
        requests = []

        async def post(path, body):
            requests.append((path, body))
            return {"ok": True}

        monkeypatch.setattr(instance, "post", post)
        try:
            await instance.revoke_github_token("ghs_synthetic_job")
            assert requests == [
                (
                    "/worker/github-token/revoke",
                    {"worker": instance.args.worker, "token": "ghs_synthetic_job"},
                )
            ]
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "refresh_fails",
    [
        False,
        "network",
        "permission",
        "request_timeout",
        "credential",
        "assignment",
        "expiry",
        "unexpected",
    ],
)
def test_github_auth_renews_standard_config_and_revokes_tokens(
    tmp_path, monkeypatch, refresh_fails
):
    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        instance.job = {"id": "b" * 32, "session": session, "lease": "lease"}
        instance.save_metadata(session, {"branch": instance.repository_config.branch(session)})
        directory = instance.root / "job-gh"
        calls = []
        revoked = []

        async def post(path, body):
            calls.append(path)
            if len(calls) == 2 and refresh_fails == "network":
                raise httpx.ConnectError("coordinator unavailable")
            if len(calls) == 2 and refresh_fails == "permission":
                raise github_repository.GitHubAppError("GitHub operation rejected")
            if len(calls) == 2 and refresh_fails == "request_timeout":
                response = httpx.Response(
                    408, request=httpx.Request("POST", "https://coordinator.test/github-token")
                )
                response.raise_for_status()
            if len(calls) == 2 and refresh_fails == "unexpected":
                raise RuntimeError("Unexpected implementation error")
            result = {
                "token": f"ghs_job_{len(calls)}",
                "repository": "example/mobile-app",
                "branch": "10xEng/" + session,
                "expires_at": datetime.datetime.fromtimestamp(
                    time.time() + (301 if len(calls) == 1 else 3600), datetime.UTC
                ).isoformat(),
            }
            if len(calls) == 2:
                if refresh_fails == "credential":
                    result["token"] = "invalid token"
                elif refresh_fails == "assignment":
                    result["branch"] = "unassigned-branch"
                elif refresh_fails == "expiry":
                    result["expires_at"] = "invalid"
            return result

        async def revoke(token):
            revoked.append(token)

        monkeypatch.setattr(instance, "post", post)
        monkeypatch.setattr(instance, "revoke_github_token", revoke)
        try:
            async with instance.github_auth(directory, session) as tokens:
                assert tokens == ["ghs_job_1"]
                hosts = directory / "hosts.yml"
                assert "ghs_job_1" in hosts.read_text()
                deadline = time.monotonic() + 10
                while len(calls) < 2:
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.01)
                if refresh_fails in ("credential", "assignment", "expiry", "unexpected"):
                    await asyncio.wait_for(instance.shutdown.wait(), 10)
                    assert instance.stop.is_set() and instance.fatal_error is not None
                    assert len(calls) == 2
                    assert "ghs_job_1" in hosts.read_text()
                    assert "ghs_job_2" not in hosts.read_text()
                elif refresh_fails in ("network", "permission", "request_timeout"):
                    assert not instance.stop.is_set()
                    assert not instance.stop_reason
                    while len(calls) < 3:
                        assert time.monotonic() < deadline
                        await asyncio.sleep(0.01)
                    assert tokens == ["ghs_job_1", "ghs_job_3"]
                else:
                    assert tokens == ["ghs_job_1", "ghs_job_2"]
                    assert "ghs_job_2" in hosts.read_text()
                    assert "ghs_job_1" not in hosts.read_text()
                    assert hosts.stat().st_mode & 0o777 == 0o600
                    assert not instance.stop.is_set()
            assert revoked == tokens
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_command_redacts_tokens_added_after_subprocess_started(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        tokens = ["initial-token"]
        lines = []

        def line(text):
            lines.append(text)
            if "ready" in text:
                tokens.append("renewed-token")

        try:
            output = await instance.command(
                [
                    sys.executable,
                    "-u",
                    "-c",
                    "import time; print('ready'); time.sleep(0.1); print('renewed-token')",
                ],
                redact=tokens,
                on_line=line,
            )
            assert "renewed-token" not in output + "".join(lines)
            assert "[REDACTED]" in output
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_owned_daemon_shutdown_can_finish_after_worker_instance_expiry(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        instance.instance = "expired"
        instance.instance_deadline = 0
        instance.shutdown.set()
        try:
            with pytest.raises(httpx.ConnectError, match="renewal pending"):
                await instance.command([sys.executable, "-c", "print('forbidden')"])
            output = await instance.command(
                [sys.executable, "-c", "print('cleanup completed')"],
                shutdown_cleanup=True,
                timeout=2,
            )
            assert output.strip() == "cleanup completed"
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("fetch_fails", [False, True])
def test_new_managed_session_fetches_base_and_followups_preserve_work(tmp_path, fetch_fails):
    async def run():
        instance = make_worker(tmp_path)
        instance.args.bootstrap = True
        instance.args.ref = "origin/main"
        original_command = instance.command
        fetches = []
        first_tip = (
            await original_command(["git", "rev-parse", "HEAD"], cwd=instance.repo)
        ).strip()
        await original_command(
            ["git", "update-ref", "refs/remotes/origin/main", first_tip], cwd=instance.repo
        )
        # Publish a newer upstream tip while the local tracking ref remains stale.
        await original_command(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "--allow-empty",
                "-qm",
                "new upstream commit",
            ],
            cwd=instance.repo,
        )
        latest = (await original_command(["git", "rev-parse", "HEAD"], cwd=instance.repo)).strip()

        async def command(argv, **kwargs):
            if argv[:3] == [sys.executable, "-m", "mobile_dev.git_access"]:
                fetches.append(argv)
                assert kwargs["env"]["MOBILE_DEV_WORKER_NAME"] == instance.args.worker
                if fetch_fails:
                    raise RuntimeError("fetch unavailable")
                # Replace only the authenticated external fetch; worktree creation uses real Git.
                return await original_command(
                    ["git", "update-ref", "refs/remotes/origin/main", latest], cwd=instance.repo
                )
            return await original_command(argv, **kwargs)

        instance.command = command
        session = "a" * 32
        try:
            if fetch_fails:
                with pytest.raises(RuntimeError, match="fetch unavailable"):
                    await instance.prepare(session)
                assert not (instance.root / session / "source").exists()
                assert not instance.read_metadata(session).get("base_commit")
            else:
                first = await instance.prepare(session)
                assert instance.read_metadata(session)["base_commit"] == latest != first_tip
                (first / "dirty.txt").write_text("preserve edits")
                assert await instance.prepare(session) == first
                assert (first / "dirty.txt").read_text() == "preserve edits"
                assert len(fetches) == 1
                await instance.prepare("b" * 32)
                assert len(fetches) == 2
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_coordinator_invariant_is_not_retried_as_transport_failure(tmp_path):
    async def run():
        instance = make_worker(tmp_path)
        await instance.client.aclose()
        attempts = []

        def respond(request):
            attempts.append(request.url.path)
            return httpx.Response(
                500,
                headers={"X-Mobile-Dev-Invariant": "failed"},
                json={"detail": "private database detail"},
            )

        instance.client = httpx.AsyncClient(
            base_url="http://coordinator", transport=httpx.MockTransport(respond)
        )
        try:
            with pytest.raises(failures.InvariantViolation, match="Coordinator invariant") as error:
                await instance.post("/worker/presence", {"worker": "mac"})
            assert attempts == ["/worker/presence"]
            assert "private database detail" not in str(error.value)
        finally:
            await instance.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "consumer",
    [
        "preview",
        "renewal_json",
        "renewal_payload",
        "renewal_rejected",
        "heartbeat_json",
        "heartbeat_payload",
        "heartbeat_error",
        "streaming",
        "telemetry",
    ],
)
def test_critical_consumer_invariant_stops_active_command_and_worker(
    tmp_path, monkeypatch, capsys, consumer
):
    monkeypatch.setenv("MOBILE_DEV_RENDER_ACTIVITY_FILE", "")
    monkeypatch.setenv("MOBILE_DEV_MIN_AVAILABLE_MEMORY_GIB", "0")

    async def run():
        instance = make_worker(tmp_path)
        old_session = "c" * 32
        old_source = await instance.prepare(old_session)
        retained = old_source / "retained.txt"
        retained.write_text("keep this state")
        instance.lock.close()
        active = asyncio.Event()
        pid_file = tmp_path / "active-command.pid"
        job = dict(
            id="b" * 32,
            session="a" * 32,
            kind="diagnostic",
            lease="lease",
            worker=instance.args.worker,
            repository=instance.repository_config.repository,
            branch=instance.repository_config.branch("a" * 32),
        )
        claims, finishes = [], []

        async def discover(_instance):
            return []

        monkeypatch.setattr(worker.capabilities, "discover", discover)

        async def broken_consumer():
            await active.wait()
            raise ValueError("synthetic background error")

        if consumer == "streaming":
            instance.live_preview = broken_consumer
        elif consumer == "telemetry":
            instance.forward_operations = broken_consumer

        async def transport(request):
            path = request.url.path
            body = json.loads(request.content) if request.content else {}
            if path == "/worker/instance/acquire":
                return httpx.Response(200, json={"run": body["run"], "epoch": 1, "ttl": 15})
            if path == "/worker/instance/renew":
                if consumer.startswith("renewal"):
                    await active.wait()
                    if consumer == "renewal_json":
                        return httpx.Response(200, text="invalid JSON")
                    if consumer == "renewal_rejected":
                        return httpx.Response(422, json={"detail": "invalid protocol"})
                    return httpx.Response(200, json={"ttl": 999})
                return httpx.Response(200, json={"ttl": 15})
            if path.endswith("/heartbeat") and consumer.startswith("heartbeat"):
                await active.wait()
                if consumer == "heartbeat_json":
                    return httpx.Response(200, text="invalid JSON")
                if consumer == "heartbeat_error":
                    raise RuntimeError("synthetic control error")
                return httpx.Response(200, json={"cancel": "false"})
            if path == "/worker/preview":
                if body.get("consume_actions") is False or consumer != "preview":
                    return httpx.Response(200, json={"sessions": [], "actions": []})
                await active.wait()
                return httpx.Response(
                    200,
                    json={
                        "sessions": [
                            {
                                "id": old_session,
                                "repository": instance.repository_config.repository,
                                "branch": "conflicting/branch",
                            }
                        ],
                        "actions": [],
                        "desired": [],
                        "expired": [
                            {
                                "id": old_session,
                                "repository": instance.repository_config.repository,
                                "branch": "conflicting/branch",
                            }
                        ],
                    },
                )
            if path == "/worker/presence":
                return httpx.Response(
                    200,
                    json={
                        "draining": False,
                        "active_jobs": 0,
                        "interrupted_jobs": 0,
                        "reserved_sessions": 0,
                        "assignment": dict(job, state="assigned"),
                    },
                )
            if path.endswith("/start"):
                claims.append(job["id"])
                return httpx.Response(200, json={"state": "running"})
            if path.endswith("/reconcile"):
                return httpx.Response(200, json={"state": "running"})
            if path.endswith("/finish"):
                finishes.append(body)
            return httpx.Response(200, json={"ok": True, "cancel": False})

        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url=instance.args.server, transport=httpx.MockTransport(transport)
        )

        async def diagnostic(source, session):
            code = (
                f"import os,time; from pathlib import Path; Path({str(pid_file)!r}).write_text(str(os.getpid())); "
                "print('ready', flush=True); time.sleep(60)"
            )
            return await instance.command(
                [sys.executable, "-u", "-c", code],
                cwd=source,
                on_line=lambda line: active.set() if line.strip() == "ready" else None,
            )

        instance.diagnostic = diagnostic
        expected = (
            "Cleanup branch conflicts"
            if consumer == "preview"
            else "Coordinator rejected worker renewal"
            if consumer == "renewal_rejected"
            else "synthetic control error"
            if consumer == "heartbeat_error"
            else "Coordinator invariant failed"
            if consumer.startswith("heartbeat")
            else "Invalid worker renewal"
        )
        error_type = RuntimeError if consumer == "heartbeat_error" else failures.InvariantViolation
        if consumer in ("streaming", "telemetry"):
            expected, error_type = "synthetic background error", ValueError
        with pytest.raises(error_type, match=expected):
            await asyncio.wait_for(instance.run(), timeout=10)
        assert active.is_set() and claims == [job["id"]]
        assert finishes and finishes[0]["state"] == "cancelled"
        assert retained.read_text() == "keep this state"
        assert instance.lock.closed and instance.client.is_closed
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)

    asyncio.run(run())
    event = (
        "coordinator_invariant_failed"
        if consumer in ("heartbeat_json", "heartbeat_payload")
        else "worker_consumer_failed"
    )
    assert event in capsys.readouterr().out
