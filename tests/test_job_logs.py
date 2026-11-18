"""Execution output stays bounded without changing recoverable session data."""

import asyncio
import json
import os
import sys
import time

import device_test_support
import httpx
import pytest
from app_support import FENCE, create_app
from app_support import start_job as claim_job
from execution_support import begin_execution
from fastapi.testclient import TestClient
from test_worker import make_worker

from mobile_dev import agent_response, job_logs


@pytest.mark.parametrize("exit_code", [0, 9])
def test_echoed_child_credentials_do_not_reach_durable_results_or_browser(
    tmp_path, monkeypatch, exit_code
):
    ui = "synthetic-dashboard-" + "a" * 30
    app = create_app(ui)
    headers = {"Authorization": "Bearer " + device_test_support.token(), **FENCE}
    secret = "synthetic-only-child-credential-never-persist"

    with TestClient(app) as browser:
        assert browser.post("/login", json={"token": ui}).status_code == 200
        browser.post(
            "/api/requests",
            json=dict(source="local:redaction", prompt="check", kind="agent", request_key="one"),
        ).raise_for_status()
        job = claim_job(browser, headers=headers, json={"worker": "mac"}).json()["assignment"]

        async def run():
            native = tmp_path / "native"
            native.mkdir()
            instance = make_worker(native)
            instance.args.worker = "mac"
            instance.args.job_timeout = 10
            await instance.client.aclose()
            instance.client = httpx.AsyncClient(
                base_url="http://testserver", transport=httpx.ASGITransport(app), headers=headers
            )

            async def simulator(session):
                return "synthetic-device"

            async def model(worktree, session, prompt):
                # Replace simulator/model boundaries; execute the real child command,
                # heartbeat, finish API, store and browser serialization paths.
                response = await instance.command(
                    [
                        sys.executable,
                        "-c",
                        "import os,sys; print('verified app'); "
                        "print(os.environ['CLAUDE_CODE_OAUTH_TOKEN']); "
                        f"sys.exit({exit_code})",
                    ],
                    env={"CLAUDE_CODE_OAUTH_TOKEN": secret},
                )
                return agent_response.AgentResponse(
                    response=response, summary="Verified app", outcome="completed"
                )

            monkeypatch.setattr(instance, "ensure_simulator", simulator)
            monkeypatch.setattr(instance, "agent", model)

            try:
                job.update(
                    repository=instance.repository_config.repository,
                    branch=instance.repository_config.branch(job["session"]),
                )
                begin_execution(instance, job)
                await instance.execute(job)
                log = instance.root / job["session"] / (job["id"] + ".log")
                assert secret not in log.read_text()
                assert "[REDACTED]" in log.read_text()
            finally:
                await instance.client.aclose()
                instance.lock.close()

        asyncio.run(run())
        snapshot = browser.get("/api/state").json()
        assert snapshot["jobs"][0]["state"] == ("failed" if exit_code else "succeeded")
        assert "verified app" in snapshot["jobs"][0]["result"]
        assert secret not in json.dumps(snapshot)
        assert job["lease"] not in json.dumps(snapshot)
        assert "[REDACTED]" in snapshot["jobs"][0]["result"]

    # Reopen the actual persisted database, rather than inspecting only an HTTP response.
    restored = create_app(ui).state.store.snapshot()
    assert secret not in json.dumps(restored)
    assert "[REDACTED]" in restored["jobs"][0]["result"]


def test_rotation_preserves_order_and_bounds_legacy_and_oversized_unicode(tmp_path):
    path = tmp_path / "job.log"
    for index in range(10):
        job_logs.append(path, f"{index}" * 100 + "\n", max_bytes=128)
    assert path.read_text() == "9" * 100 + "\n"
    assert path.with_suffix(".log.1").read_text() == "8" * 100 + "\n"
    assert path.with_suffix(".log.2").read_text() == "7" * 100 + "\n"
    for candidate in tmp_path.iterdir():
        candidate.write_text("🌊" * 1000)
    job_logs.append(path, "🙂" * 1000, max_bytes=128)
    assert len(list(tmp_path.iterdir())) == 3
    for candidate in tmp_path.iterdir():
        assert candidate.stat().st_size <= 128
        assert candidate.stat().st_mode & 0o077 == 0
        assert "earlier execution output omitted" in candidate.read_text()
    assert path.read_text().endswith("🙂")


@pytest.mark.parametrize("unsafe", ["symlink", "hardlink", "directory"])
def test_unsafe_rotation_target_leaves_files_unchanged(tmp_path, unsafe):
    path, outside = tmp_path / "job.log", tmp_path / "history.jsonl"
    outside.write_text("preserve conversation")
    path.write_text("previous output")
    path.chmod(0o600)
    backup = tmp_path / "job.log.2"
    if unsafe == "symlink":
        backup.symlink_to(outside)
    elif unsafe == "hardlink":
        os.link(outside, backup)
    elif unsafe == "directory":
        backup.mkdir()
    with pytest.raises(RuntimeError, match="owned regular"):
        job_logs.append(path, "new output", max_bytes=128)
    assert path.read_text() == "previous output"
    assert outside.read_text() == "preserve conversation"


def test_existing_owned_log_becomes_private(tmp_path):
    path = tmp_path / "job.log"
    path.write_text("earlier\n")
    path.chmod(0o644)
    job_logs.append(path, "current\n")
    assert path.read_text() == "earlier\ncurrent\n"
    assert path.stat().st_mode & 0o077 == 0


def test_real_command_logs_rotate_after_redaction_and_preserve_history(tmp_path, monkeypatch):
    original = job_logs.append
    monkeypatch.setattr(job_logs, "append", lambda path, text: original(path, text, max_bytes=256))

    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        directory = instance.root / session
        directory.mkdir()
        history = directory / "history.jsonl"
        history.write_text("existing conversation")
        instance.job = {"id": "b" * 32, "session": session}
        try:
            result = await instance.command(
                [sys.executable, "-c", "for i in range(100): print(str(i) + ' fake-secret')"],
                redact=("fake-secret",),
            )
            assert "99 [REDACTED]" in result
            logs = list(directory.glob("*.log*"))
            assert len(logs) == 3 and all(p.stat().st_size <= 256 for p in logs)
            assert all("fake-secret" not in p.read_text() for p in logs)
            assert "99 [REDACTED]" in (directory / ("b" * 32 + ".log")).read_text()
            assert history.read_text() == "existing conversation"
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_21_day_cleanup_preserves_recent_unconfirmed_and_nonlog_data(tmp_path, monkeypatch):
    root = tmp_path / "state"
    session = root / ("a" * 32)
    session.mkdir(parents=True, mode=0o700)
    now = time.time()
    for index, age in enumerate((22, 21, 20, 0)):
        job = str(index) * 32
        path = session / (job + ".log")
        for suffix in ("", ".1", ".2"):
            log = path.with_name(path.name + suffix)
            log.write_text("old output")
            os.utime(log, (now - age * 86400 - 1,) * 2)
        monkeypatch.setattr(job_logs.time, "time", lambda age=age: now - age * 86400)
        job_logs.completed(root, session.name, job, "succeeded")
    unconfirmed = session / ("f" * 32 + ".log")
    unconfirmed.write_text("unconfirmed output")
    history = session / "history.jsonl"
    history.write_text("conversation")
    proof = session / "proofs/before.mp4"
    proof.parent.mkdir()
    proof.write_bytes(b"pending proof")
    assert job_logs.prune(root, now=now) == 6
    assert not (session / ("0" * 32 + ".log.complete")).exists()
    assert not (session / ("1" * 32 + ".log")).exists()
    assert (session / ("2" * 32 + ".log")).exists()
    assert (session / ("3" * 32 + ".log")).exists()
    assert unconfirmed.read_text() == "unconfirmed output"
    assert history.read_text() == "conversation" and proof.read_bytes() == b"pending proof"
    assert job_logs.prune(root, now=now) == 0


@pytest.mark.parametrize("unsafe", ["symlink", "invalid", "newer-output", "unconfirmed"])
def test_cleanup_preserves_unsafe_or_ambiguous_completed_job(tmp_path, unsafe):
    session, job = "a" * 32, "b" * 32
    directory = tmp_path / session
    directory.mkdir(mode=0o700)
    log = directory / (job + ".log")
    log.write_text("preserve")
    job_logs.completed(tmp_path, session, job, "failed")
    marker = directory / (job + ".log.complete")
    record = json.loads(marker.read_text())
    record["finished_at"] -= 22 * 86400
    os.utime(log, (record["finished_at"] - 1,) * 2)
    if unsafe == "symlink":
        backup = directory / (job + ".log.2")
        backup.symlink_to(log)
    elif unsafe == "invalid":
        record["finished_at"] = "unknown"
    elif unsafe == "newer-output":
        os.utime(log, None)
    else:
        record["state"] = "interrupted"
    marker.write_text(json.dumps(record))
    assert job_logs.prune(tmp_path) == 0
    assert log.read_text() == "preserve" and marker.exists()


@pytest.mark.parametrize("number", [10**400, float("nan"), float("inf"), -float("inf")])
def test_malformed_numeric_marker_does_not_block_other_expired_jobs(tmp_path, number):
    session, now = "a" * 32, time.time()
    directory = tmp_path / session
    directory.mkdir(mode=0o700)
    for job in ("b" * 32, "c" * 32):
        path = directory / (job + ".log")
        path.write_text("output")
        os.utime(path, (now - 23 * 86400,) * 2)
        job_logs.completed(tmp_path, session, job, "succeeded")
        marker = directory / (job + ".log.complete")
        record = json.loads(marker.read_text())
        record["finished_at"] = number if job.startswith("b") else now - 22 * 86400
        marker.write_text(json.dumps(record))
    assert job_logs.prune(tmp_path, now=now) == 1
    assert (directory / ("b" * 32 + ".log")).exists()
    assert not (directory / ("c" * 32 + ".log")).exists()


@pytest.mark.parametrize("confirmed", [True, False])
def test_worker_only_expires_logs_after_confirmed_finish(tmp_path, confirmed):
    async def run():
        instance = make_worker(tmp_path)
        instance.args.job_timeout = 5
        job = {"id": "b" * 32, "session": "a" * 32, "kind": "diagnostic", "lease": "fixture"}

        async def post(path, body):
            if path.endswith("/reconcile"):
                return {"state": "running"}
            if path.endswith("/finish") and not confirmed:
                raise httpx.ConnectError("offline")
            return {}

        instance.post = post
        try:
            job.update(
                repository=instance.repository_config.repository,
                branch=instance.repository_config.branch(job["session"]),
            )
            begin_execution(instance, job)
            await instance.execute(job)
            marker = instance.root / job["session"] / (job["id"] + ".log.complete")
            assert marker.exists() is confirmed
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())
