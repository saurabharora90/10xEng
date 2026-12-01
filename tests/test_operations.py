"""Operational records correlate real HTTP/jobs without forwarding private content."""

import asyncio
import json

import device_test_support
import httpx
import pytest
from app_support import FENCE, create_app, seed_instance
from execution_support import begin_execution
from fastapi.testclient import TestClient
from job_support import start_job
from test_worker import make_worker

from mobile_dev import operations, server

WORKER = ""


def records(capsys):
    return [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]


def test_forwarded_operations_are_bounded_sanitized_and_bound_to_registered_identity(capsys):
    ui = "u" * 30
    with TestClient(server.create_app(ui)) as client:
        response = client.post(
            "/api/workers/register",
            headers={"Authorization": "Bearer " + ui},
            json={"worker": "mac-a"},
        )
        assert response.json() == {"worker": "mac-a"}
        seed_instance(client.app.state.store, "mac-a")
        credential = {"Authorization": "Bearer " + device_test_support.token("mac-a"), **FENCE}
        capsys.readouterr()
        body = {
            "records": [
                {
                    "event": "job_execution_finished",
                    "job": "a" * 32,
                    "session": "b" * 32,
                    "state": "succeeded",
                    "elapsed_ms": 123,
                }
            ]
        }
        response = client.put("/worker/operations?worker=mac-a", headers=credential, json=body)
        assert response.json() == {"accepted": 1}
        (row,) = records(capsys)
        assert row["component"] == "worker" and row["worker"] == "mac-a"
        assert row["job"] == "a" * 32 and row["elapsed_ms"] == 123
        for headers, path in (
            ({}, "mac-a"),
            (credential, "mac-b"),
            ({"Authorization": "Bearer " + "invalid" * 10}, "mac-a"),
        ):
            assert (
                client.put(
                    "/worker/operations?worker=" + path, headers=headers, json=body
                ).status_code
                == 401
            )
        invalid = [
            {"records": body["records"] * 33},
            {"records": [{"event": "bad\nprivate-value"}]},
            {"records": [{"event": "worker_started", "worker": "mac-b"}]},
            {"records": [{"event": "worker_started", "prompt": "private-value"}]},
            {"records": [{"event": "worker_started", "elapsed_ms": True}]},
            {"records": [{"event": "worker_started", "job": "private-value"}]},
        ]
        for payload in invalid:
            r = client.put("/worker/operations?worker=mac-a", headers=credential, json=payload)
            assert r.status_code == 400 and "private-value" not in r.text
        assert (
            client.put(
                "/worker/operations?worker=mac-a",
                headers=credential,
                content=b"x" * 65537,
            ).status_code
            == 415
        )
        assert (
            client.put(
                "/worker/operations?worker=mac-a",
                headers=credential | {"Content-Type": "application/json"},
                content=b"x" * 65537,
            ).status_code
            == 413
        )
        assert (
            client.post(
                "/api/workers/mac-a/revoke", headers={"Authorization": "Bearer " + ui}, json={}
            ).status_code
            == 200
        )
        assert (
            client.put("/worker/operations?worker=mac-a", headers=credential, json=body).status_code
            == 401
        )
        rows = records(capsys)
        assert all(row["component"] == "coordinator" for row in rows)
        assert "private-value" not in json.dumps(rows)


@pytest.mark.parametrize("failure", [False, True, "timeout"])
def test_worker_telemetry_buffer_is_bounded_and_failed_batches_are_not_replayed(
    tmp_path, capsys, failure
):
    async def run():
        instance = make_worker(tmp_path)
        for index in range(257):
            instance.log("dependency_cache_ready", elapsed_ms=index)
        assert len(instance.operation_records) == 256
        assert instance.operation_records[0]["elapsed_ms"] == 1
        assert not {"timestamp", "worker", "component"} & instance.operation_records[0].keys()
        instance.operation_records.clear()
        instance.log("worker_started")
        sent, done = asyncio.Event(), asyncio.Event()
        batches = []

        async def handle(request):
            if request.url.path.endswith("/reconcile"):
                return httpx.Response(200, json={"state": "running"})
            assert request.method == "PUT" and request.url.params["worker"] == "test-worker"
            batches.append(json.loads(request.content))
            if len(batches) == 1:
                sent.set()
                if failure == "timeout":
                    await asyncio.sleep(10)
                return httpx.Response(503 if failure else 200, json={"accepted": 1})
            done.set()
            return httpx.Response(200, json={"accepted": 1})

        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(handle)
        )
        task = asyncio.create_task(instance.forward_operations())
        try:
            await asyncio.wait_for(sent.wait(), 4)
            instance.job = {"id": "a" * 32, "session": "b" * 32}
            instance.log("job_execution_started")
            await asyncio.wait_for(done.wait(), 6)
            assert len(batches) == 2
            assert batches[0]["records"][0]["event"] == "worker_started"
            assert batches[1]["records"][0]["event"] == "job_execution_started"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())
    assert "private" not in json.dumps(records(capsys))


def test_json_field_allowlist_and_logging_failure_do_not_change_outcomes(capsys, monkeypatch):
    operations.emit(
        "worker",
        "job_execution_started",
        worker="mac4-mobile-dev",
        job="a" * 32,
        session="b" * 32,
        ready=False,
        free_bytes=123,
        error_type="RuntimeError\nprivate content",
        state="failed\nsecret",
        route="/untrusted?token=secret",
        status=True,
        elapsed_ms=-1,
    )
    (row,) = records(capsys)
    assert row["worker"] == "mac4-mobile-dev" and row["job"] == "a" * 32
    assert row["session"] == "b" * 32 and row["ready"] is False and row["free_bytes"] == 123
    assert not {"error_type", "state", "route", "status", "elapsed_ms"} & row.keys()
    assert row["component"] == "worker" and row["severity"] == "INFO"
    assert "timestamp" in row

    class BrokenOutput:
        def write(self, _value):
            raise OSError("disk error with private details")

    monkeypatch.setattr(operations.sys, "stdout", BrokenOutput())
    operations.emit("worker", "worker_started")


def test_request_logs_use_template_and_request_id_without_query_headers_or_body(capsys):
    app = server.create_app("dashboard-secret-" + "a" * 30)
    with TestClient(app) as client:
        response = client.post(
            "/api/requests?token=private-query",
            json={"prompt": "private-request"},
            headers={"Authorization": "Bearer private-auth"},
        )
        assert response.status_code == 401
        (row,) = records(capsys)
        assert row["request_id"] == response.headers["X-Request-ID"]
        assert row["route"] == "/api/requests" and row["status"] == 401
        assert row["severity"] == "WARNING" and row["elapsed_ms"] >= 0
        assert "private" not in json.dumps(row)
        assert client.get("/unmatched-private-path?token=private-query").status_code == 404
        (row,) = records(capsys)
        assert "route" not in row and "private" not in json.dumps(row)
        assert client.get("/health").status_code == 200
        assert records(capsys) == []


def test_worker_and_session_ids_are_attached_only_after_worker_authorization(capsys):
    ui, token = "a" * 30, WORKER
    app = create_app(ui)
    db = app.state.store
    job = db.submit("Secret title", "owner", "source", "Secret prompt", "diagnostic", "one")
    claim = start_job(db, "mac", "test")
    with TestClient(app) as client:
        body = {
            "worker": "mac",
            "lease": claim["lease"],
            "state": "succeeded",
            "message": "private-result",
        }
        response = client.post(
            f"/worker/jobs/{job['id']}/finish",
            json=body,
            headers={"Authorization": "Bearer " + token, **FENCE},
        )
        assert response.status_code == 200
        (row,) = records(capsys)
        assert row["worker"] == "mac" and row["job"] == job["id"]
        assert row["route"] == "/worker/jobs/{job}/finish"
        assert "private" not in json.dumps(row) and claim["lease"] not in json.dumps(row)
        client.post("/worker/recover", json={"worker": "spoofed"})
        (row,) = records(capsys)
        assert "worker" not in row
        client.cookies.set("mobile_dev", ui)
        assert (
            client.post(
                f"/api/sessions/{job['session']}/context", json={"instructions": "private-context"}
            ).status_code
            == 200
        )
        (row,) = records(capsys)
        assert row["session"] == job["session"] and "private" not in json.dumps(row)


def test_unhandled_request_exception_logs_type_without_error_text(capsys):
    app = create_app("a" * 30)

    @app.post("/test-error")
    def fail():
        raise RuntimeError("private credentials in error")

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post("/test-error").status_code == 500
        (row,) = records(capsys)
        assert row["status"] == 500 and row["error_type"] == "RuntimeError"
        assert row["severity"] == "ERROR" and "private" not in json.dumps(row)


@pytest.mark.parametrize("confirmed", [True, False])
def test_native_job_records_include_worker_session_job_and_reporting_outcome(
    tmp_path, capsys, confirmed
):
    async def run():
        instance = make_worker(tmp_path)
        instance.args.job_timeout = 10

        async def handle(request):
            if request.url.path.endswith("/reconcile"):
                return httpx.Response(200, json={"state": "running"})
            if request.url.path.endswith("/finish") and not confirmed:
                return httpx.Response(503, text="private coordinator error")
            return httpx.Response(200, json={"ok": True, "cancel": False})

        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(handle)
        )
        job = {
            "id": "a" * 32,
            "session": "b" * 32,
            "kind": "diagnostic",
            "prompt": "private task prompt",
            "lease": "private-lease",
        }
        try:
            job.update(
                repository=instance.repository_config.repository,
                branch=instance.repository_config.branch(job["session"]),
            )
            begin_execution(instance, job)
            await instance.execute(job)
            instance.log("live_stream_reconnecting", session="c" * 32, severity="WARNING")
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())
    rows = records(capsys)
    start, finish, stream = rows
    assert start["event"] == "job_execution_started" and start["kind"] == "diagnostic"
    assert finish["event"] == "job_execution_finished" and finish["state"] == "succeeded"
    assert finish["outcome"] == ("reported" if confirmed else "unconfirmed")
    assert finish["severity"] == ("INFO" if confirmed else "WARNING")
    for row in (start, finish):
        assert (
            row["worker"] == "test-worker" and row["job"] == "a" * 32 and row["session"] == "b" * 32
        )
    assert stream["session"] == "c" * 32 and "job" not in stream
    assert "private" not in json.dumps(rows)


@pytest.mark.parametrize("cancel", [True, False])
def test_heartbeat_stop_records_are_correlated_without_provider_errors(tmp_path, capsys, cancel):
    async def run():
        instance = make_worker(tmp_path)
        instance.job = {"id": "a" * 32, "session": "b" * 32, "lease": "private-lease"}
        requested = asyncio.Event()

        async def handle(_request):
            requested.set()
            if not cancel:
                return httpx.Response(409, json={"detail": "expired"})
            return httpx.Response(200, json={"cancel": True})

        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(handle)
        )
        try:
            if cancel:
                await instance.heartbeat(instance.job)
                assert instance.stop.is_set()
            else:
                task = asyncio.create_task(instance.heartbeat(instance.job))
                await asyncio.wait_for(requested.wait(), 2)
                assert not task.done() and not instance.stop.is_set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())
    (row,) = records(capsys)
    assert row["event"] == ("job_stop_requested" if cancel else "job_heartbeat_failed")
    assert row["job"] == "a" * 32 and row["session"] == "b" * 32
    assert row["severity"] == "WARNING" and "private" not in json.dumps(row)


def test_real_preview_loop_reports_input_failure_for_its_own_session(tmp_path, capsys, monkeypatch):
    async def run():
        instance = make_worker(tmp_path)
        a, b = "a" * 32, "b" * 32
        instance.previews = {a: "device-a", b: "device-b"}
        instance.preview_ready.update((a, b))
        instance.job = {"id": "c" * 32, "session": b}
        (instance.root / b).mkdir()
        tools = tmp_path / "fake-tools"
        tools.mkdir()
        for name in ("axe", "xcrun"):
            executable = tools / name
            executable.write_text("#!/bin/sh\necho private-tool-error >&2\nexit 1\n")
            executable.chmod(0o700)
        monkeypatch.setenv("PATH", str(tools))
        continued = asyncio.Event()
        polls = []

        async def handle(_request):
            polls.append(True)
            if len(polls) > 1:
                continued.set()
            return httpx.Response(
                200,
                json={
                    "sessions": [{"id": a, "state": "open"}, {"id": b, "state": "open"}],
                    "desired": [a, b],
                    "actions": [
                        {
                            "session": a,
                            "payload": json.dumps({"kind": "text", "text": "private-input"}),
                        }
                    ]
                    if len(polls) == 1
                    else [],
                },
            )

        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(handle)
        )
        task = asyncio.create_task(instance.preview())
        try:
            await asyncio.wait_for(continued.wait(), 4)
            assert not task.done()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())
    (row,) = records(capsys)
    assert row["event"] == "simulator_input_failed"
    assert row["session"] == "a" * 32 and "job" not in row
    assert "private" not in json.dumps(row)
