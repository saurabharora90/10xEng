"""Real repository fetches use worker-only artifact transport before agent execution."""

import asyncio
import base64
import io
import json
import subprocess
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from execution_support import begin_execution
from test_worker import make_worker

from mobile_dev import agent_response, repository_setup

PIN = "a" * 64
SCRIPT = "mobile-app/scripts/fetch_framework.sh"
PIN_FILE = "mobile-app/libs/ExampleFramework/.framework.version"


@pytest.fixture
def artifact_server():
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as stream:
        for name, content in {".version": PIN.encode(), "Info.plist": b"test framework"}.items():
            info = tarfile.TarInfo("ExampleFramework.xcframework/" + name)
            info.size = len(content)
            stream.addfile(info, io.BytesIO(content))
    state = {"requests": [], "denied": False}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append(body)
            assert self.path == "/worker/cloud/bootstrap-object"
            assert self.headers["Authorization"].startswith("Bearer mdw_")
            if state["denied"]:
                self.send_response(403)
                self.end_headers()
                return
            assert body["uri"].endswith(f"/ExampleFramework/{PIN}.tar.gz")
            data = archive.getvalue()
            offset, length = body["offset"], body["length"]
            result = json.dumps(
                {
                    "data": base64.b64encode(data[offset : offset + length]).decode(),
                    "total": len(data),
                    "generation": "1",
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def configure(instance, server, cache):
    instance.args.server = server
    instance.repository_inputs = [SCRIPT, PIN_FILE]
    instance.repository_environment = {"EXAMPLE_FRAMEWORK_CACHE_DIR": str(cache)}
    helper = instance.repo / SCRIPT
    helper.parent.mkdir(parents=True)
    # This synthetic repository owns its preparation command. Exercise the real
    # worker/transport boundary without importing a target application's helper.
    helper.write_text("""#!/bin/sh
set -eu
pin="$(cat mobile-app/libs/ExampleFramework/.framework.version)"
target=mobile-app/libs/ExampleFramework/ExampleFramework.xcframework
if [ -f "$target/.version" ] && [ "$(cat "$target/.version")" = "$pin" ]; then exit 0; fi
mkdir -p "$EXAMPLE_FRAMEWORK_CACHE_DIR" "$target"
archive="$EXAMPLE_FRAMEWORK_CACHE_DIR/$pin.tar.gz"
if [ ! -f "$archive" ]; then
  gcloud storage cp "gs://example-artifacts/ExampleFramework/$pin.tar.gz" "$archive"
fi
tar -xzf "$archive" --strip-components=1 -C "$target"
test "$(cat "$target/.version")" = "$pin"
""")
    helper.chmod(0o755)
    pin = instance.repo / PIN_FILE
    pin.parent.mkdir(parents=True)
    pin.write_text(PIN + "\n")
    (instance.repo / ".gitignore").write_text("ExampleFramework.xcframework/\n")
    subprocess.run(["git", "-C", instance.repo, "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            instance.repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "repository setup",
        ],
        check=True,
        capture_output=True,
    )


def test_preparation_populates_real_worktrees_and_reuses_normal_cache(tmp_path, artifact_server):
    server, state = artifact_server

    async def run():
        instance = make_worker(tmp_path)
        configure(instance, server, tmp_path / "cache")
        try:
            first = await instance.prepare("a" * 32)
            (first / "unfinished.txt").write_text("preserve edits")
            before = await instance.command(["git", "status", "--porcelain"], cwd=first)
            await instance.prepare_repository(first)
            framework = "mobile-app/libs/ExampleFramework/ExampleFramework.xcframework"
            assert (first / framework / ".version").read_text() == PIN
            assert await instance.command(["git", "status", "--porcelain"], cwd=first) == before
            assert len(state["requests"]) == 1
            state["denied"] = True
            second = await instance.prepare("b" * 32)
            await instance.prepare_repository(second)
            assert (second / framework / "Info.plist").read_bytes() == b"test framework"
            assert len(state["requests"]) == 1
            assert "mobile-dev-preparation-" not in await instance.command(
                ["sh", "-c", 'printf "%s" "$PATH"'], cwd=first
            )
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


@pytest.mark.parametrize("denied", [False, True])
def test_task_prepares_dependencies_before_simulator_and_agent(tmp_path, artifact_server, denied):
    server, state = artifact_server
    state["denied"] = denied

    async def run():
        instance = make_worker(tmp_path)
        configure(instance, server, tmp_path / "cache")
        instance.args.job_timeout = 60
        visited, finished = [], []

        async def coordinator(request):
            if request.url.path.endswith("/publish-check"):
                return httpx.Response(200, json={"pr": None})
            if request.url.path.endswith("/reconcile"):
                return httpx.Response(200, json={"state": "running"})
            if request.url.path.endswith("/finish"):
                finished.append(json.loads(request.content))
            return httpx.Response(200, json={"desired": [], "cancel": False})

        async def simulator(_session):
            visited.append("simulator")

        async def agent(source, _session, _prompt):
            assert (
                source / "mobile-app/libs/ExampleFramework/ExampleFramework.xcframework/.version"
            ).is_file()
            visited.append("agent")
            return agent_response.AgentResponse(
                response="Agent finished", summary="Finished", outcome="completed"
            )

        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url=server, transport=httpx.MockTransport(coordinator)
        )
        instance.ensure_simulator = simulator
        instance.agent = agent
        try:
            job = {
                "id": "b" * 32,
                "session": "a" * 32,
                "kind": "agent",
                "prompt": "Fix",
                "lease": "test",
                "repository": instance.repository_config.repository,
                "branch": instance.repository_config.branch("a" * 32),
            }
            begin_execution(instance, job)
            await instance.execute(job)
            assert len(finished) == 1
            assert finished[0]["state"] == ("failed" if denied else "succeeded")
            assert visited == ([] if denied else ["simulator", "agent"])
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_preparation_adapter_is_scoped_and_rejects_other_gcloud_commands(tmp_path):
    environment = {"PATH": "/usr/bin:/bin"}
    with repository_setup.artifact_environment(environment) as prepared:
        adapter = Path(prepared["PATH"].split(":")[0]) / "gcloud"
        assert adapter.exists()
        result = subprocess.run([adapter, "auth", "print-access-token"], env=prepared)
        assert result.returncode == 2
    assert not adapter.exists()
    assert environment == {"PATH": "/usr/bin:/bin"}
