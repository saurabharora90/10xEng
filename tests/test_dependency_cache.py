"""Exercise dependency identities, real file locks, cancellation, and path boundaries."""

import asyncio
import os
import subprocess
import sys

import pytest

from mobile_dev import dependency_cache


def source_tree(path):
    ios = path / "mobile-app"
    ios.mkdir(parents=True)
    (ios / "Package.swift").write_text("// dependency manifest")
    (ios / "Package.resolved").write_text('{"pins": []}')
    subprocess.run(["git", "init", "-q", path], check=True)
    return path


def test_fresh_worktrees_reuse_dependencies_but_toolchain_and_pins_do_not(tmp_path):
    a = source_tree(tmp_path / "a")
    b = source_tree(tmp_path / "b")
    key = dependency_cache.cache_key(a, "Xcode 26.6 build abc", "26.5")
    (b / "mobile-app/App.swift").write_text("// entirely different application code")
    assert dependency_cache.cache_key(b, "Xcode 26.6 build abc", "26.5") == key
    assert dependency_cache.cache_key(b, "Xcode 27.1 build def", "26.5") != key
    assert dependency_cache.cache_key(b, "Xcode 26.6 build abc", "27.0") != key
    for name in ["Package.resolved", "Package.swift"]:
        p = b / "mobile-app" / name
        previous = p.read_text()
        p.write_text(previous + "\nchanged")
        assert dependency_cache.cache_key(b, "Xcode 26.6 build abc", "26.5") != key
        p.write_text(previous)
    nested = b / "mobile-app/libs/ExampleLibrary"
    nested.mkdir(parents=True)
    (nested / "Package.swift").write_text("// added dependency")
    assert dependency_cache.cache_key(b, "Xcode 26.6 build abc", "26.5") != key


def test_repository_settings_partition_cache_without_inheriting_ambient_credentials(
    tmp_path, monkeypatch
):
    source = source_tree(tmp_path / "source")
    settings = {"ACME_CHANNEL": "stable", "ACME_MIRROR": "https://example.invalid"}
    key = dependency_cache.cache_key(source, "Xcode", "SDK", settings)
    assert (
        dependency_cache.cache_key(source, "Xcode", "SDK", dict(reversed(settings.items()))) == key
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("ACME_CHANNEL", "ambient-value")
    assert dependency_cache.cache_key(source, "Xcode", "SDK", settings) == key
    assert (
        dependency_cache.cache_key(source, "Xcode", "SDK", settings | {"ACME_CHANNEL": "beta"})
        != key
    )
    assert dependency_cache.cache_key(source, "Xcode", "SDK") != key
    assert dependency_cache.cache_key(source, "Xcode", "SDK", {}) == dependency_cache.cache_key(
        source, "Xcode", "SDK"
    )


def test_cache_serializes_writers_and_waiting_cancellation_preserves_cache(tmp_path):
    async def run():
        root = tmp_path / "cache"
        stop = asyncio.Event()
        acquired = asyncio.Event()

        async def second():
            async with dependency_cache.acquire(root, "a" * 64, stop):
                acquired.set()

        async with dependency_cache.acquire(root, "a" * 64, stop) as (directory, descriptor):
            (directory / "retained.txt").write_text("dependencies")
            task = asyncio.create_task(second())
            await asyncio.sleep(0.2)
            assert not acquired.is_set()
            # The real OS lock also excludes an independent process.
            code = 'import fcntl,sys; f=open(sys.argv[1],"a"); fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)'
            result = subprocess.run(
                [sys.executable, "-c", code, str(root / ("a" * 64 + ".lock"))], capture_output=True
            )
            assert result.returncode != 0
            stop.set()
            with pytest.raises(RuntimeError, match="Execution stopped"):
                await task
            assert os.fstat(descriptor).st_mode & 0o777 == 0o600
        stop.clear()
        async with dependency_cache.acquire(root, "a" * 64, stop) as (directory, _):
            assert (directory / "retained.txt").read_text() == "dependencies"
        async with dependency_cache.acquire(root, "b" * 64, stop) as (directory, _):
            assert not (directory / "retained.txt").exists()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["root", "lock", "directory", "manifest"])
def test_cache_rejects_symlinks(tmp_path, kind):
    async def run():
        root = tmp_path / "cache"
        external = tmp_path / "external"
        external.mkdir()
        if kind == "manifest":
            source = source_tree(tmp_path / "source")
            manifest = source / "mobile-app/Package.swift"
            manifest.unlink()
            manifest.symlink_to(external / "missing")
            with pytest.raises(RuntimeError, match="symlinks"):
                dependency_cache.cache_key(source, "Xcode", "SDK")
            return
        root.mkdir(mode=0o700)
        if kind == "root":
            root.rmdir()
            root.symlink_to(external)
        elif kind == "lock":
            (root / ("a" * 64 + ".lock")).symlink_to(external / "lock")
        else:
            (root / ("a" * 64)).symlink_to(external)
        with pytest.raises((RuntimeError, OSError)):
            async with dependency_cache.acquire(root, "a" * 64, asyncio.Event()):
                pytest.fail("unsafe cache admitted")
        assert list(external.iterdir()) == []

    asyncio.run(run())


def test_repository_wide_inputs_ignore_build_artifacts_and_bound_reads(tmp_path):
    source = source_tree(tmp_path / "source")
    (source / ".gitignore").write_text(".build/\n")
    ignored = source / ".build/Package.swift"
    ignored.parent.mkdir()
    ignored.write_text("// ignored")
    key = dependency_cache.cache_key(source, "Xcode", "SDK")
    ignored.write_text("// still ignored")
    assert dependency_cache.cache_key(source, "Xcode", "SDK") == key
    project = source / "another-app/App.xcodeproj/project.pbxproj"
    project.parent.mkdir(parents=True)
    project.write_text("dependency declaration")
    assert dependency_cache.cache_key(source, "Xcode", "SDK") != key
    project.write_bytes(b"x" * (1024 * 1024 + 1))
    with pytest.raises(RuntimeError, match="size"):
        dependency_cache.cache_key(source, "Xcode", "SDK")
