"""Readiness verifies generic native tools without repository commands or required cloud access."""

import base64
import json
import plistlib
import subprocess
import types
import uuid
from pathlib import Path

import pytest

from mobile_dev import private_files, readiness


@pytest.mark.parametrize(
    "value",
    [
        {"build_command": ["build.sh"]},
        {"artifact_uri": "https://example.com/object"},
        {"artifact_uri": "gs://bucket/\0"},
        {"app_path": "/Product.app"},
        {"build_result_file": "/result.json"},
        {"unknown": True},
        [],
    ],
)
def test_rejects_repository_procedures_and_invalid_configuration(value):
    with pytest.raises(RuntimeError):
        readiness.configuration(value)


def test_default_configuration_needs_no_repository_or_cloud_settings():
    assert readiness.configuration(None) == {}
    assert readiness.configuration({}) == {}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path / "managed"
    root.mkdir()
    release = root / "releases/one"
    release.mkdir(parents=True)
    simulator = str(uuid.uuid4()).upper()
    calls, requests, events = [], [], []
    behavior = {
        "build_fails": False,
        "launch_fails": False,
        "native": {"video": True, "touch": True, "keyboard": True, "audio": True},
    }

    def request(path, *, body):
        requests.append((path, body))
        return {"data": base64.b64encode(b"x").decode(), "total": 5, "generation": "123"}

    def run(argv, **kwargs):
        argv = list(map(str, argv))
        calls.append((argv, kwargs))
        if argv[:3] == ["xcrun", "simctl", "create"]:
            return simulator
        if argv[:3] == ["xcrun", "simctl", "launch"]:
            return "" if behavior["launch_fails"] else argv[-1] + ": 123"
        if argv[:3] == ["xcrun", "simctl", "get_app_container"]:
            return str(root / "container")
        return ""

    def fixture_build(*args):
        if behavior["build_fails"]:
            raise RuntimeError("Fixture build failed")
        return root / "Fixture.app"

    bootstrap = types.SimpleNamespace(
        root=root,
        release=release,
        profile={"worker": "test-mac", "device_type": "phone", "runtime": "runtime"},
        env={"HOME": str(tmp_path), "PATH": "/usr/bin", "GH_TOKEN": "must-not-propagate"},
        client=types.SimpleNamespace(request=request),
        run=run,
        progress=lambda stage, *, detail: events.append((stage, detail)),
    )
    monkeypatch.setattr(readiness, "build_fixture", fixture_build)
    monkeypatch.setattr(readiness, "managed_native", lambda *args: behavior["native"])
    cleanup = []
    monkeypatch.setattr(readiness.subprocess, "run", lambda argv, **kwargs: cleanup.append(argv))
    return bootstrap, behavior, calls, requests, events, cleanup, simulator


def test_default_readiness_is_native_only_with_no_repository_or_cloud_access(setup):
    bootstrap, _, calls, requests, events, cleanup, simulator = setup
    report = readiness.verify(bootstrap)
    assert report == dict.fromkeys(("build", "launch", "video", "touch", "keyboard", "audio"), True)
    assert requests == []
    assert not (bootstrap.root / "repository").exists()
    assert all(argv[:2] == ["xcrun", "simctl"] for argv, _ in calls)
    launches = [argv for argv, _ in calls if argv[:3] == ["xcrun", "simctl", "launch"]]
    assert launches == [["xcrun", "simctl", "launch", simulator, readiness.FIXTURE_BUNDLE]]
    assert [stage for stage, _ in events] == ["build", "launch", "native"]
    assert cleanup == [
        ["xcrun", "simctl", "shutdown", simulator],
        ["xcrun", "simctl", "delete", simulator],
    ]
    assert (
        json.loads(private_files.read_private(bootstrap.root / "state/readiness/verified.json"))
        == report
    )


def test_cloud_read_is_optional_and_only_uses_explicit_administrator_configuration(setup):
    bootstrap, _, _, requests, events, _, _ = setup
    uri = "gs://artifacts/bootstrap/check.bin"
    bootstrap.profile["readiness"] = {"artifact_uri": uri}
    report = readiness.verify(bootstrap)
    assert report["artifact"] is True
    assert requests == [
        (
            "/worker/cloud/bootstrap-object",
            {
                "worker": "test-mac",
                "uri": uri,
                "offset": 0,
                "length": 1,
                "generation": None,
            },
        )
    ]
    assert events[0][0] == "artifact"


@pytest.mark.parametrize("failed", ["video", "touch", "keyboard", "audio"])
def test_any_missing_native_effect_fails_readiness_and_cleans_only_own_simulator(setup, failed):
    bootstrap, behavior, _, _, _, cleanup, simulator = setup
    behavior["native"][failed] = False
    stale = bootstrap.root / "state/readiness/verified.json"
    stale.parent.mkdir(parents=True, mode=0o700)
    stale.write_text('{"ok":true}')
    with pytest.raises(RuntimeError, match=failed):
        readiness.verify(bootstrap)
    assert not stale.exists()
    assert all(command[-1] == simulator for command in cleanup)


def test_fixture_build_failure_never_launches_or_reports_verified(setup):
    bootstrap, behavior, calls, _, _, cleanup, _ = setup
    behavior["build_fails"] = True
    with pytest.raises(RuntimeError, match="Fixture build failed"):
        readiness.verify(bootstrap)
    assert not any(argv[:3] == ["xcrun", "simctl", "install"] for argv, _ in calls)
    assert len(cleanup) == 2


def test_fixture_launch_must_be_confirmed_before_native_tests(setup):
    bootstrap, behavior, calls, _, _, cleanup, _ = setup
    behavior["launch_fails"] = True
    with pytest.raises(RuntimeError, match="launch was not confirmed"):
        readiness.verify(bootstrap)
    assert not any(argv[:3] == ["xcrun", "simctl", "get_app_container"] for argv, _ in calls)
    assert len(cleanup) == 2


def launchd_boundary(monkeypatch):
    state = {"loaded": None, "calls": []}

    def run(argv, **kwargs):
        argv = list(map(str, argv))
        state["calls"].append(argv)
        if argv[:2] == ["launchctl", "print"]:
            if state["loaded"] is None:
                return subprocess.CompletedProcess(argv, 113, stdout="", stderr="No service")
            path, record = state["loaded"]
            arguments = record["ProgramArguments"]
            output = (
                "path = "
                + str(path)
                + "\nprogram = "
                + arguments[0]
                + "\narguments = {\n"
                + "\n".join(arguments)
                + "\n}\n"
            )
            return subprocess.CompletedProcess(argv, 0, stdout=output, stderr="")
        if argv[:2] == ["launchctl", "bootout"]:
            state["loaded"] = None
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(readiness.subprocess, "run", run)
    return state


def native_bootstrap(tmp_path):
    directory = tmp_path / "state/readiness"
    directory.mkdir(parents=True, mode=0o700)
    bootstrap = types.SimpleNamespace(
        root=tmp_path,
        release=tmp_path / "releases/current",
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin",
            "DEVELOPER_DIR": "/Xcode/Developer",
            "GH_TOKEN": "secret",
        },
    )
    return bootstrap, directory


def native_attempt(bootstrap, directory):
    return readiness.managed_native(
        bootstrap, str(uuid.uuid4()).upper(), "10XEng Setup test", "/container", directory
    )


def test_managed_native_uses_worker_executable_gui_session_and_no_credentials(
    tmp_path, monkeypatch
):
    bootstrap, directory = native_bootstrap(tmp_path)
    result = directory / "native-result.json"
    result.write_text('{"ok":true,"stale":true}')
    state = launchd_boundary(monkeypatch)
    launches = []

    def run(argv, **kwargs):
        assert state["loaded"] is None
        assert not result.exists()
        path = Path(argv[-1])
        record = plistlib.loads(path.read_bytes())
        launches.append(record)
        state["loaded"] = (path, record)
        private_files.save_private(result, json.dumps({"ok": True, "audio": True}))
        return ""

    bootstrap.run = run
    assert native_attempt(bootstrap, directory)["audio"]
    launch = launches[0]
    assert launch["ProgramArguments"][:3] == [
        str(bootstrap.release / ".venv/bin/python"),
        "-m",
        "mobile_dev.readiness",
    ]
    assert launch["LimitLoadToSessionType"] == "Aqua"
    assert "GH_TOKEN" not in launch["EnvironmentVariables"]
    assert sum(command[:2] == ["launchctl", "bootout"] for command in state["calls"]) == 1
    assert state["loaded"] is None


def test_managed_native_failure_is_not_ready(tmp_path, monkeypatch):
    bootstrap, directory = native_bootstrap(tmp_path)
    state = launchd_boundary(monkeypatch)

    def run(argv, **kwargs):
        path = Path(argv[-1])
        state["loaded"] = (path, plistlib.loads(path.read_bytes()))
        private_files.save_private(
            directory / "native-result.json", '{"ok":false,"error":"No audio signal"}'
        )

    bootstrap.run = run
    with pytest.raises(RuntimeError, match="No audio signal"):
        native_attempt(bootstrap, directory)
    assert state["loaded"] is None


def test_interrupted_bootstrap_is_retired_even_when_load_acknowledgement_was_lost(
    tmp_path, monkeypatch
):
    bootstrap, directory = native_bootstrap(tmp_path)
    state = launchd_boundary(monkeypatch)

    def interrupted(argv, **kwargs):
        path = Path(argv[-1])
        state["loaded"] = (path, plistlib.loads(path.read_bytes()))
        raise KeyboardInterrupt()

    bootstrap.run = interrupted
    with pytest.raises(KeyboardInterrupt):
        native_attempt(bootstrap, directory)
    assert state["loaded"] is None
    assert any(command[:2] == ["launchctl", "bootout"] for command in state["calls"])


def test_retry_retires_stale_owned_probe_before_overwriting_its_result_or_plist(
    tmp_path, monkeypatch
):
    bootstrap, directory = native_bootstrap(tmp_path)
    state = launchd_boundary(monkeypatch)
    old = {}

    def interrupted(argv, **kwargs):
        path = Path(argv[-1])
        old["record"] = plistlib.loads(path.read_bytes())
        old["path"] = path
        # Simulate SIGKILL: the next process starts with launchd's job still registered.
        raise KeyboardInterrupt()

    bootstrap.run = interrupted
    with pytest.raises(KeyboardInterrupt):
        native_attempt(bootstrap, directory)
    state["loaded"] = (old["path"], old["record"])
    result = directory / "native-result.json"
    private_files.save_private(result, '{"ok":false,"error":"Old probe"}')
    old_plist = old["path"].read_bytes()
    observed = []
    original_run = readiness.subprocess.run

    def observe(argv, **kwargs):
        if argv[:2] == ["launchctl", "bootout"] and state["loaded"] is not None:
            observed.append((old["path"].read_bytes(), result.read_text()))
        return original_run(argv, **kwargs)

    monkeypatch.setattr(readiness.subprocess, "run", observe)

    def complete(argv, **kwargs):
        assert state["loaded"] is None
        assert not result.exists()
        path = Path(argv[-1])
        state["loaded"] = (path, plistlib.loads(path.read_bytes()))
        private_files.save_private(result, '{"ok":true}')

    bootstrap.run = complete
    assert native_attempt(bootstrap, directory)["ok"]
    assert observed[0] == (old_plist, '{"ok":false,"error":"Old probe"}\n')
    old_simulator = old["record"]["ProgramArguments"][7]
    assert ["xcrun", "simctl", "delete", old_simulator] in state["calls"]


def test_unrelated_launchagent_collision_is_never_stopped_or_overwritten(tmp_path, monkeypatch):
    bootstrap, directory = native_bootstrap(tmp_path)
    state = launchd_boundary(monkeypatch)
    path = directory / "native-check.plist"
    record = {"ProgramArguments": ["/some/other/python", "-m", "unrelated"]}
    private_files.save_private(path, plistlib.dumps(record).decode())
    original = path.read_bytes()
    result = directory / "native-result.json"
    private_files.save_private(result, '{"unrelated":true}')
    state["loaded"] = (path, record)
    bootstrap.run = lambda *args, **kwargs: pytest.fail("must not start another probe")
    with pytest.raises(RuntimeError, match="another installation"):
        native_attempt(bootstrap, directory)
    assert path.read_bytes() == original
    assert json.loads(result.read_text()) == {"unrelated": True}
    assert not any(command[:2] == ["launchctl", "bootout"] for command in state["calls"])


def test_stale_probe_that_cannot_stop_preserves_state_and_blocks_retry(tmp_path, monkeypatch):
    bootstrap, directory = native_bootstrap(tmp_path)
    state = launchd_boundary(monkeypatch)
    saved = {}

    def first_launch(argv, **kwargs):
        path = Path(argv[-1])
        record = plistlib.loads(path.read_bytes())
        saved.update(path=path, record=record)
        state["loaded"] = (path, record)
        private_files.save_private(directory / "native-result.json", '{"ok":true}')

    bootstrap.run = first_launch
    native_attempt(bootstrap, directory)
    state["loaded"] = (saved["path"], saved["record"])
    original = saved["path"].read_bytes()
    original_run = readiness.subprocess.run

    def cannot_stop(argv, **kwargs):
        if argv[:2] == ["launchctl", "bootout"]:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Still running")
        return original_run(argv, **kwargs)

    monkeypatch.setattr(readiness.subprocess, "run", cannot_stop)
    times = iter([0, 31])
    monkeypatch.setattr(readiness.time, "monotonic", lambda: next(times))
    bootstrap.run = lambda *args, **kwargs: pytest.fail("must not launch while old probe exists")
    with pytest.raises(RuntimeError, match="still stopping"):
        native_attempt(bootstrap, directory)
    assert saved["path"].read_bytes() == original
    assert json.loads((directory / "native-result.json").read_text()) == {"ok": True}


def test_native_launch_failure_writes_private_actionable_result(tmp_path, monkeypatch):
    args = types.SimpleNamespace(release=tmp_path, result=tmp_path / "result.json")

    def failed(*args, **kwargs):
        raise subprocess.CalledProcessError(1, ["xcodebuild"])

    monkeypatch.setattr(readiness.subprocess, "run", failed)
    with pytest.raises(subprocess.CalledProcessError):
        readiness.native_check(args)
    result = json.loads(private_files.read_private(args.result))
    assert result["ok"] is False
    assert "xcodebuild" in result["error"]
