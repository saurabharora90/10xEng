"""Packaged coordinator owns job publication, scheduling and recovery."""

import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest
import sustained_runtime
import yaml
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from test_dispatch_pubsub import emulator as emulator

from mobile_dev import store

ROOT = Path(__file__).resolve().parents[1]


def test_compose_coordinator_publishes_and_recovers_after_restart(tmp_path, database_url, emulator):
    image = os.environ.get("MOBILE_DEV_TEST_DOCKER_IMAGE")
    if not image:
        pytest.skip("Set MOBILE_DEV_TEST_DOCKER_IMAGE to a locally built production image")
    values = conninfo_to_dict(database_url)
    assert values["host"] in ("localhost", "127.0.0.1", "::1")
    values["host"] = "host.docker.internal"
    token = "compose-test-" + uuid.uuid4().hex
    environment_file = tmp_path / "public.env"
    environment_file.write_text(
        f"MOBILE_DEV_UI_TOKEN={token}\n"
        "MOBILE_DEV_LOCAL_TEST_DRIVER=1\n"
        + "".join(f"{key}={value}\n" for key, value in emulator.config.environment().items())
    )
    document = yaml.safe_load((ROOT / "compose.yaml").read_text())
    document["services"] = {key: document["services"][key] for key in ("service",)}
    document.pop("volumes")
    for name, service in document["services"].items():
        service.pop("build")
        service.pop("depends_on")
        service.pop("volumes", None)
        # Replace the operator env file; never read the checkout's real .env.
        service["env_file"] = [str(environment_file)]
        service["image"] = image
        service["restart"] = "no"
        if sys.platform.startswith("linux"):
            service["extra_hosts"] = ["host.docker.internal:host-gateway"]
        service["tmpfs"] = ["/data:rw,uid=10001,gid=10001,mode=700,size=64m"]
        service["environment"]["MOBILE_DEV_DATABASE_URL"] = make_conninfo(**values)
        service["environment"]["PGAPPNAME"] = "mobile-dev-acceptance-" + name
        service["environment"]["PUBSUB_EMULATOR_HOST"] = (
            "host.docker.internal:"
            + os.environ["MOBILE_DEV_TEST_PUBSUB_EMULATOR"].rsplit(":", 1)[1]
        )
    document["services"]["service"]["ports"] = ["127.0.0.1::8765"]
    config = tmp_path / "compose.yaml"
    config.write_text(yaml.safe_dump(document))
    prefix = [
        "docker",
        "compose",
        "--project-name",
        "mobile-dev-test-" + uuid.uuid4().hex,
        "--env-file",
        str(environment_file),
        "-f",
        str(config),
    ]

    def compose(*arguments):
        return subprocess.run(
            [*prefix, *arguments],
            check=True,
            capture_output=True,
            text=True,
            timeout=45,
            env={
                **os.environ,
                **dict(line.split("=", 1) for line in environment_file.read_text().splitlines()),
            },
        ).stdout.strip()

    db = store.Store(database_url=database_url)

    def receive(job):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with db.read() as connection:
                row = connection.execute(
                    "SELECT published_at FROM dispatch_outbox WHERE job=%s", (job["id"],)
                ).fetchone()
            if row and row["published_at"]:
                return
            time.sleep(0.05)
        raise AssertionError("Packaged coordinator did not publish the durable job")

    try:
        compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "30")
        address = compose("port", "service", "8765")
        with httpx.Client(base_url="http://" + address, timeout=2) as client:
            deadline = time.monotonic() + 20
            while True:
                try:
                    if client.get("/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                assert time.monotonic() < deadline, "Compose coordinator did not start"
                time.sleep(0.1)
            client.post("/login", json={"token": token}).raise_for_status()

            def submit(key):
                response = client.post(
                    "/api/requests", json={"source": key, "request_key": key, "prompt": key}
                )
                response.raise_for_status()
                return response.json()

            receive(submit("first"))
            compose("stop", "service")
            second = db.submit("second", "operator", "second", "work", "diagnostic", "second")
            compose("start", "service")
            receive(second)
            compose("restart", "service")
            # Docker may allocate another host port on restart; production uses
            # stable HTTPS, while this test deliberately reserves no fixed port.
            client.base_url = "http://" + compose("port", "service", "8765")
            # Restarted coordinator retains the same authoritative database.
            deadline = time.monotonic() + 20
            while True:
                try:
                    snapshot = client.get("/api/state")
                    if snapshot.status_code == 200:
                        assert len(snapshot.json()["jobs"]) == 2
                        break
                except httpx.HTTPError:
                    pass
                assert time.monotonic() < deadline, "Compose coordinator did not recover"
                time.sleep(0.1)
            receive(submit("third"))
            duration = float(os.environ.get("MOBILE_DEV_TEST_SUSTAINED_SECONDS", "0"))
            if duration:
                assert duration > 0
                sustained_runtime.run(
                    str(client.base_url).rstrip("/"),
                    token,
                    duration,
                    database_url,
                    compose,
                    tmp_path,
                )
    finally:
        compose("down", "--remove-orphans")
