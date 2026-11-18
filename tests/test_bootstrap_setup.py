"""Configless setup, downloaded host tools and approval boundaries."""

import json
import subprocess
from pathlib import Path

import httpx
import pytest

from mobile_dev import bootstrap, private_files


def defaults():
    return {
        "server": "https://coordinator.example",
        "profile": {
            "render_admission": {"activity_file": None},
        },
    }


def instance(tmp_path):
    value = object.__new__(bootstrap.Bootstrap)
    value.root = tmp_path / "managed"
    value.source = tmp_path / "bundle"
    value.root.mkdir(mode=0o700)
    (value.root / "state").mkdir(mode=0o700)
    value.source.mkdir()
    return value


def test_defaults_reject_credentials_and_invalid_readiness(tmp_path):
    settings = tmp_path / "settings.json"
    for update in ({"worker_token_file": "/secret"}, {"readiness": {"build_command": "sh"}}):
        settings.write_text(json.dumps(defaults() | {"profile": defaults()["profile"] | update}))
        with pytest.raises(RuntimeError):
            bootstrap.load_defaults(settings)


def test_pairing_saves_candidate_before_request_and_resumes_without_second_pair(
    tmp_path, monkeypatch
):
    value = instance(tmp_path)
    (value.source / "bootstrap-defaults.json").write_text(json.dumps(defaults()))
    requests = []
    saved_token = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"setup_api": 1})
        body = json.loads(request.content)
        candidate = private_files.read_private(value.root / "state/worker.token")
        assert body["token"] == candidate
        saved_token.append(candidate)
        requests.append(request.url.path)
        if request.url.path == "/bootstrap/pair":
            # Approval survived an interrupted install even though its display code expired.
            return httpx.Response(200, json={"code": "ABCD-EFGH", "expires": 0})
        return httpx.Response(
            200,
            json={
                "status": "approved",
                "worker": "worker-mac-3",
                "profile": {"max_active_sessions": 2},
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs)
    )
    profile = value.pairing_profile()
    assert profile["worker"] == "worker-mac-3"
    assert profile["server"] == defaults()["server"]
    assert profile["max_active_sessions"] == 2
    assert private_files.read_private(Path(profile["worker_token_file"])) == saved_token[0]
    assert len(set(saved_token)) == 1
    assert value.pairing_profile() == profile
    assert requests == ["/bootstrap/pair", "/bootstrap/pair/status"]
    assert (value.root / "profile.json").stat().st_mode & 0o777 == 0o600


def test_pairing_expiry_preserves_candidate_for_retry(tmp_path, monkeypatch):
    value = instance(tmp_path)
    (value.source / "bootstrap-defaults.json").write_text(json.dumps(defaults()))
    requests = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"setup_api": 1})
        requests.append(json.loads(request.content)["token"])
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"status": "expired"})
        return httpx.Response(200, json={"code": "ABCD-EFGH", "expires": 0})

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs)
    )
    for _ in range(2):
        with pytest.raises(RuntimeError, match="expired"):
            value.pairing_profile()
    assert len(set(requests)) == 1
    assert not (value.root / "profile.json").exists()


@pytest.mark.parametrize("failure", [KeyboardInterrupt, httpx.ConnectError])
def test_cancelled_or_failed_pairing_retries_with_the_same_mac(tmp_path, monkeypatch, failure):
    value = instance(tmp_path)
    (value.source / "bootstrap-defaults.json").write_text(json.dumps(defaults()))
    tokens = []
    interrupted = False

    def respond(request):
        nonlocal interrupted
        if request.method == "GET":
            return httpx.Response(200, json={"setup_api": 1})
        tokens.append(json.loads(request.content)["token"])
        if request.url.path == "/bootstrap/pair":
            return httpx.Response(200, json={"code": "ABCD-EFGH", "expires": 0})
        if not interrupted:
            interrupted = True
            raise failure("Pairing interrupted")
        return httpx.Response(200, json={"status": "approved", "worker": "worker-mac-3"})

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs)
    )
    with pytest.raises(failure):
        value.pairing_profile()
    assert not (value.root / "profile.json").exists()
    assert value.pairing_profile()["worker"] == "worker-mac-3"
    assert len(set(tokens)) == 1


def test_system_tools_installs_missing_tools_and_verifies_them(tmp_path, monkeypatch):
    value = instance(tmp_path)
    value.manifest = {
        "homebrew_installer": {"url": "https://example.com/install", "sha256": "a" * 64}
    }
    installed, commands, downloads = set(), [], []

    def which(name, *, path):
        return "/opt/homebrew/bin/" + name if name in installed else None

    def interactive(command, **kwargs):
        commands.append((command, kwargs))
        if command[0] == "/bin/bash":
            installed.add("brew")
        else:
            installed.add(command[-1])

    def download(url, checksum):
        downloads.append((url, checksum))
        return tmp_path / "verified-installer.sh"

    monkeypatch.setattr(bootstrap.shutil, "which", which)
    value.download, value.interactive = download, interactive
    value.run = lambda command, **kwargs: commands.append((command, kwargs))
    value.system_tools()
    assert downloads == [("https://example.com/install", "a" * 64)]
    assert installed == {"brew", "gh", "ffmpeg"}
    assert [item[0] for item in commands][-1] == ["ffmpeg", "-version"]
    count = len(commands)
    value.system_tools()
    assert len(commands) == count + 2  # Verify existing executables, do not reinstall.
    assert all("DEVELOPER_DIR" not in item[1]["env"] for item in commands)


def test_interactive_commands_do_not_capture_passwords(tmp_path, monkeypatch):
    value = instance(tmp_path)
    value.env = {"PATH": "/usr/bin:/bin"}
    monkeypatch.setattr(bootstrap.sys.stdin, "isatty", lambda: True)
    options = []

    def run(command, **kwargs):
        options.append(kwargs)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(bootstrap.subprocess, "run", run)
    value.interactive(["sudo", "xcodebuild", "-runFirstLaunch"])
    assert "capture_output" not in options[0]
    assert "stdout" not in options[0]
    monkeypatch.setattr(bootstrap.sys.stdin, "isatty", lambda: False)
    with pytest.raises(RuntimeError, match="interactive Terminal"):
        value.interactive(["sudo", "xcodebuild", "-runFirstLaunch"])


@pytest.mark.parametrize(
    "status,payload", [(404, {}), (200, {}), (200, {"setup_api": 2}), (200, {"setup_api": True})]
)
def test_incompatible_coordinator_stops_before_pairing(tmp_path, monkeypatch, status, payload):
    value = instance(tmp_path)
    (value.source / "bootstrap-defaults.json").write_text(json.dumps(defaults()))
    requests = []

    def respond(request):
        requests.append(request.url.path)
        return httpx.Response(status, json=payload)

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs)
    )
    with pytest.raises(RuntimeError, match="Coordinator|coordinator"):
        value.pairing_profile()
    assert requests == ["/bootstrap/capabilities"]
    assert not (value.root / "state/worker.token").exists()


def test_pairing_rate_limit_preserves_candidate_and_reports_retry_delay(tmp_path, monkeypatch):
    value = instance(tmp_path)
    (value.source / "bootstrap-defaults.json").write_text(json.dumps(defaults()))
    candidates = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"setup_api": 1})
        candidate = private_files.read_private(value.root / "state/worker.token")
        assert json.loads(request.content)["token"] == candidate
        candidates.append(candidate)
        return httpx.Response(429, headers={"Retry-After": "25"})

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs)
    )
    for _ in range(2):
        with pytest.raises(RuntimeError, match="wait 25 seconds"):
            value.pairing_profile()
    assert len(set(candidates)) == 1
    assert not (value.root / "profile.json").exists()
