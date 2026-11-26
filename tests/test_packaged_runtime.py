"""Exercise the actual Cloud Run image command without source mounts or external traffic."""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from test_dispatch_pubsub import emulator as emulator

from mobile_dev import slack_replies, store

LABEL = "dev.bongballe.10xEng.image-test"
PROBE = Path(__file__).with_name("packaged_runtime_probe.py").read_text()


def test_cloud_run_image_default_command_and_persisted_controls(database_url):
    image = os.environ.get("MOBILE_DEV_TEST_DOCKER_IMAGE")
    if not image:
        pytest.skip("Set MOBILE_DEV_TEST_DOCKER_IMAGE to the build-image.sh output")

    def docker(*args, input=None, expect_success=True):
        result = subprocess.run(
            ["docker", *args], input=input, capture_output=True, text=True, timeout=45
        )
        if expect_success:
            assert result.returncode == 0, result.stderr[-4000:] + result.stdout[-1000:]
            return result.stdout.strip()
        assert result.returncode != 0, "Invalid production configuration was accepted"
        return result.stdout + result.stderr

    metadata = json.loads(docker("image", "inspect", image))[0]
    assert (metadata["Os"], metadata["Architecture"]) == ("linux", "amd64"), "Use build-image.sh"
    image = metadata["Id"]
    identity = uuid.uuid4().hex
    name, volume = "mobile-dev-image-" + identity, "mobile-dev-image-data-" + identity
    label = LABEL + "=" + identity
    docker("volume", "create", "--label", label, volume)
    try:
        rejection = docker(
            "run",
            "--rm",
            "--pull=never",
            "--platform=linux/amd64",
            "--network=none",
            "--read-only",
            "--log-driver=none",
            "--label",
            label,
            "--tmpfs",
            "/tmp:rw,exec,size=64m,mode=1777",
            "--env",
            "UV_CACHE_DIR=/tmp/uv-cache",
            "--env",
            "K_SERVICE=image-acceptance",
            image,
            expect_success=False,
        )
        assert "explicit PostgreSQL host and database" in rejection
        docker(
            "run",
            "--rm",
            "--pull=never",
            "--platform=linux/amd64",
            "--network=none",
            "--read-only",
            "--user=0",
            "--log-driver=none",
            "--label",
            label,
            "--volume",
            volume + ":/data",
            "--entrypoint=sh",
            image,
            "-c",
            "chown 10001:10001 /data && chmod 700 /data",
        )
        values = conninfo_to_dict(database_url)
        assert values["host"] in ("localhost", "127.0.0.1", "::1")
        values["host"] = "host.docker.internal"
        args = [
            "run",
            "--detach",
            "--pull=never",
            "--platform=linux/amd64",
            "--network=bridge",
            "--read-only",
            "--log-driver=none",
            "--name",
            name,
            "--label",
            label,
            "--volume",
            volume + ":/data",
            "--tmpfs",
            "/tmp:rw,exec,size=64m,mode=1777",
        ]
        if sys.platform.startswith("linux"):
            args.extend(["--add-host", "host.docker.internal:host-gateway"])
        environment = {
            "MOBILE_DEV_DATABASE_URL": make_conninfo(**values),
            "UV_CACHE_DIR": "/tmp/uv-cache",
            "MOBILE_DEV_UI_TOKEN": "packaged-runtime-synthetic-dashboard-token",
            "MOBILE_DEV_LOCAL_TEST_DRIVER": "0",
            "MOBILE_DEV_SLACK_SIGNING_SECRET_PATH": "/data/slack-signing-secret",
            "MOBILE_DEV_SLACK_TEAM_ID": "T123",
            "MOBILE_DEV_SLACK_APP_ID": "A123",
            "MOBILE_DEV_SLACK_BOT_USER_ID": "U999",
        }
        for key, value in environment.items():
            args.extend(["--env", key + "=" + value])
        docker(*args, image)
        state = json.loads(docker("inspect", name))[0]
        assert state["Image"] == image
        assert not any(mount["Type"] == "bind" for mount in state["Mounts"])
        for stage in ("first", "restart"):
            if stage == "restart":
                docker("restart", "--time=5", name)
            result = json.loads(
                docker(
                    "exec", "-i", name, "uv", "run", "--no-sync", "python", "-", stage, input=PROBE
                )
            )
            assert result["uid"] == 10001 and result["state"] == "cancelled"
    finally:
        for container in docker(
            "ps", "--all", "--quiet", "--filter", "label=" + label
        ).splitlines():
            state = json.loads(docker("inspect", container))[0]
            assert state["Config"]["Labels"][LABEL] == identity
            docker("rm", "--force", container)
        state = json.loads(docker("volume", "inspect", volume))[0]
        assert state["Labels"][LABEL] == identity
        docker("volume", "rm", volume)


def test_packaged_notification_consumer_runs_with_api_and_stops_on_sigterm(database_url):
    image = os.environ.get("MOBILE_DEV_TEST_DOCKER_IMAGE")
    if not image:
        pytest.skip("Set MOBILE_DEV_TEST_DOCKER_IMAGE for coordinator reply acceptance")
    values = conninfo_to_dict(database_url)
    assert values["host"] in ("localhost", "127.0.0.1", "::1")
    values["host"] = "host.docker.internal"
    name = "mobile-dev-reply-" + uuid.uuid4().hex
    environment = {
        "MOBILE_DEV_DATABASE_URL": make_conninfo(**values),
        "MOBILE_DEV_UI_TOKEN": "synthetic-reply-image-token-" + "a" * 20,
        "MOBILE_DEV_PUBLIC_URL": "https://coordinator.example",
        "MOBILE_DEV_SLACK_TEAM_ID": "T123",
        "MOBILE_DEV_SLACK_APP_ID": "A123",
        "MOBILE_DEV_SLACK_BOT_USER_ID": "U999",
        # An unavailable synthetic credential exercises background delivery without HTTP.
        "MOBILE_DEV_SLACK_BOT_TOKEN_PATH": "/missing-synthetic-token",
        # Load the real SDK companion in the shipped image without provider traffic.
        "MOBILE_DEV_GITHUB_APP_ID": "1",
        "MOBILE_DEV_GITHUB_INSTALLATION_ID": "2",
        "MOBILE_DEV_GITHUB_KEY_PATH": "/missing-synthetic-key",
    }

    def docker(*args):
        result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=40)
        assert result.returncode == 0, result.stderr[-2000:]
        return result.stdout.strip()

    arguments = ["run", "--detach", "--pull=never", "--name", name, "--publish", "127.0.0.1::8765"]
    if sys.platform.startswith("linux"):
        arguments += ["--add-host", "host.docker.internal:host-gateway"]
    for key, value in environment.items():
        arguments += ["--env", key + "=" + value]
    try:
        docker(*arguments, image)
        port = docker("port", name, "8765/tcp").rsplit(":", 1)[1]
        origin = "http://127.0.0.1:" + port

        def wait_for(check):
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                try:
                    if check():
                        return
                except httpx.HTTPError:
                    pass
                time.sleep(0.05)
            raise AssertionError(
                "Packaged coordinator did not reach expected state: " + docker("logs", name)[-3000:]
            )

        with httpx.Client(
            base_url=origin,
            headers={"Authorization": "Bearer " + environment["MOBILE_DEV_UI_TOKEN"]},
            timeout=1,
        ) as http:
            wait_for(lambda: http.get("/health").status_code == 200)
            db = store.Store(database_url=database_url)
            job = db.submit(
                "Synthetic",
                "owner",
                "slack:T123:C123:1793521000.000001",
                "Synthetic task",
                "agent",
                "slack:T123:A123:EvImage",
            )
            with db.connect() as connection:
                connection.execute(
                    "INSERT INTO slack_inputs(job,message_ts) VALUES(%s,%s)",
                    (job["id"], "1793521000.000001"),
                )

            def attempted(identity):
                return any(
                    row["job"] == identity and bool(row["error"])
                    for row in slack_replies.status(db)
                )

            wait_for(lambda: attempted(job["id"]))
            assert http.get("/health").status_code == 200
            docker("restart", "--time=10", name)
            port = docker("port", name, "8765/tcp").rsplit(":", 1)[1]
            http.base_url = "http://127.0.0.1:" + port
            wait_for(lambda: http.get("/health").status_code == 200)
            assert attempted(job["id"])
            assert db.snapshot()["jobs"][0]["id"] == job["id"]
            # Advance the synthetic app cooldown instead of waiting a minute in this test.
            with db.connect() as connection:
                connection.execute(
                    "UPDATE slack_delivery_limits SET next_at=0 WHERE scope=%s", ("T123:A123",)
                )
            fresh = db.submit(
                "After restart",
                "owner",
                "slack:T123:C123:1793521000.000002",
                "Synthetic follow-up",
                "agent",
                "slack:T123:A123:EvRestart",
            )
            with db.connect() as connection:
                connection.execute(
                    "INSERT INTO slack_inputs(job,message_ts) VALUES(%s,%s)",
                    (fresh["id"], "1793521000.000002"),
                )
            wait_for(lambda: attempted(fresh["id"]))
            docker("stop", "--time=10", name)
            state = json.loads(docker("inspect", name))[0]["State"]
            assert state["ExitCode"] in (0, 143) and not state["OOMKilled"]
    finally:
        subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=30)
