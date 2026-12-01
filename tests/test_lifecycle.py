"""A real service and worker survive process restarts with durable queued work."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.responses import JSONResponse
from render_support import render_signal as render_signal
from render_support import update_signal
from test_dispatch_pubsub import emulator as emulator

from mobile_dev import (
    database,
    device_enrollment,
    private_files,
    repository_config,
    server,
    worker,
    worker_credentials,
    worker_instances,
)

INSTANCE_TTL = 12


def create_fault_app():
    """Lose one acknowledgement after the real finish transaction has committed."""
    app = server.create_app()
    # Keep real expiry/renewal, but do not wait a production minute in each scenario.
    # The job lease still expires first; the worker renews its process lease every 3s.
    worker_instances.TTL = INSTANCE_TTL
    app.state.store.lease_seconds = 8
    dropped = Path(os.environ["LIFECYCLE_DROPPED_FINISH"])

    @app.middleware("http")
    async def lose_finish_response(request, call_next):
        starting = request.url.path.endswith("/start")
        response = await call_next(request)
        start_dropped = Path(os.environ["LIFECYCLE_DROPPED_START"])
        if starting and response.status_code == 200 and not start_dropped.exists():
            start_dropped.write_text("committed start; acknowledgement deliberately lost")
            return JSONResponse({"error": "synthetic lost start response"}, status_code=503)
        if (
            request.method == "POST"
            and request.url.path.endswith("/finish")
            and response.status_code == 200
            and not dropped.exists()
        ):
            dropped.write_text("committed finish; acknowledgement deliberately lost")
            return JSONResponse({"error": "synthetic lost acknowledgement"}, status_code=503)
        return response

    return app


def run_fault_worker():
    """Use the real command supervisor with a disposable external-effect canary."""
    diagnostic = worker.Worker.diagnostic

    async def command_then_diagnostic(self, worktree, session):
        job = self.job["id"]
        code = (
            "import os,time; from pathlib import Path; "
            f"Path({str(os.environ['LIFECYCLE_EFFECTS'])!r}).open('a').write({job!r}+'\\n'); "
            f"Path({str(Path(os.environ['LIFECYCLE_EFFECTS']).parent / (job + '.pid'))!r})"
            ".write_text(str(os.getpid())); "
            f"time.sleep({self.args.diagnostic_delay!r})"
        )
        await self.command([sys.executable, "-c", code], cwd=worktree)
        delay = self.args.diagnostic_delay
        self.args.diagnostic_delay = 0
        try:
            return await diagnostic(self, worktree, session)
        finally:
            self.args.diagnostic_delay = delay

    worker.Worker.diagnostic = command_then_diagnostic
    worker.main()


def wait_for(check, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = check()
            if result:
                return result
        except (httpx.HTTPError, ValueError):
            pass
        time.sleep(0.1)
    raise AssertionError("Timed out waiting for lifecycle acceptance check")


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("admission", ["dedicated", "shared"])
def test_device_queue_service_and_worker_restart(
    tmp_path, request, emulator, admission, monkeypatch
):
    activity = None
    if admission == "shared":
        activity = request.getfixturevalue("render_signal")
        # Refresh the supplied input at each worker start; this scenario tests
        # resource admission, while the reader's stale-signal cases run separately.
        monkeypatch.setenv("MOBILE_DEV_RENDER_MAX_AGE_SECONDS", "60")
    else:
        monkeypatch.setenv("MOBILE_DEV_RENDER_ACTIVITY_FILE", "")
        monkeypatch.setenv("MOBILE_DEV_MIN_AVAILABLE_MEMORY_GIB", "0")
    pubsub_emulator = emulator
    skill = tmp_path / "skills/build-and-audit/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\nname: build-and-audit\ndescription: Synthetic diagnostic test workflow\n---\n"
        "# Diagnostic lifecycle fixture\n"
    )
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
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", repository_config.load().remote],
        check=True,
    )
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    ui_token = "ui-" + "a" * 40
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            (str(Path(worker.__file__).parent.parent), str(Path(__file__).parent))
        ),
        "MOBILE_DEV_UI_TOKEN": ui_token,
        "LIFECYCLE_DROPPED_FINISH": str(tmp_path / "dropped-finish"),
        "LIFECYCLE_EFFECTS": str(tmp_path / "effects.log"),
        "LIFECYCLE_DROPPED_START": str(tmp_path / "dropped-start"),
    }
    env.pop("MOBILE_DEV_DATABASE_URL", None)
    cfg = pubsub_emulator.config
    env.update(cfg.environment())
    token_file = tmp_path / "credentials/worker.token"
    env["MOBILE_DEV_WORKER_TOKEN_FILE"] = str(token_file)
    for name in tuple(env):
        if name.startswith("MOBILE_DEV_GOOGLE_") or name in (
            "GOOGLE_APPLICATION_CREDENTIALS",
            "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
        ):
            env.pop(name)
    env["MOBILE_DEV_DATABASE_URL"] = request.getfixturevalue("database_url")
    url = f"http://127.0.0.1:{port}"
    client = httpx.Client(base_url=url, headers={"Authorization": f"Bearer {ui_token}"}, timeout=2)
    logs = (tmp_path / "process.log").open("w")
    processes = []

    def start_service():
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "test_lifecycle:create_fault_app",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--no-access-log",
            ],
            env=env,
            stdout=logs,
            stderr=logs,
        )
        processes.append(process)
        wait_for(lambda: client.get("/health").status_code == 200)
        return process

    def start_worker(delay=".1"):
        if activity is not None:
            update_signal(activity)
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from test_lifecycle import run_fault_worker; run_fault_worker()",
                "--repo",
                str(repo),
                "--state",
                str(tmp_path / "worker"),
                "--server",
                url,
                "--worker",
                "acceptance",
                "--skills-directory",
                str(skill.parent.parent),
                "--diagnostic-delay",
                delay,
                "--max-active-sessions",
                "2",
            ],
            env={
                key: value
                for key, value in env.items()
                if not key.startswith("MOBILE_DEV_PUBSUB_")
                and key
                not in (
                    "PUBSUB_EMULATOR_HOST",
                    "MOBILE_DEV_DATABASE_URL",
                )
            },
            stdout=logs,
            stderr=logs,
        )
        processes.append(process)
        return process

    def submit(key, session=None):
        response = client.post(
            "/api/requests",
            json={
                "title": key,
                "owner": "acceptance",
                "source": key,
                "request_key": key,
                "prompt": "workspace check",
                "session_id": session,
            },
        )
        response.raise_for_status()
        return response.json()

    def job_state(job):
        snapshot = client.get("/api/state", params={"session": job["session"]}).json()
        return next(j["state"] for j in snapshot["jobs"] if j["id"] == job["id"])

    def effects():
        path = tmp_path / "effects.log"
        return path.read_text().splitlines() if path.exists() else []

    def child_stopped(pidfile):
        result = subprocess.run(
            ["ps", "-o", "stat=", "-p", pidfile.read_text()], capture_output=True, text=True
        )
        return result.returncode != 0 or result.stdout.strip().startswith("Z")

    try:
        service = start_service()
        client.post("/api/workers/register", json={"worker": "acceptance"}).raise_for_status()
        ticket = client.post("/api/workers/acceptance/enrollment", json={}).json()["ticket"]
        ticket_file = tmp_path / "credentials/enrollment-ticket"
        private_files.save_private(ticket_file, ticket)
        device_enrollment.enroll(url, "acceptance", ticket_file, token_file)
        client.post("/api/workers/acceptance/drain", json={"draining": False}).raise_for_status()
        first, second = submit("first"), submit("second")
        stop_process(service)
        service = start_service()
        assert job_state(first) == job_state(second) == "queued"
        if activity is not None:
            update_signal(activity, active=1)
        native = start_worker()
        if activity is not None:
            wait_for(
                lambda: any(
                    "rendering_busy" in w["detail"]
                    for w in client.get("/api/state").json()["workers"]
                )
            )
            assert job_state(first) == job_state(second) == "queued" and not effects()
            update_signal(activity, active=0)
        wait_for(lambda: job_state(second) == "succeeded")
        assert job_state(first) == "succeeded"
        dropped = tmp_path / "dropped-finish"
        wait_for(dropped.exists)
        assert (tmp_path / "dropped-start").exists()
        # Redelivery after a committed finish returns the same terminal job,
        # never a second execution, even though the worker saw HTTP 503.
        duplicate = submit("first")
        assert duplicate["id"] == first["id"] and duplicate["state"] == "succeeded"
        first_probe = tmp_path / "worker" / first["session"] / "source/MOBILE_DEV_PROBE.txt"
        assert first_probe.read_text() == "created\n"
        if activity is not None:
            # Shared admission has now blocked, resumed and completed real work.
            # Run the admission-independent recovery scenarios once, on the dedicated worker.
            assert effects().count(first["id"]) == effects().count(second["id"]) == 1
            return
        client.post(
            f"/api/sessions/{first['session']}", json={"state": "closed"}
        ).raise_for_status()
        client.post(f"/api/sessions/{first['session']}", json={"state": "open"}).raise_for_status()
        reopened = submit("reopened", first["session"])
        wait_for(lambda: job_state(reopened) == "succeeded")
        probe = tmp_path / "worker" / first["session"] / "source/MOBILE_DEV_PROBE.txt"
        assert probe.read_text() == "created\nresumed\n"
        other_probe = tmp_path / "worker" / second["session"] / "source/MOBILE_DEV_PROBE.txt"
        assert other_probe.read_text() == "created\n"
        stop_process(native)
        # Kill the actual worker while a job is active, then recover on restart.
        native = start_worker("120")
        interrupted = submit("interrupted", first["session"])
        wait_for(lambda: job_state(interrupted) == "running")
        child_pid = tmp_path / (interrupted["id"] + ".pid")
        wait_for(lambda: interrupted["id"] in effects() and child_pid.exists())
        native.send_signal(signal.SIGKILL)
        native.wait(timeout=10)
        wait_for(lambda: child_stopped(child_pid))
        # Advance the dead process's lease; the live outage case below exercises
        # real TTL expiry. No former process may execute during takeover.
        with database.connect(env["MOBILE_DEV_DATABASE_URL"]) as connection:
            connection.execute("UPDATE worker_instances SET deadline=1 WHERE worker='acceptance'")
        native = start_worker()
        # A new process recovers only after the prior process group has stopped.
        wait_for(lambda: job_state(interrupted) == "cancelled", timeout=75)
        assert child_stopped(child_pid)
        resumed = submit("after-restart", first["session"])
        wait_for(lambda: job_state(resumed) == "succeeded")
        assert probe.read_text() == "created\nresumed\nresumed\n"
        # An outage expires both leases without terminating local work.
        stop_process(native)
        native = start_worker("120")
        partitioned = submit("coordinator-outage", first["session"])
        partition_pid = tmp_path / (partitioned["id"] + ".pid")
        wait_for(lambda: partitioned["id"] in effects() and partition_pid.exists())
        stop_process(service)

        def active_child_after_instance_expiry():
            assert native.poll() is None, "Worker exited during coordinator outage"
            assert not child_stopped(partition_pid), "Outage terminated the active child"
            with database.connect(env["MOBILE_DEV_DATABASE_URL"]) as connection:
                instance = worker_instances.status(connection, "acceptance")
            return instance if instance and not instance["active"] else None

        expired_instance = wait_for(active_child_after_instance_expiry, timeout=75)
        service = start_service()
        assert job_state(partitioned) == "interrupted"
        assert native.poll() is None and not child_stopped(partition_pid)
        fenced = httpx.post(
            url + "/worker/instance/renew",
            headers={
                **worker_credentials.DeviceToken(token_file).headers(),
                "X-Mobile-Dev-Run": expired_instance["run"],
                "X-Mobile-Dev-Epoch": str(expired_instance["epoch"]),
            },
            json={"worker": "acceptance"},
            timeout=2,
        )
        assert fenced.status_code == 200 and fenced.json() == {"ttl": INSTANCE_TTL}
        client.post(f"/api/jobs/{partitioned['id']}/cancel", json={}).raise_for_status()
        wait_for(lambda: child_stopped(partition_pid))
        assert native.poll() is None  # Connectivity recovery does not restart the worker.
        pending = tmp_path / "worker/completion/pending.json"
        partition_marker = (
            tmp_path / "worker" / first["session"] / (partitioned["id"] + ".log.complete")
        )
        wait_for(lambda: job_state(partitioned) == "cancelled")
        wait_for(lambda: partition_marker.exists() and not pending.exists())
        assert json.loads(partition_marker.read_text())["state"] == "cancelled"
        assert native.poll() is None
        # Change the synthetic diagnostic delay back from 120 seconds to .1.
        stop_process(native)
        native = start_worker()
        after_outage = submit("after-coordinator-outage", first["session"])
        wait_for(lambda: job_state(after_outage) == "succeeded")
        assert probe.read_text() == "created\nresumed\nresumed\nresumed\n"
        counts = effects()
        for job in (first, second, reopened, interrupted, resumed, partitioned, after_outage):
            assert counts.count(job["id"]) == 1
        assert not (
            tmp_path / "worker" / first["session"] / (interrupted["id"] + ".log.complete")
        ).exists()
        retried_marker = tmp_path / "worker" / first["session"] / (first["id"] + ".log.complete")
        assert json.loads(retried_marker.read_text())["state"] == "succeeded"
        confirmed_marker = (
            tmp_path / "worker" / first["session"] / (after_outage["id"] + ".log.complete")
        )
        wait_for(confirmed_marker.exists)
        assert json.loads(confirmed_marker.read_text())["state"] == "succeeded"
        assert (
            client.get("/api/state", params={"session": first["session"]}).json()["jobs"][0]["id"]
            == first["id"]
        )
        assert not any(
            j["state"] in ("queued", "running", "cancelling", "interrupted")
            for j in client.get("/api/state").json()["jobs"]
        )
        assert json.loads((tmp_path / "worker/identity.json").read_text())["worker"] == "acceptance"
    except BaseException:
        logs.flush()
        print((tmp_path / "process.log").read_text()[-12000:])
        raise
    finally:
        for process in reversed(processes):
            stop_process(process)
        client.close()
        logs.close()
