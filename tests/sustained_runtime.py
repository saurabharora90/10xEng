"""Opt-in packaged service load; synthetic executors use only real public protocols.

Set MOBILE_DEV_TEST_SUSTAINED_SECONDS=180 for acceptance (shorter values are development
smoke checks). This verifies relay transport, not H.264 decoding or native execution.
MOBILE_DEV_TEST_RUNTIME_BLOCKER=1 additionally requires bounded server failure and
recovery under a deliberately held fleet lock; a client timeout does not pass it.
MOBILE_DEV_TEST_RESOURCE_BLOCKER_SECONDS=70 holds only the dispatch resource lock;
unrelated writes, coordinator health and worker renewals must continue while it is held.
"""

import asyncio
import contextlib
import json
import os
import struct
import subprocess
import time
import uuid

import device_test_support
import httpx
import psycopg
from websockets.asyncio.client import connect


class Load:
    def __init__(self, origin, token, duration, compose):
        self.origin = origin
        self.token, self.duration, self.compose = token, duration, compose
        self.deadline = 0
        self.latencies = {}
        self.completed = {"mac-a": [], "mac-b": []}
        self.identities = {}
        self.sessions = {}
        self.output = None
        self.failures = []
        self.claimed = set()
        self.resource_hold = 0

    async def request(self, client, method, path, *, budget=5, **kwargs):
        started = time.monotonic()
        try:
            response = await client.request(method, path, timeout=budget, **kwargs)
            response.raise_for_status()
        except (httpx.HTTPError, TimeoutError) as error:
            self.failures.append(
                {"path": path, "error": type(error).__name__, "elapsed": time.monotonic() - started}
            )
            # Capture blockers before TaskGroup cancellation releases our fault-injection lock.
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.capture_blockers)
            raise
        elapsed = time.monotonic() - started
        self.latencies[path] = max(elapsed, self.latencies.get(path, 0))
        assert elapsed <= budget, f"{path} took {elapsed:.2f}s (budget {budget}s)"
        return response.json()

    async def post(self, client, path, payload):
        return await self.request(client, "POST", path, json=payload)

    async def submit(self, admin, source):
        key = uuid.uuid4().hex
        return await self.post(
            admin, "/api/requests", {"source": source, "request_key": key, "prompt": key}
        )

    async def execute(self, client, worker):
        status = await self.post(
            client, "/worker/presence", {"worker": worker, "max_active_sessions": 8}
        )
        job = status["assignment"]
        if job is None:
            return None
        started = await self.post(
            client, f"/worker/jobs/{job['id']}/start", {"worker": worker, "lease": job["lease"]}
        )
        if started["state"] == "assigned":
            return None
        assert started["state"] == "running"
        if job:
            assert job["id"] not in self.claimed, "A completed execution was replayed"
            self.claimed.add(job["id"])
            body = {"worker": worker, "lease": job["lease"]}
            assert not (await self.post(client, f"/worker/jobs/{job['id']}/heartbeat", body))[
                "cancel"
            ]
            await self.post(
                client,
                f"/worker/jobs/{job['id']}/finish",
                {**body, "message": "Synthetic executor completed"},
            )
            self.completed[worker].append(time.monotonic())
        return job

    async def controls(self, client, worker):
        while time.monotonic() < self.deadline:
            await self.post(client, "/worker/instance/renew", {"worker": worker})
            status = await self.post(
                client, "/worker/presence", {"worker": worker, "max_active_sessions": 8}
            )
            instance = status["instance"]
            assert instance["active"] and status["interrupted_jobs"] == 0
            assert (instance["run"], instance["epoch"]) == self.identities[worker]
            reply = await self.post(client, "/worker/preview", {"worker": worker})
            session = self.sessions[worker]
            assert session in reply["desired"], "Connected viewer lost preview demand"
            await self.post(
                client,
                "/worker/preview-state",
                {"worker": worker, "session": session, "state": "active"},
            )
            await asyncio.sleep(2)

    async def jobs(self, client, worker):
        while time.monotonic() < self.deadline:
            await self.execute(client, worker)
            await asyncio.sleep(0.2)

    async def admin_writes(self, admin, separate):
        while time.monotonic() < self.deadline:
            # Follow-ups retain the worker assignment; a separate session exercises global writes
            # without intentionally closing either stream.
            for session in self.sessions.values():
                key = uuid.uuid4().hex
                await self.post(
                    admin,
                    "/api/requests",
                    {
                        "session_id": session,
                        "source": "followup",
                        "request_key": key,
                        "prompt": key,
                    },
                )
            for state in ("closed", "open"):
                await self.post(admin, f"/api/sessions/{separate}", {"state": state})
            async with httpx.AsyncClient(base_url=self.origin) as browser:
                await self.post(browser, "/login", {"token": self.token})
                for session in self.sessions.values():
                    page = await self.request(
                        browser, "GET", "/api/preview-state", params={"session": session}
                    )
                    assert [row["id"] for row in page["sessions"]] == [session]
                    assert all(row["session"] == session for row in page["jobs"])
                    assert all("lease" not in row for row in page["jobs"])
                    admin_page = await self.request(
                        browser, "GET", "/api/state", params={"session": session}
                    )
                    assert any(row["id"] == session for row in admin_page["sessions"])
                    assert all("lease" not in row for row in admin_page["jobs"])
                # Logging out a shared token login explicitly closes every token viewer.
                # Use cookie replacement via /login, without intentionally revoking streams.
            await asyncio.sleep(4)

    async def media(self, worker, headers, ready):
        session = self.sessions[worker]
        websocket = self.origin.replace("http://", "ws://")
        async with (
            connect(
                f"{websocket}/worker/live/{session}?worker={worker}", additional_headers=headers
            ) as producer,
            connect(
                f"{websocket}/api/sessions/{session}/live",
                origin=self.origin,
                additional_headers={"Cookie": "mobile_dev=" + self.token},
            ) as viewer,
        ):

            async def receive_until(socket, expected):
                async with asyncio.timeout(3):
                    while True:
                        message = await socket.recv()
                        if expected(message):
                            return message

            await receive_until(
                viewer, lambda m: isinstance(m, str) and json.loads(m).get("controller") is True
            )
            await receive_until(producer, lambda m: json.loads(m).get("kind") == "keyframe")
            ready.set()
            index = 0
            while time.monotonic() < self.deadline:
                index += 1
                frame = struct.pack(">Bd", 2, index * 200.0) + b"synthetic-frame"
                started = time.monotonic()
                await producer.send(frame)
                await receive_until(viewer, lambda m, frame=frame: m == frame)
                await viewer.send(json.dumps({"kind": "home", "id": index}))
                await receive_until(
                    producer, lambda m, index=index: json.loads(m).get("id") == index
                )
                await producer.send(json.dumps({"id": index, "ok": True}))
                await receive_until(
                    viewer,
                    lambda m, index=index: isinstance(m, str) and json.loads(m).get("id") == index,
                )
                assert time.monotonic() - started < 3, (
                    "Media/input round trip exceeded three seconds"
                )
                await asyncio.sleep(0.2)

    async def health(self, client, baseline):
        while time.monotonic() < self.deadline:
            response = await client.get(self.origin + "/health", timeout=2)
            response.raise_for_status()
            current = await asyncio.to_thread(self.container_state)
            assert current == baseline, f"Coordinator restarted or became unhealthy: {current}"
            await asyncio.sleep(2)

    def container_state(self):
        identities = self.compose("ps", "--quiet").splitlines()
        result = subprocess.run(
            ["docker", "inspect", *identities],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return sorted(
            (
                row["Name"],
                row["Id"],
                row["State"]["StartedAt"],
                row["RestartCount"],
                row["State"]["Status"],
                row["State"]["Health"]["Status"],
            )
            for row in json.loads(result.stdout)
        )

    async def exercise(self):
        async with contextlib.AsyncExitStack() as stack:
            admin = await stack.enter_async_context(
                httpx.AsyncClient(
                    base_url=self.origin, headers={"Authorization": "Bearer " + self.token}
                )
            )
            # The restart smoke consumed notifications but intentionally left its jobs queued.
            # Resolve them through the public API before the synthetic executors start.
            snapshot = await self.request(admin, "GET", "/api/state")
            for job in snapshot["jobs"]:
                if job["state"] == "queued":
                    await self.post(admin, f"/api/jobs/{job['id']}/cancel", {})
            clients = {}
            for worker in self.completed:
                await self.post(admin, "/api/workers/register", {"worker": worker})
                ticket = await self.post(admin, f"/api/workers/{worker}/enrollment", {})
                token = device_test_support.token(worker)
                await self.post(
                    admin,
                    "/bootstrap/enroll",
                    {"worker": worker, "ticket": ticket["ticket"], "token": token},
                )
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        base_url=self.origin, headers={"Authorization": "Bearer " + token}
                    )
                )
                run = uuid.uuid4().hex
                lease = await self.post(
                    client,
                    "/worker/instance/acquire",
                    {"worker": worker, "installation": uuid.uuid4().hex, "run": run},
                )
                self.identities[worker] = (run, lease["epoch"])
                client.headers.update(
                    {"X-Mobile-Dev-Run": run, "X-Mobile-Dev-Epoch": str(lease["epoch"])}
                )
                await self.post(admin, f"/api/workers/{worker}/drain", {"draining": False})
                clients[worker] = client
                queued = await self.submit(admin, "sustained:" + worker)
                async with asyncio.timeout(20):
                    while True:
                        job = await self.execute(client, worker)
                        if job and job["id"] == queued["id"]:
                            self.sessions[worker] = job["session"]
                            break
            administration = await self.submit(admin, "sustained:admin")
            async with asyncio.timeout(20):
                while True:
                    job = await self.execute(clients["mac-a"], "mac-a")
                    if job and job["id"] == administration["id"]:
                        break
            separate = administration["session"]
            self.deadline = time.monotonic() + self.duration
            baseline = await asyncio.to_thread(self.container_state)
            async with asyncio.timeout(25):
                while not (baseline and all(row[4:] == ("running", "healthy") for row in baseline)):
                    await asyncio.sleep(1)
                    baseline = await asyncio.to_thread(self.container_state)
            async with asyncio.TaskGroup() as tasks:
                ready = {worker: asyncio.Event() for worker in clients}
                for worker, client in clients.items():
                    headers = {
                        key: value
                        for key, value in client.headers.items()
                        if key in ("authorization", "x-mobile-dev-run", "x-mobile-dev-epoch")
                    }
                    tasks.create_task(self.media(worker, headers, ready[worker]))
                async with asyncio.timeout(10):
                    await asyncio.gather(*(event.wait() for event in ready.values()))
                started = time.monotonic()
                self.deadline = started + self.duration
                for worker, client in clients.items():
                    tasks.create_task(self.controls(client, worker))
                    tasks.create_task(self.jobs(client, worker))
                tasks.create_task(self.admin_writes(admin, separate))
                tasks.create_task(self.health(admin, baseline))
                hold = float(os.environ.get("MOBILE_DEV_TEST_RESOURCE_BLOCKER_SECONDS", "0"))
                if hold:
                    assert 0 < hold < self.duration - 20, "Leave time to verify dispatch recovery"
                    self.resource_hold = hold
                    tasks.create_task(self.resource_blocker(hold))
            for worker, moments in self.completed.items():
                during = [at for at in moments if at >= started]
                assert during and max(during) >= self.deadline - 20, (
                    f"Dispatch stopped for {worker}"
                )
                assert (
                    max(
                        b - a
                        for a, b in zip([started, *during], [*during, self.deadline], strict=True)
                    )
                    < self.resource_hold + 25
                )
            assert await asyncio.to_thread(self.container_state) == baseline
            if os.environ.get("MOBILE_DEV_TEST_RUNTIME_BLOCKER") == "1":
                await self.blocker(clients["mac-a"])

    async def blocker(self, client):
        # This deliberately blocks writes. Require server-side bounded failure, not a client timeout.
        with psycopg.connect(self.database_url, options="-c statement_timeout=10000") as blocker:
            blocker.execute("SELECT pg_advisory_xact_lock(210031)")
            started = time.monotonic()
            response = await client.post("/worker/presence", json={"worker": "mac-a"}, timeout=8)
            assert response.status_code == 503 and time.monotonic() - started < 7, (
                "Blocked write must fail within its server budget"
            )
        await self.post(client, "/worker/instance/renew", {"worker": "mac-a"})
        await self.post(client, "/worker/presence", {"worker": "mac-a"})

    async def resource_blocker(self, seconds):
        await asyncio.sleep(5)
        async with await psycopg.AsyncConnection.connect(
            self.database_url, application_name="acceptance-dispatch-resource-blocker"
        ) as blocker:
            await blocker.execute(
                "SELECT pg_advisory_xact_lock(210032, hashtext('dispatch-outbox'))"
            )
            await asyncio.sleep(seconds)

    def capture_blockers(self):
        with psycopg.connect(self.database_url, connect_timeout=3) as db:
            db.execute("SET LOCAL statement_timeout='3s'")
            rows = db.execute(
                "SELECT pid,application_name,state,wait_event_type,wait_event,"
                "pg_blocking_pids(pid),query FROM pg_stat_activity "
                "WHERE datname=current_database()"
            ).fetchall()
        self.output.joinpath("sustained-blockers.json").write_text(
            json.dumps(rows, default=str, indent=2)
        )


def run(origin, token, duration, database_url, compose, output):
    load = Load(origin, token, duration, compose)
    load.database_url = database_url
    load.output = output
    completed_successfully = False
    try:
        asyncio.run(load.exercise())
        completed_successfully = True
    except BaseException:
        (output / "sustained-container.log").write_text(
            compose("logs", "--no-color", "--tail", "300")
        )
        if not (output / "sustained-blockers.json").exists():
            with contextlib.suppress(Exception):
                load.capture_blockers()
        raise
    finally:
        (output / "sustained-metrics.json").write_text(
            json.dumps(
                {
                    "duration": duration,
                    "acceptance_duration": duration >= 180,
                    "completed_successfully": completed_successfully,
                    "max_latency_seconds": load.latencies,
                    "failures": load.failures,
                    "completed": {key: len(value) for key, value in load.completed.items()},
                },
                indent=2,
            )
        )
