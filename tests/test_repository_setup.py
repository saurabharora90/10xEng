"""Repository-neutral preparation uses real Git blobs and preserves source/state boundaries."""

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_bootstrap import profile_file

from mobile_dev import bootstrap, repository_config, repository_setup


@pytest.fixture
def source(tmp_path, monkeypatch):
    config = repository_config.RepositoryConfig(
        "another-team/sample-app", "stable", "sample-bot[bot]", "Sample Bot", "bot@example.com"
    )
    monkeypatch.setattr(repository_config, "load", lambda: config)
    root = tmp_path / "install"
    repo = config.checkout_path(root)
    repo.mkdir(parents=True)

    def git(*args):
        return subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q")
    helper = repo / "tools/prepare-worker"
    helper.parent.mkdir()
    helper.write_text(
        '#!/bin/bash\nset -eu\nmkdir -p "$ACME_CACHE"\n'
        'cp resources/sdk.pin "$ACME_CACHE/prepared"\n'
    )
    helper.chmod(0o755)
    pin = repo / "resources/sdk.pin"
    pin.parent.mkdir()
    pin.write_bytes(b"original\r\n")
    git("add", ".")
    git("commit", "-qm", "initial inputs")
    first = git("rev-parse", "HEAD")
    pin.write_bytes(b"selected\r\n")
    git("commit", "-qam", "selected inputs")
    selected = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/stable", selected)
    git("checkout", "-q", "--detach", first)
    pin.write_text("unfinished edits\n")
    instance = object.__new__(bootstrap.Bootstrap)
    instance.root = root
    instance.env = {
        "PATH": os.defpath,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "ACME_CACHE": str(root / "cache"),
    }
    instance.profile = {
        "source_ref": "origin/stable",
        "repository_setup": ["tools/prepare-worker", "resources/sdk.pin"],
    }
    return SimpleNamespace(
        root=root,
        repo=repo,
        git=git,
        helper=helper,
        pin=pin,
        first=first,
        selected=selected,
        instance=instance,
    )


def test_second_repository_preparation_uses_configured_commit_and_preserves_edits(source, tmp_path):
    profile = profile_file(tmp_path, source.root)
    values = json.loads(profile.read_text())
    values.update(
        repository_setup=source.instance.profile["repository_setup"],
        repository_environment={"ACME_CACHE": "{root}/cache"},
    )
    profile.write_text(json.dumps(values))
    parsed = bootstrap.load_profile(profile, source.root)
    assert parsed["source_ref"] == "origin/stable"
    source.instance.profile = parsed
    source.instance.env.update(parsed["repository_environment"])
    before = source.git("status", "--porcelain")
    source.instance.prepare_repository()
    assert (source.root / "cache/prepared").read_bytes() == b"selected\r\n"
    assert source.pin.read_text() == "unfinished edits\n"
    assert source.git("status", "--porcelain") == before
    assert source.git("rev-parse", "HEAD") == source.first
    assert not (source.repo / "mobile-app").exists()
    assert {path.name for path in source.root.iterdir()} == {"another-team", "cache"}


def test_empty_preparation_needs_no_source_checkout(tmp_path):
    instance = object.__new__(bootstrap.Bootstrap)
    instance.root = tmp_path / "not-created"
    instance.profile = {}
    instance.prepare_repository()
    assert not instance.root.exists()


@pytest.mark.parametrize(
    "value",
    [
        False,
        "setup.sh",
        ["../escape"],
        ["/absolute"],
        ["a/../b"],
        ["./setup"],
        ["a//b"],
        ["."],
        ["bad\npath"],
        ["same", "same"],
        [1],
        ["a"] * 65,
    ],
)
def test_preparation_rejects_unsafe_or_ambiguous_inputs(value):
    with pytest.raises(RuntimeError):
        repository_setup.files(value)


@pytest.mark.parametrize(
    "key",
    [
        "HOME",
        "PATH",
        "PYTHONPATH",
        "DEVELOPER_DIR",
        "MOBILE_DEV_WORKER_NAME",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "CLOUDSDK_CONFIG",
        "GH_TOKEN",
        "GIT_CONFIG_GLOBAL",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "UV_CACHE_DIR",
        "NPM_CONFIG_USERCONFIG",
    ],
)
def test_repository_environment_cannot_replace_worker_or_credential_settings(tmp_path, key):
    with pytest.raises(RuntimeError):
        repository_setup.environment({key: "override"}, tmp_path)


@pytest.mark.parametrize(
    "value", [[], {"lowercase": "x"}, {"X": True}, {"X": "a\0b"}, {"X": "a\nb"}, {"X": "a" * 4097}]
)
def test_repository_environment_rejects_invalid_settings(tmp_path, value):
    with pytest.raises(RuntimeError):
        repository_setup.environment(value, tmp_path)


def test_repository_environment_expands_paths_and_protects_additional_managed_settings(tmp_path):
    values = repository_setup.environment(
        {
            "ACME_CACHE": "{root}/cache with spaces",
            "ACME_SHARED": "~/Library/Caches/acme",
            "ACME_MODE": "enabled",
            "ACME_EMPTY": "",
        },
        tmp_path,
    )
    assert values == {
        "ACME_CACHE": str(tmp_path / "cache with spaces"),
        "ACME_SHARED": str(Path.home() / "Library/Caches/acme"),
        "ACME_MODE": "enabled",
        "ACME_EMPTY": "",
    }
    with pytest.raises(RuntimeError):
        repository_setup.environment(
            {"MANAGED_SETTING": "x"}, tmp_path, reserved={"MANAGED_SETTING"}
        )


def test_repository_environment_bounds_the_worker_transport(tmp_path):
    with pytest.raises(RuntimeError, match="32 KiB"):
        repository_setup.environment(
            {f"SETTING_{index}": "x" * 4096 for index in range(9)}, tmp_path
        )


@pytest.mark.parametrize("size", [-1, 16 * 1024 * 1024 + 1])
def test_materialization_rejects_invalid_size_before_reading_blob(tmp_path, monkeypatch, size):
    calls = []

    def metadata(argv, **_options):
        calls.append(argv)
        assert argv[3] == "ls-tree", "Oversized input must not be read"
        return subprocess.CompletedProcess(argv, 0, f"100755 blob {'a' * 40} {size}\tsetup\0", "")

    monkeypatch.setattr(subprocess, "run", metadata)
    target = tmp_path / "not-created"
    with pytest.raises(RuntimeError, match="preparation input"):
        repository_setup.materialize(tmp_path, "b" * 40, ["setup"], target, {})
    assert len(calls) == 1
    assert not target.exists()


def test_materialization_preserves_binary_inputs_and_executable_modes(source, tmp_path):
    binary = source.repo / "resources/binary"
    binary.write_bytes(b"\x00\xff\r\n\x10")
    source.git("add", ".")
    source.git("commit", "-qm", "binary input")
    revision = source.git("rev-parse", "HEAD")
    target = tmp_path / "stage"
    repository_setup.materialize(
        source.repo,
        revision,
        ["tools/prepare-worker", "resources/binary"],
        target,
        source.instance.env,
    )
    assert (target / "resources/binary").read_bytes() == binary.read_bytes()
    assert (target / "tools/prepare-worker").stat().st_mode & 0o777 == 0o755
    assert (target / "resources/binary").stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("hold", [False, True])
def test_preparation_supervision_releases_descendant_locks_on_exit_or_timeout(tmp_path, hold):
    helper = tmp_path / "prepare"
    lock = tmp_path / "descendant.lock"
    ready = tmp_path / "ready"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import fcntl,os,subprocess,sys,time\n"
        "from pathlib import Path\n"
        f"lock=open({str(lock)!r},'w')\n"
        "fcntl.flock(lock,fcntl.LOCK_EX)\n"
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(10)'],"
        "pass_fds=(lock.fileno(),))\n"
        f"Path({str(ready)!r}).touch()\n" + ("time.sleep(10)\n" if hold else "")
    )
    helper.chmod(0o755)
    if hold:
        with pytest.raises(RuntimeError, match="timed out"):
            repository_setup.execute(helper, tmp_path, {"PATH": os.defpath}, timeout=2)
    else:
        repository_setup.execute(helper, tmp_path, {"PATH": os.defpath}, timeout=2)
    assert ready.exists()
    with lock.open("a") as stream:
        deadline = time.monotonic() + 3
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    pytest.fail("Preparation descendant still holds its cache lock")
                time.sleep(0.02)


@pytest.mark.parametrize("kind", ["missing", "directory", "symlink", "nonexecutable", "failing"])
def test_failed_preparation_does_not_run_unverified_input_or_modify_checkout(source, kind):
    if kind == "missing":
        source.instance.profile["repository_setup"].append("missing")
    elif kind == "directory":
        source.instance.profile["repository_setup"].append("resources")
    elif kind == "symlink":
        link = source.repo / "resources/link"
        link.symlink_to(source.pin)
        source.git("add", ".")
        source.git("commit", "-qm", "symlink input")
        source.instance.profile["source_ref"] = source.git("rev-parse", "HEAD")
        source.instance.profile["repository_setup"].append("resources/link")
    else:
        if kind == "nonexecutable":
            source.helper.chmod(0o644)
        else:
            source.helper.write_text("#!/bin/bash\necho preparation-failed >&2\nexit 7\n")
        source.git("add", ".")
        source.git("commit", "-qm", "unusable helper")
        source.instance.profile["source_ref"] = source.git("rev-parse", "HEAD")
    before = source.git("status", "--porcelain")
    with pytest.raises(RuntimeError):
        source.instance.prepare_repository()
    assert source.git("status", "--porcelain") == before
    assert not (source.root / "cache").exists()
    assert {path.name for path in source.root.iterdir()} == {"another-team"}
