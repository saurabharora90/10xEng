"""Installer lifecycle with real files/coordinator; OS and download boundaries are simulated."""

import contextlib
import hashlib
import io
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
from pathlib import Path

import device_test_support
import httpx
import pytest
import render_support
from fastapi.testclient import TestClient
from job_support import start_job

from mobile_dev import (
    bootstrap,
    dispatch,
    installed_worker,
    private_files,
    repository_config,
    server,
    worker_instances,
)


def profile_file(directory, root):
    private_files.save_private(
        directory / "worker.token", device_test_support.token("mac-test"), replace=True
    )
    profile = {
        "worker": "mac-test",
        "server": "https://coordinator.example",
        "worker_token_file": str(directory / "worker.token"),
        "render_admission": render_support.settings(),
        "developer_dir": "{root}/Applications/Xcode.app/Contents/Developer",
        "xcode_version": "26.6",
        "runtime": "com.apple.CoreSimulator.SimRuntime.iOS-26-5",
        "simulator_version": "26.5",
        "device_type": "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro",
        "repository_setup": [
            "mobile-app/scripts/fetch_framework.sh",
            "mobile-app/libs/ExampleFramework/.framework.version",
        ],
        "repository_environment": {"EXAMPLE_FRAMEWORK_CACHE_DIR": str(root / "shared-cache")},
    }
    path = directory / "profile.json"
    path.write_text(json.dumps(profile))
    return path


def tar_bytes(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(data), 0o755
            archive.addfile(entry, io.BytesIO(data))
    return stream.getvalue()


def test_invalid_profiles_and_ambient_credentials_are_rejected(tmp_path, monkeypatch):
    root = tmp_path / "install"
    path = profile_file(tmp_path, root)
    profile = bootstrap.load_profile(path, root)
    for update in (
        {"token": "must-not-be-in-config"},
        {"worker": "../bad"},
        {"source_ref": "--help"},
        {"source_ref": "origin/feature-branch"},
        {"source_ref": "a" * 40},
        {"device_type": None},
        {"job_timeout": True},
        {"skills_directory": False},
        {"skills_directory": "relative/path"},
        {"skills_directory": ""},
        {"required_skills": "xcodebuildmcp-cli"},
        {"required_skills": ["../escape"]},
        {"required_skills": ["mobile-tools", "mobile-tools"]},
    ):
        path.write_text(json.dumps(profile | update))
        with pytest.raises((RuntimeError, ValueError)):
            bootstrap.load_profile(path, root)
    first = bootstrap.release_id(bootstrap.SOURCE, profile)
    assert bootstrap.release_id(bootstrap.SOURCE, profile | {"max_active_sessions": 2}) != first
    manifest = json.loads((bootstrap.SOURCE / "bootstrap-manifest.json").read_text())
    manifest["architecture"] = "arm64"
    monkeypatch.setenv("GH_TOKEN", "ambient-secret")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/personal/google.json")
    env = bootstrap.runtime_environment(
        root, root / "releases/example", profile, root / "uv", manifest
    )
    assert "ambient-secret" not in env.values()
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env


@pytest.fixture
def installer(tmp_path, monkeypatch):
    root, bundle, home = tmp_path / "install", tmp_path / "bundle", tmp_path / "home"
    root.mkdir(mode=0o700)
    private_files.save_private(root / ".10xeng-bootstrap", "10xeng-bootstrap-v1")
    bundle.mkdir()
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    profile = bootstrap.load_profile(profile_file(tmp_path, root), root)
    key = Path(profile["worker_token_file"])
    skill = Path(profile["build_and_audit_skill"])
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: build-and-audit\ndescription: Audit changes\n---\nProcedure\n")
    manifest = json.loads((bootstrap.SOURCE / "bootstrap-manifest.json").read_text())
    downloads = {}
    for name, files in (
        ("node", {"node/bin/node": b"node", "node/bin/npm": b"npm"}),
        ("gcloud", {"google-cloud-sdk/bin/gcloud": b"gcloud"}),
    ):
        data = tar_bytes(files)
        for target in manifest[name]["targets"].values():
            target["sha256"] = hashlib.sha256(data).hexdigest()
            downloads[target["asset"]] = data
    axe = tar_bytes({"axe": b"axe"})
    manifest["axe"]["sha256"] = hashlib.sha256(axe).hexdigest()
    downloads[manifest["axe"]["url"].rsplit("/", 1)[1]] = axe
    for name in bootstrap.PACKAGE_PATHS:
        target = bundle / name
        if name == "mobile_dev":
            target.mkdir()
            (target / "worker.py").write_text("first release")
            (target / "job_logs.py").write_text("# cleanup module fixture\n")
            (target / "runtime_logs.py").write_text("# bounded runtime log fixture\n")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("{}")
    for path in bootstrap.BUNDLED_SKILLS:
        (bundle / path).write_bytes((bootstrap.SOURCE / path).read_bytes())
    (bundle / "bootstrap-manifest.json").write_text(json.dumps(manifest))
    developer = Path(profile["developer_dir"])
    developer.mkdir(parents=True)
    (developer.parent / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "com.apple.dt.Xcode",
                "CFBundleShortVersionString": "26.6",
                "LSMinimumSystemVersion": "26.5.0",
            }
        )
    )
    monkeypatch.setattr(bootstrap.platform, "mac_ver", lambda: ("26.5.1", (), ""))

    class Pool:
        @property
        def failure(self):
            state["dispatch_checks"] += 1
            if state.get("dispatch_unavailable"):
                return "Dispatch is unavailable"
            return ""

        def start(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(dispatch.Dispatch, "from_env", lambda db: Pool())
    app = server.create_app("a" * 32)
    state = {
        "loaded": False,
        "dispatch_checks": 0,
        "fail_npm": False,
        "calls": [],
        "clock": time.time(),
        "runtime_available": True,
        "metal_available": True,
    }
    monkeypatch.setattr(time, "time", lambda: state["clock"])
    monkeypatch.setattr(worker_instances, "now", lambda connection: state["clock"])
    monkeypatch.setattr(
        time, "sleep", lambda seconds: state.update(clock=state["clock"] + max(16, seconds))
    )

    def process(argv, **options):
        argv = list(map(str, argv))
        state["calls"].append((argv, options))
        name = Path(argv[0]).name
        stdout, stderr, code = "", "", 0
        if name == "sysctl":
            stdout = "1"
        elif name == "xcode-select":
            stdout = profile["developer_dir"]
        elif name == "launchctl":
            if ".log-retention" in argv[-1]:
                if argv[1] == "print":
                    code = 0 if state.get("cleanup_loaded") else 113
                    stdout = "program = " + str(root / "current/.venv/bin/python")
                elif argv[1] == "bootout":
                    state["cleanup_loaded"] = False
                elif argv[1] == "bootstrap":
                    state["cleanup_loaded"] = True
                return subprocess.CompletedProcess(argv, code, stdout, stderr)
            if argv[1] == "print":
                code = 0 if state["loaded"] else 113
                stdout = "program = " + str(root / "current/.venv/bin/python")
            elif argv[1] == "bootout":
                state["loaded"] = False
                state["running_release"] = None
            elif argv[1] == "bootstrap":
                state["loaded"] = True
                state["running_release"] = (root / "current").resolve().name
                state["fail_status"] = state.pop("fail_startup", False)
                identity_path = root / "state/identity.json"
                identity = json.loads(identity_path.read_text()) if identity_path.exists() else {}
                identity.update(
                    installation=identity.get("installation", "a" * 32), run=uuid.uuid4().hex
                )
                identity_path.write_text(json.dumps(identity))
                identity_path.chmod(0o600)
                worker_instances.acquire(
                    app.state.store, "mac-test", identity["installation"], identity["run"]
                )
                start_job(app.state.store, "mac-test", "fixture-host")
        elif name == "xip":
            app_contents = Path(options["cwd"]) / "Xcode.app/Contents"
            (app_contents / "Developer").mkdir(parents=True)
            (app_contents / "Info.plist").write_bytes(
                plistlib.dumps(
                    {
                        "CFBundleIdentifier": "com.apple.dt.Xcode",
                        "LSMinimumSystemVersion": "26.5.0",
                    }
                )
            )
        elif name == "xcodebuild":
            if argv[1] == "-version":
                stdout = "Xcode 26.6\nBuild version test"
            elif argv[1] == "-downloadPlatform":
                state["runtime_available"] = True
            elif argv[1] == "-downloadComponent":
                state["metal_available"] = True
        elif name == "xcrun":
            if "match" in argv:
                stdout = json.dumps(
                    {
                        "iphoneos26.5": {
                            "platform": "com.apple.platform.iphoneos",
                            "sdkVersion": "26.5",
                        }
                    }
                )
            elif "devicetypes" in argv:
                stdout = json.dumps(
                    {
                        "devicetypes": [
                            {
                                "identifier": profile["device_type"],
                                "productFamily": "iPhone",
                                "minRuntimeVersion": 26 << 16,
                                "maxRuntimeVersion": 4294967295,
                            },
                            {
                                "identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-Future",
                                "productFamily": "iPhone",
                                "minRuntimeVersion": 27 << 16,
                                "maxRuntimeVersion": 4294967295,
                            },
                        ]
                    }
                )
            elif "runtimes" in argv:
                stdout = json.dumps(
                    {
                        "runtimes": [
                            {
                                "identifier": profile["runtime"],
                                "isAvailable": state["runtime_available"],
                            }
                        ]
                    }
                )
            elif state["metal_available"]:
                stdout = "Metal test"
            else:
                code, stderr = 1, "Metal toolchain is missing"
        elif name == "codesign":
            stderr = "TeamIdentifier=59GAB85EFG"
        elif name == "spctl":
            pass
        elif name == "gh":
            stdout = "gh version (installed developer CLI)"
        elif name == "node":
            stdout = "v24.14.0"
        elif name == "bash" and Path(argv[1]).name == "build-audio.sh":
            binary = Path(argv[1]).parent / ".build/audio-capture"
            binary.parent.mkdir(exist_ok=True)
            binary.touch()
            (binary.parent / "permission-check.dylib").touch()
        elif name == "audio-capture" and argv[1:] == ["--version"]:
            stdout = "10xeng-audio 1"
        elif name == "uv":
            release = Path(argv[argv.index("--project") + 1])
            (release / ".venv/bin").mkdir(parents=True, exist_ok=True)
            (release / ".venv/bin/python").touch()
        elif name == "npm":
            prefix = Path(argv[argv.index("--prefix") + 1])
            if (prefix / "node_modules").exists():
                shutil.rmtree(prefix / "node_modules")
            if state["fail_npm"]:
                code, stderr = 1, "simulated package failure"
            elif prefix.name == "native":
                addon = prefix / "node_modules/serve-sim/dist/native/serve-sim-native.node"
                addon.parent.mkdir(parents=True)
                addon.touch()
        elif name == "ffmpeg":
            stdout = "ffmpeg version test"
        elif name in ("claude", "xcodebuildmcp", "axe"):
            stdout = manifest[name]["version"] if name == "axe" else manifest[name]
        elif name == "gcloud":
            stdout = json.dumps({"Google Cloud SDK": manifest["gcloud"]["version"]})
        elif name == "python" and argv[-1] == "--version":
            stdout = "Python " + manifest["python"]
        elif name == "python" and "mobile_dev.git_access" in argv:
            assert "MOBILE_DEV_WORKER_TOKEN" not in options["env"]
            assert options["env"]["MOBILE_DEV_WORKER_TOKEN_FILE"] == str(key)
            assert "GOOGLE_APPLICATION_CREDENTIALS" not in options["env"]
            assert "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE" not in options["env"]
            assert "MOBILE_DEV_UI_TOKEN" not in options["env"]
            assert argv[argv.index("--repo") + 1] == str(
                repository_config.load().checkout_path(root)
            )
            directory = repository_config.load().checkout_path(root) / "mobile-app/scripts"
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "fetch_framework.sh").touch()
        elif name == "git":
            if "rev-parse" in argv:
                assert argv[-1] == profile["source_ref"] + "^{commit}"
                stdout = "a" * 40
            elif argv[3] == "ls-tree":
                assert argv[-1].startswith(":(literal)mobile-app/")
                mode = "100755" if argv[-1].endswith(".sh") else "100644"
                size = len(b"#!/bin/bash\nexit 0\n")
                stdout = f"{mode} blob {'b' * 40} {size}\tinput\0"
            elif argv[3] == "cat-file":
                assert argv[-1] == "b" * 40
                stdout = b"#!/bin/bash\nexit 0\n"
            else:
                raise AssertionError(argv)
        else:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    monkeypatch.setattr(subprocess, "run", process)

    original_client = bootstrap.CoordinatorClient
    with TestClient(app) as client:

        def route(request):
            return client.request(
                request.method,
                request.url.path,
                params=request.url.params,
                headers=dict(request.headers),
                content=request.content,
            )

        monkeypatch.setattr(
            bootstrap,
            "CoordinatorClient",
            lambda url, **kwargs: original_client(
                url, transport=httpx.MockTransport(route), **kwargs
            ),
        )
        original_enroll = bootstrap.device_enrollment.enroll
        monkeypatch.setattr(
            bootstrap.device_enrollment,
            "enroll",
            lambda *args, **kwargs: original_enroll(
                *args, **(kwargs | {"transport": httpx.MockTransport(route)})
            ),
        )

        @contextlib.contextmanager
        def stream(method, url, **_options):
            data = downloads[url.rsplit("/", 1)[1]]
            with httpx.Client(
                transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data))
            ) as download:
                with download.stream(method, url) as response:
                    yield response

        monkeypatch.setattr(httpx, "stream", stream)
        client.post(
            "/api/workers/register",
            json={"worker": "mac-test"},
            headers={"Authorization": "Bearer " + "a" * 32},
        ).raise_for_status()
        device_test_support.enroll(app.state.store, "mac-test")
        instance = bootstrap.Bootstrap(root, root / "uv", source=bundle)
        yield instance, profile, state, bundle, client


def test_device_bootstrap_preserves_sessions_and_leaves_global_login_unchanged(installer):
    instance, profile, state, bundle, client = installer
    first = instance.install(profile)
    assert state["loaded"]
    assert not (instance.root / "credentials/worker.token").exists()
    assert instance.env["CLOUDSDK_CONFIG"] == str(instance.root / "state/gcloud")
    assert instance.env["MOBILE_DEV_WORKER_TOKEN_FILE"] == profile["worker_token_file"]
    assert not any("activate-service-account" in args for args, _ in state["calls"])
    retained = instance.root / "state/retained-session"
    retained.mkdir()
    (retained / "metadata.json").write_text('{"simulator":"preserved","claude":"preserved"}')
    second = instance.install(profile)
    assert second["release"] == first["release"]
    hook_calls = [
        args
        for args, _ in state["calls"]
        if args[3:] == ["config", "--local", "core.hooksPath", ".githooks"]
    ]
    assert not hook_calls
    assert (
        retained / "metadata.json"
    ).read_text() == '{"simulator":"preserved","claude":"preserved"}'
    assert instance.worker_status()["draining"]


def test_explicit_install_saves_media_configuration_for_subsequent_setup(installer, monkeypatch):
    instance, profile, _state, _bundle, _client = installer
    media = instance.root / "test-media"
    media.mkdir()
    (media / "approved.mp4").write_bytes(b"approved fixture placeholder")
    profile["repository_environment"]["TEST_MEDIA_DIR"] = str(media)
    instance.install(profile)
    saved = instance.root / "profile.json"
    assert saved.stat().st_mode & 0o777 == 0o600
    # The HTTP compatibility check is independent of the saved-profile round trip.
    monkeypatch.setattr(bootstrap.setup_protocol, "check", lambda client: None)
    next_profile = instance.pairing_profile()
    assert next_profile["repository_environment"] == profile["repository_environment"]
    instance.install(next_profile)
    assert instance.env["TEST_MEDIA_DIR"] == str(media)
    assert json.loads(saved.read_text())["repository_environment"]["TEST_MEDIA_DIR"] == str(media)


def test_failed_install_preserves_saved_repository_configuration(installer):
    instance, profile, state, bundle, _client = installer
    profile["repository_environment"]["TEST_MEDIA_DIR"] = str(instance.root / "test-media")
    instance.install(profile)
    saved = instance.root / "profile.json"
    before = saved.read_bytes()
    changed = json.loads(before)
    changed["repository_environment"]["TEST_MEDIA_DIR"] = str(instance.root / "replacement-media")
    (bundle / "mobile_dev/worker.py").write_text("broken candidate")
    state["fail_npm"] = True
    with pytest.raises(RuntimeError, match="simulated package failure"):
        instance.install(changed)
    assert saved.read_bytes() == before


def test_missing_audio_helper_requires_repair_without_losing_state(installer):
    instance, profile, _state, _bundle, _client = installer
    first = instance.install(profile)
    retained = instance.root / "state/unfinished.txt"
    retained.write_text("keep unfinished session")
    (instance.root / "current/native/.build/audio-capture").unlink()
    with pytest.raises(RuntimeError, match="Native audio capture is missing"):
        instance.install(profile)
    assert retained.read_text() == "keep unfinished session"
    repaired = instance.install(profile, repair=True)
    assert repaired["release"] != first["release"]
    assert (instance.root / "current/native/.build/audio-capture").is_file()
    assert retained.read_text() == "keep unfinished session"


def test_start_rejects_another_process_heartbeat_for_the_same_name(installer):
    instance, profile, _state, _bundle, _client = installer
    instance.install(profile)
    identity_path = instance.root / "state/identity.json"
    identity = json.loads(identity_path.read_text())
    assert instance.matches_instance(instance.worker_status())
    identity["run"] = "d" * 32
    identity_path.write_text(json.dumps(identity))
    with pytest.raises(RuntimeError, match="another worker process"):
        instance.start()


def test_install_rerun_update_failure_and_rollback_preserve_work(installer):
    instance, profile, state, bundle, _client = installer
    first = instance.install(profile)
    root = instance.root
    assert (root / "current").resolve().name == first["release"]
    assert state["loaded"]
    history = root / "state/history.txt"
    history.write_text("unfinished session")
    work = repository_config.load().checkout_path(root) / "work.txt"
    work.write_text("unfinished source")
    credential = Path(profile["worker_token_file"]).read_text()
    assert instance.install(profile)["release"] == first["release"]
    assert Path(profile["worker_token_file"]).read_text() == credential
    state["fail_npm"] = True
    npm_before = sum(Path(argv[0]).name == "npm" for argv, _ in state["calls"])
    assert instance.install(profile)["release"] == first["release"]
    assert sum(Path(argv[0]).name == "npm" for argv, _ in state["calls"]) == npm_before
    with pytest.raises(RuntimeError, match="simulated package failure"):
        instance.install(profile, repair=True)
    assert (root / "current").resolve().name == first["release"]
    assert (
        root / "current/native/node_modules/serve-sim/dist/native/serve-sim-native.node"
    ).is_file()
    assert state["loaded"]
    state["fail_npm"] = False
    (bundle / "mobile_dev/worker.py").write_text("second release")
    second = instance.install(profile)
    assert second["release"] != first["release"]
    assert instance.rollback()["online"]
    assert (root / "current").resolve().name == first["release"]
    (bundle / "mobile_dev/worker.py").write_text("broken third release")
    state["fail_npm"] = True
    with pytest.raises(RuntimeError, match="simulated package failure"):
        instance.install(profile)
    assert (root / "current").resolve().name == first["release"]
    assert state["loaded"]
    assert history.read_text() == "unfinished session"
    assert work.read_text() == "unfinished source"
    plist = Path.home() / "Library/LaunchAgents/dev.bongballe.10xEng.mac-test.plist"
    assert plist.stat().st_mode & 0o777 == 0o600
    assert credential.strip() not in plist.read_text()
    assert "MOBILE_DEV_UI_TOKEN" not in plist.read_text()
    cleanup = plist.with_name("dev.bongballe.10xEng.mac-test.log-retention.plist")
    policy = plistlib.loads(cleanup.read_bytes())
    assert policy["StartInterval"] == 86400 and policy["RunAtLoad"] is True
    assert policy["ProgramArguments"][-4:] == [
        "--state",
        str(root / "state"),
        "--log-directory",
        str(root / "logs"),
    ]
    assert policy["StandardErrorPath"] == "/dev/null"
    worker_policy = plistlib.loads(plist.read_bytes())
    assert worker_policy["StandardOutPath"] == worker_policy["StandardErrorPath"] == "/dev/null"
    assert state["cleanup_loaded"]


@pytest.mark.parametrize("existing_release", [False, True])
def test_failed_startup_stops_candidate_before_recovery(installer, monkeypatch, existing_release):
    instance, profile, state, bundle, _client = installer
    previous = instance.install(profile) if existing_release else None
    if existing_release:
        (bundle / "mobile_dev/worker.py").write_text("second healthy release")
        previous = instance.install(profile)
    rollback_record = instance.root / "previous.json"
    retained = rollback_record.read_bytes() if rollback_record.exists() else None
    original = bootstrap.Bootstrap.worker_status

    def status(self):
        if state.pop("fail_status", False):
            raise httpx.ConnectError("simulated coordinator disconnect")
        return original(self)

    monkeypatch.setattr(bootstrap.Bootstrap, "worker_status", status)
    (bundle / "mobile_dev/worker.py").write_text("startup failure candidate")
    state["fail_startup"] = True
    with pytest.raises(httpx.ConnectError, match="simulated coordinator disconnect"):
        instance.install(profile)
    if previous:
        assert state["loaded"]
        assert state["running_release"] == previous["release"]
        assert (instance.root / "current").resolve().name == previous["release"]
        assert rollback_record.read_bytes() == retained
    else:
        assert not state["loaded"]


def test_install_refuses_active_or_undrained_worker(installer, tmp_path):
    instance, profile, state, bundle, client = installer
    instance.install(profile)
    canonical = Path(profile["build_and_audit_skill"])
    before = canonical.read_bytes()
    (bundle / bootstrap.BUNDLED_SKILLS[0]).write_bytes(before + b"Updated workflow\n")
    admin = {"Authorization": "Bearer " + "a" * 32}
    client.post(
        "/api/workers/mac-test/drain", json={"draining": False}, headers=admin
    ).raise_for_status()
    with pytest.raises(RuntimeError, match="Drain this worker"):
        instance.install(profile)
    assert state["loaded"]
    assert canonical.read_bytes() == before
    client.post(
        "/api/requests",
        json={"owner": "test", "source": "test", "prompt": "test", "request_key": "test"},
        headers=admin,
    ).raise_for_status()
    app = client.app
    start_job(app.state.store, "mac-test", "fixture-host")
    client.post(
        "/api/workers/mac-test/drain", json={"draining": True}, headers=admin
    ).raise_for_status()
    with pytest.raises(RuntimeError, match="current jobs finish"):
        instance.install(profile)
    assert state["loaded"]
    assert canonical.read_bytes() == before


def test_archive_filter_and_checksum_reject_untrusted_payloads(installer, tmp_path):
    instance, profile, _state, _bundle, _client = installer
    instance.configure(profile)
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        instance.download(instance.manifest["axe"]["url"], "0" * 64)
    archive = tmp_path / "escape.tar.gz"
    archive.write_bytes(tar_bytes({"../outside": b"must not escape"}))
    with pytest.raises(tarfile.FilterError):
        instance.archive(archive, tmp_path / "tools", flatten=False)
    assert not (tmp_path / "outside").exists()


@pytest.mark.parametrize("repository", ["example/mobile-app", "another-team/another.app"])
def test_installed_launcher_passes_only_its_worker_credential(tmp_path, monkeypatch, repository):
    config = repository_config.RepositoryConfig(
        repository, "main", "10xEng[bot]", "10xEng[bot]", "bot@example.com"
    )
    monkeypatch.setattr(repository_config, "load", lambda: config)
    root, release = tmp_path / "root", tmp_path / "root/releases/abcdef"
    release.mkdir(parents=True, mode=0o700)
    (root / "current").symlink_to(release)
    profile = bootstrap.load_profile(profile_file(tmp_path, root), root)
    profile["required_skills"] = ["xcodebuildmcp-cli", "another-workflow"]
    manifest = json.loads((bootstrap.SOURCE / "bootstrap-manifest.json").read_text())
    manifest["architecture"] = "arm64"
    private_files.save_private(
        release / "installation.json",
        json.dumps(
            {
                "profile": profile,
                "manifest": manifest,
                "uv": str(root / "uv"),
            }
        ),
    )
    expected_server, expected_token = profile["server"], profile["worker_token_file"]
    monkeypatch.setenv("MOBILE_DEV_UI_TOKEN", "never inherited")
    monkeypatch.setattr(installed_worker, "login_shell_path", lambda: "/operator/tools:/usr/bin")
    logs = []
    monkeypatch.setattr(installed_worker.runtime_logs, "redirect", logs.append)
    monkeypatch.setattr(sys_module := installed_worker.os, "chdir", lambda path: None)
    monkeypatch.setattr(sys_module, "umask", lambda value: None)
    captured = []
    monkeypatch.setattr(
        sys_module, "execve", lambda python, argv, env: captured.append((python, argv, env))
    )
    monkeypatch.setattr("sys.argv", ["installed_worker", "--root", str(root)])
    installed_worker.main()
    _python, argv, env = captured[0]
    assert [argv[index + 1] for index, value in enumerate(argv) if value == "--required-skill"] == [
        "xcodebuildmcp-cli",
        "another-workflow",
    ]
    assert "--token" not in argv and "w" * 64 not in argv
    assert "MOBILE_DEV_WORKER_TOKEN" not in env
    assert env["MOBILE_DEV_WORKER_TOKEN_FILE"] == expected_token
    assert argv[argv.index("--server") + 1] == expected_server
    assert argv[argv.index("--repo") + 1] == str(repository_config.load().checkout_path(root))
    assert "MOBILE_DEV_UI_TOKEN" not in env
    assert env["CLOUDSDK_CONFIG"] == str(root / "state/gcloud")
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["PATH"].startswith(str(release) + os.pathsep)
    assert env["PATH"].endswith("/operator/tools:/usr/bin")
    assert logs == [root / "logs"]


def test_cleanup_schedule_installs_without_worker_and_survives_rollback(installer):
    instance, profile, state, bundle, _client = installer
    first = instance.install(profile, no_start=True)
    assert state["cleanup_loaded"] and not state["loaded"]
    (bundle / "mobile_dev/worker.py").write_text("# updated worker\n")
    second = instance.install(profile, no_start=True)
    assert second["release"] != first["release"]
    assert state["cleanup_loaded"] and not state["loaded"]
    instance.rollback()
    assert (instance.root / "current").resolve().name == first["release"]
    assert state["cleanup_loaded"] and state["loaded"]
    cleanup = Path.home() / "Library/LaunchAgents/dev.bongballe.10xEng.mac-test.log-retention.plist"
    assert plistlib.loads(cleanup.read_bytes())["ProgramArguments"][-2:] == [
        "--log-directory",
        str(instance.root / "logs"),
    ]


def test_bootstrap_help_does_not_install_anything(tmp_path):
    home, root, tools = tmp_path / "home", tmp_path / "install", tmp_path / "tools"
    home.mkdir()
    tools.mkdir()
    attempted = tmp_path / "unexpected-tool"
    for name in ("curl", "brew", "uv", "mkdir"):
        tool = tools / name
        tool.write_text(f'#!/bin/sh\nprintf "%s" "$0" > "{attempted}"\nexit 99\n')
        tool.chmod(0o700)
    result = subprocess.run(
        ["bash", bootstrap.SOURCE / "bootstrap-mac.sh", "--root", root, "--help"],
        env={**os.environ, "HOME": str(home), "PATH": str(tools) + os.pathsep + os.environ["PATH"]},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0
    assert "Usage:" in result.stdout
    assert not root.exists() and not list(home.iterdir()) and not attempted.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Mac shell entry uses native plutil/stat")
def test_fresh_shell_entry_accepts_a_preinstalled_external_device_credential(tmp_path):
    root = tmp_path / "fresh-install"
    external = tmp_path / "private-keys"
    external.mkdir(mode=0o700)
    key = external / "worker.token"
    private_files.save_private(key, device_test_support.token("10xeng-mac-1"))
    original = key.read_bytes()
    example = json.loads(
        (bootstrap.SOURCE / "tests/fixtures/config/bootstrap-profile.json").read_text()
    )
    example["render_admission"] = render_support.settings()
    config = tmp_path / "device-profile.json"
    config.write_text(json.dumps(example | {"worker_token_file": str(key)}))
    assert bootstrap.load_profile(config, root)["worker_token_file"] == str(key)
    config.write_text(json.dumps(example))
    default = bootstrap.load_profile(config, root)["worker_token_file"]
    assert default == str(Path.home() / ".config/10XEng/10xeng-mac-1.token")
    assert not Path(default).is_relative_to(root)
    config.write_text(json.dumps(example | {"worker_token_file": str(key)}))
    tools = tmp_path / "test-tools"
    tools.mkdir()
    curl = tools / "curl"
    curl.write_text("#!/bin/sh\nexit 43\n")
    curl.chmod(0o700)
    result = subprocess.run(
        [
            "bash",
            bootstrap.SOURCE / "bootstrap-mac.sh",
            "--root",
            root,
            "install",
            "--config",
            config,
        ],
        env=os.environ | {"PATH": str(tools) + os.pathsep + os.environ["PATH"]},
        capture_output=True,
        text=True,
    )
    # Stop at the first download, after actual shell ownership/empty-root checks.
    assert result.returncode == 43, result.stderr
    assert (root / ".10xeng-bootstrap").read_text().strip() == "10xeng-bootstrap-v1"
    assert key.read_bytes() == original
    assert not (root / "credentials/mobile-dev-worker-key.json").exists()


@pytest.mark.parametrize("custom_destination", [False, True])
def test_bootstrap_installs_and_updates_bundled_skills(installer, tmp_path, custom_destination):
    instance, profile, state, bundle, _client = installer
    if custom_destination:
        profile = profile | {"build_and_audit_skill": str(tmp_path / "custom/SKILL.md")}
    canonical = Path(profile["build_and_audit_skill"])
    canonical.unlink(missing_ok=True)
    bundled = bundle / bootstrap.BUNDLED_SKILLS[0]
    cli_skill = Path(profile["skills_directory"]) / "xcodebuildmcp-cli/SKILL.md"
    bundled_cli = bundle / bootstrap.BUNDLED_SKILLS[1]
    instance.install(profile)
    assert cli_skill.read_bytes() == bundled_cli.read_bytes()
    assert cli_skill.stat().st_mode & 0o777 == 0o600
    assert canonical.read_bytes() == bundled.read_bytes()
    assert canonical.stat().st_mode & 0o777 == 0o600
    assert state["loaded"]
    bundled.write_bytes(bundled.read_bytes() + b"Updated audit workflow\n")
    bundled_cli.write_bytes(bundled_cli.read_bytes() + b"Updated CLI workflow\n")
    instance.install(profile)
    assert cli_skill.read_bytes() == bundled_cli.read_bytes()
    assert canonical.read_bytes() == bundled.read_bytes()
    instance.install(profile)
    assert canonical.read_bytes() == bundled.read_bytes()


def test_bootstrap_still_requires_additional_profile_skills(installer):
    instance, profile, state, _bundle, _client = installer
    profile["required_skills"] = ["custom-workflow"]
    with pytest.raises(RuntimeError, match="Install required user-level skills: custom-workflow"):
        instance.install(profile)
    assert not (instance.root / "bootstrap-identity.json").exists()
    assert not state["loaded"]


def test_profile_rejects_skill_destination_alias_before_installation(installer, tmp_path):
    instance, profile, _state, _bundle, _client = installer
    canonical = Path(profile["build_and_audit_skill"])
    canonical.unlink()
    target = tmp_path / "preserved.md"
    target.write_text("preserve unrelated content")
    canonical.symlink_to(target)
    path = tmp_path / "alias-profile.json"
    path.write_text(json.dumps(profile))
    with pytest.raises(RuntimeError, match="symlink"):
        bootstrap.load_profile(path, instance.root)
    assert target.read_text() == "preserve unrelated content"


def test_installed_xcode_and_missing_components(installer, tmp_path, monkeypatch):
    instance, profile, state, _bundle, _client = installer
    instance.configure(profile)
    app = Path(profile["developer_dir"]).parent.parent
    shutil.rmtree(app)
    with pytest.raises(RuntimeError, match="Install and select Xcode"):
        instance.xcode()
    Path(profile["developer_dir"]).mkdir(parents=True)
    (app / "Contents/Info.plist").write_bytes(
        plistlib.dumps(
            {"CFBundleIdentifier": "com.apple.dt.Xcode", "LSMinimumSystemVersion": "26.5.0"}
        )
    )
    state["runtime_available"], state["metal_available"] = False, False
    instance.xcode()
    calls = [argv for argv, _options in state["calls"]]
    assert not any(Path(argv[0]).name in ("xip", "xcodes") for argv in calls)
    assert [
        "xcodebuild",
        "-downloadPlatform",
        "iOS",
        "-buildVersion",
        "26.5",
        "-architectureVariant",
        "arm64",
    ] in calls
    assert ["xcodebuild", "-downloadComponent", "MetalToolchain"] in calls
    assert not any("-license" in argv or "xcode-select" in argv for argv in calls)
    assert Path(profile["developer_dir"]).exists()
    info = app / "Contents/Info.plist"
    data = plistlib.loads(info.read_bytes())
    data["LSMinimumSystemVersion"] = "26.6"
    info.write_bytes(plistlib.dumps(data))
    with pytest.raises(RuntimeError, match="requires macOS 26.6"):
        instance.xcode()


def test_xcode_first_launch_is_an_administrator_prerequisite(installer, monkeypatch):
    instance, profile, _state, _bundle, _client = installer
    instance.configure(profile)
    instance.complete_setup = True
    original_run = instance.run

    def run(command, **kwargs):
        if command == ["xcodebuild", "-checkFirstLaunchStatus"]:
            raise RuntimeError("Xcode requires first launch")
        return original_run(command, **kwargs)

    monkeypatch.setattr(instance, "run", run)
    with pytest.raises(RuntimeError, match="Open the selected Xcode"):
        instance.xcode()


def test_discovered_xcode_resolves_auto_sdk_and_device(installer):
    instance, profile, _state, _bundle, _client = installer
    resolved = instance.resolve_xcode(
        profile
        | {
            "developer_dir": "/stale/Xcode.app/Contents/Developer",
            "xcode_version": "auto",
            "simulator_version": "auto",
            "runtime": "auto",
            "device_type": "auto",
        },
        discover=True,
    )
    assert resolved["developer_dir"] == profile["developer_dir"]
    assert resolved["xcode_version"] == "26.6"
    assert resolved["simulator_version"] == "26.5"
    assert resolved["runtime"] == "com.apple.CoreSimulator.SimRuntime.iOS-26-5"
    assert resolved["device_type"] == profile["device_type"]


@pytest.mark.parametrize("selection_fails", [False, True])
@pytest.mark.parametrize("saved_path_exists", [False, True])
def test_paired_xcode_discovery_without_global_selection(
    installer, monkeypatch, selection_fails, saved_path_exists
):
    instance, profile, _state, _bundle, _client = installer
    original_run = instance.run
    app = Path(profile["developer_dir"]).parent.parent
    monkeypatch.setattr(bootstrap, "APPLICATIONS_XCODE", app)

    def run(command, **kwargs):
        if command == ["/usr/bin/xcode-select", "-p"]:
            if selection_fails:
                raise RuntimeError("No global selection")
            return "/Library/Developer/CommandLineTools"
        return original_run(command, **kwargs)

    monkeypatch.setattr(instance, "run", run)
    resolved = instance.resolve_xcode(
        profile
        | {"developer_dir": profile["developer_dir"] if saved_path_exists else "/moved/Xcode"},
        discover=True,
    )
    assert resolved["developer_dir"] == profile["developer_dir"]
    assert instance.env["DEVELOPER_DIR"] == profile["developer_dir"]
    assert resolved["simulator_version"] == "26.5"


def test_missing_xcode_reports_prerequisite(installer, monkeypatch, tmp_path):
    instance, profile, _state, _bundle, _client = installer
    monkeypatch.setattr(bootstrap, "APPLICATIONS_XCODE", tmp_path / "missing.app")
    monkeypatch.setattr(
        instance, "run", lambda *_args, **_kwargs: "/Library/Developer/CommandLineTools"
    )
    with pytest.raises(RuntimeError, match="Install Xcode"):
        instance.resolve_xcode(profile | {"developer_dir": "auto"}, discover=True)


def test_saved_xcode_takes_precedence_over_system_selection(installer, monkeypatch):
    instance, profile, _state, _bundle, _client = installer
    original_run = instance.run

    def run(command, **kwargs):
        if command == ["/usr/bin/xcode-select", "-p"]:
            return "/another/Xcode.app/Contents/Developer"
        return original_run(command, **kwargs)

    monkeypatch.setattr(instance, "run", run)
    assert (
        instance.resolve_xcode(profile, discover=True)["developer_dir"] == profile["developer_dir"]
    )


def test_intel_download_requests_universal_runtime(installer):
    instance, profile, state, _bundle, _client = installer
    instance.configure(profile)
    instance.arch = "x86_64"
    state["runtime_available"] = False
    instance.xcode()
    assert any(
        argv[-2:] == ["-architectureVariant", "universal"] for argv, _options in state["calls"]
    )


def test_module_credentials_cannot_enter_a_worker_bundle(installer, tmp_path):
    _instance, _profile, _state, source, _client = installer
    (source / "mobile_dev/.env").write_text("MOBILE_DEV_UI_TOKEN=test-only-secret")
    output = tmp_path / "unsafe.tar.gz"
    with pytest.raises(RuntimeError, match="unsupported package file"):
        bootstrap.make_package(source, output)
    assert not output.exists()


@pytest.mark.parametrize("skill_path", bootstrap.BUNDLED_SKILLS)
@pytest.mark.parametrize("failure", ["missing", "name", "yaml", "type", "duplicate", "link"])
def test_bundled_skill_is_validated_before_writes_or_worker_interruption(
    installer, failure, skill_path
):
    instance, profile, state, bundle, _client = installer
    canonical = Path(profile["build_and_audit_skill"])
    before = canonical.read_bytes()
    bundled = bundle / skill_path
    skill_name = bundled.parent.name
    if failure == "missing":
        bundled.unlink()
    elif failure == "link":
        canonical.unlink()
        canonical.symlink_to(bundled)
    else:
        metadata = {
            "name": "name: wrong-name\ndescription: Invalid",
            "yaml": f"name: {skill_name}\ndescription: [",
            "type": f"name: {skill_name}\ndescription: null",
            "duplicate": f"name: {skill_name}\ndescription: First\ndescription: Second",
        }[failure]
        bundled.write_text(f"---\n{metadata}\n---\n")
    with pytest.raises((ValueError, RuntimeError)):
        instance.install(profile)
    if failure != "link":
        assert canonical.read_bytes() == before
    assert not (instance.root / "bootstrap-identity.json").exists()
    assert not state["loaded"]


def test_bootstrap_enrollment_is_retryable_after_ticket_expiry_once_the_device_is_enrolled(
    installer, tmp_path
):
    instance, profile, state, _bundle, client = installer
    client.app.state.store.revoke_worker("mac-test")
    path = Path(profile["worker_token_file"])
    path.unlink()
    response = client.post(
        "/api/workers/mac-test/enrollment", json={}, headers={"Authorization": "Bearer " + "a" * 32}
    )
    ticket_file = tmp_path / "enrollment-ticket"
    private_files.save_private(ticket_file, response.json()["ticket"])
    first = instance.install(profile, enrollment_file=ticket_file)
    token = private_files.read_private(path)
    assert token.startswith("mdw_") and state["loaded"]
    state["clock"] += 1200
    second = instance.install(profile, enrollment_file=ticket_file)
    assert first["release"] == second["release"]
    assert private_files.read_private(path) == token
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in instance.env
    assert "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE" not in instance.env


@pytest.mark.parametrize(
    "field,value", [("worker", "different-mac"), ("server", "https://different.example")]
)
def test_existing_root_identity_is_checked_before_redeeming_a_ticket(
    installer, tmp_path, monkeypatch, field, value
):
    instance, profile, _state, _bundle, _client = installer
    instance.install(profile)

    def unexpected(*_args, **_kwargs):
        pytest.fail("A mismatched installation attempted credential enrollment")

    monkeypatch.setattr(bootstrap.device_enrollment, "enroll", unexpected)
    with pytest.raises(RuntimeError, match="different worker or coordinator"):
        instance.install(profile | {field: value}, enrollment_file=tmp_path / "unused-ticket")


def test_release_rollback_uses_the_rotated_stable_credential_file(installer, tmp_path):
    instance, profile, _state, bundle, client = installer
    first = instance.install(profile)
    (bundle / "mobile_dev/worker.py").write_text("second release")
    instance.install(profile)
    instance.maintenance()
    # The OS fixture stops launchd; model the real worker's graceful lease release.
    lease = client.app.state.store.worker_status("mac-test")["instance"]
    worker_instances.release(
        client.app.state.store, worker_instances.Fence("mac-test", lease["run"], lease["epoch"])
    )
    ticket = client.post(
        "/api/workers/mac-test/enrollment", json={}, headers={"Authorization": "Bearer " + "a" * 32}
    ).json()["ticket"]
    ticket_file = tmp_path / "rotate-ticket"
    private_files.save_private(ticket_file, ticket)
    candidate = tmp_path / "candidate.token"
    previous = private_files.read_private(Path(profile["worker_token_file"]))
    bootstrap.device_enrollment.replace_credential(
        profile["server"],
        profile["worker"],
        ticket_file,
        candidate,
        Path(profile["worker_token_file"]),
    )
    assert private_files.read_private(candidate) != previous
    restored = instance.rollback()
    assert restored["online"]
    assert (instance.root / "current").resolve().name == first["release"]
    assert private_files.read_private(
        Path(profile["worker_token_file"])
    ) == private_files.read_private(candidate)


@pytest.mark.parametrize("verification_fails", [False, True])
def test_full_setup_enables_only_after_observed_readiness(
    installer, monkeypatch, verification_fails
):
    instance, profile, _state, _bundle, _client = installer
    actions = []
    monkeypatch.setattr(instance, "system_tools", lambda: actions.append("host-tools"))
    original_run = instance.run

    def run(command, **kwargs):
        if command == ["/usr/bin/xcode-select", "-p"]:
            return "/Library/Developer/CommandLineTools"
        if command == ["xcrun", "simctl", "runtime", "match", "list", "--json"]:
            raise AssertionError("An update must preserve the saved simulator configuration")
        return original_run(command, **kwargs)

    monkeypatch.setattr(instance, "run", run)

    def verify(value):
        assert value.worker_status()["online"]
        assert value.worker_status()["draining"]
        actions.append("readiness")
        if verification_fails:
            raise RuntimeError("keyboard verification failed")
        return {"keyboard": True}

    monkeypatch.setattr(bootstrap.readiness, "verify", verify)
    if verification_fails:
        with pytest.raises(RuntimeError, match="keyboard verification"):
            instance.install(profile, complete_setup=True)
    else:
        instance.install(profile, complete_setup=True)
    assert actions == ["host-tools", "readiness"]
    assert _state["dispatch_checks"] == 1
    assert instance.worker_status()["draining"] is verification_fails
    for key in ("developer_dir", "xcode_version", "simulator_version", "runtime", "device_type"):
        assert instance.profile[key] == profile[key]


@pytest.mark.parametrize("metadata", [None, {"version": "v1.2.3", "commit": "a" * 40}])
def test_status_reports_installed_release_identity(installer, monkeypatch, capsys, metadata):
    instance, profile, _state, _bundle, _client = installer
    installed = instance.install(profile, no_start=True)
    instance.current()
    path = instance.release / "mobile_dev/build-info.json"
    if metadata is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(json.dumps(metadata))
    monkeypatch.setattr(bootstrap.sys, "platform", "darwin")
    monkeypatch.setattr(bootstrap, "Bootstrap", lambda *_args: instance)
    monkeypatch.setattr(
        sys, "argv", ["bootstrap", "--root", str(instance.root), "--uv", str(instance.uv), "status"]
    )
    capsys.readouterr()
    bootstrap.main()
    status = json.loads(capsys.readouterr().out)
    assert installed["release"]
    assert status["version"] == (metadata or {"version": "unknown"})["version"]
    assert status["commit"] == (metadata or {"commit": ""})["commit"]
    assert "draining" in status and "active_jobs" in status


def test_paired_no_start_resumes_through_install_and_readiness(installer, monkeypatch, capsys):
    # Native operations are mocked; exercise the Mac CLI branch on every test platform.
    monkeypatch.setattr(bootstrap.sys, "platform", "darwin")
    instance, profile, _state, _bundle, _client = installer
    monkeypatch.setattr(bootstrap, "Bootstrap", lambda *_args: instance)
    monkeypatch.setattr(instance, "pairing_profile", lambda: profile)
    monkeypatch.setattr(instance, "system_tools", lambda: None)
    verified = []
    monkeypatch.setattr(
        bootstrap.readiness, "verify", lambda value: verified.append(value.profile["worker"])
    )
    command = ["bootstrap", "--root", str(instance.root), "--uv", str(instance.uv), "install"]
    monkeypatch.setattr(sys, "argv", command + ["--no-start"])
    bootstrap.main()
    output = capsys.readouterr().out
    assert "Complete readiness and enable tasks by running:" in output
    assert (
        "install"
        in output.split("Complete readiness and enable tasks by running:")[1].splitlines()[0]
    )
    assert "Enable worker next to" not in output
    assert not verified
    assert instance.worker_status()["draining"]
    monkeypatch.setattr(sys, "argv", command)
    bootstrap.main()
    assert verified == [profile["worker"]]
    assert not instance.worker_status()["draining"]


@pytest.mark.parametrize("failure", ["macos", "skills", "identity", "maintenance"])
def test_full_setup_reports_preflight_failure_to_authenticated_worker(
    installer, monkeypatch, failure
):
    instance, profile, _state, _bundle, client = installer
    original_identity = None
    if failure == "macos":
        monkeypatch.setattr(bootstrap.platform, "mac_ver", lambda: ("25.0", (), ""))
    elif failure == "skills":
        profile["required_skills"] = ["missing-private-skill"]
    elif failure == "identity":
        original_identity = json.dumps({"worker": "another-worker", "server": profile["server"]})
        private_files.save_private(instance.root / "bootstrap-identity.json", original_identity)
    else:
        client.post(
            "/api/workers/mac-test/drain",
            json={"draining": False},
            headers={"Authorization": "Bearer " + "a" * 32},
        ).raise_for_status()
    with pytest.raises((RuntimeError, ValueError)):
        instance.install(profile, complete_setup=True)
    response = client.get("/api/state", headers={"Authorization": "Bearer " + "a" * 32})
    response.raise_for_status()
    worker = next(row for row in response.json()["workers"] if row["id"] == "mac-test")
    assert worker["setup"]["status"] == "failed"
    assert worker["setup"]["stage"] == "Checking setup"
    assert worker["draining"]
    if original_identity is not None:
        assert (
            private_files.read_private(instance.root / "bootstrap-identity.json")
            == original_identity
        )


def test_preflight_failure_does_not_report_using_another_workers_credential(installer, monkeypatch):
    instance, profile, _state, _bundle, client = installer
    profile = profile | {"worker": "another-worker"}
    monkeypatch.setattr(bootstrap.platform, "mac_ver", lambda: ("25.0", (), ""))
    with pytest.raises(RuntimeError, match="macOS 26"):
        instance.install(profile, complete_setup=True)
    response = client.get("/api/state", headers={"Authorization": "Bearer " + "a" * 32})
    response.raise_for_status()
    worker = next(row for row in response.json()["workers"] if row["id"] == "mac-test")
    assert worker["setup"] is None


def test_coordinator_health_failure_is_a_simple_installer_retry(installer, monkeypatch):
    instance, profile, state, _bundle, _client = installer
    actions = []
    monkeypatch.setattr(instance, "system_tools", lambda: actions.append("tools"))
    monkeypatch.setattr(bootstrap.readiness, "verify", lambda _: actions.append("readiness"))
    token = Path(profile["worker_token_file"]).read_bytes()
    state["dispatch_unavailable"] = True
    with pytest.raises(RuntimeError, match="HTTP 503"):
        instance.install(profile, complete_setup=True)
    assert not actions
    assert instance.worker_status()["draining"]
    state["dispatch_unavailable"] = False
    instance.install(profile, complete_setup=True)
    assert actions == ["tools", "readiness"]
    assert state["dispatch_checks"] == 2
    assert Path(profile["worker_token_file"]).read_bytes() == token
