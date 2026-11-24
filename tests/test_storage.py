"""Real cache eviction boundaries, retention, locking, and preservation of user data."""

import asyncio
import fcntl
import json
import os
import plistlib
import sys
import time

import pytest

from mobile_dev import dependency_cache, execution_journal, storage


def entry(state, name, age=0):
    root = state / "dependency-cache"
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / (name * 64)
    path.mkdir(mode=0o700)
    (path / "dependency").write_bytes(b"rebuildable")
    used = time.time() - age * 86400
    os.utime(path, (used, used))
    return path


def policy():
    return storage.Policy(min_free_gib=1)


def test_age_cleanup_preserves_every_session_and_pending_proof(tmp_path):
    old, recent = entry(tmp_path, "a", 20), entry(tmp_path, "b", 1)
    session = tmp_path / ("c" * 32)
    for name in [
        "source/unfinished.swift",
        "proofs/job/before.mp4",
        "claude/conversation.json",
        "session.json",
        "old-job.log",
    ]:
        path = session / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("preserve")
    report = storage.maintain(tmp_path, policy())
    assert old.exists() and report["deleted"] == []
    assert report["candidates"] == [old.name]
    result = storage.maintain(tmp_path, policy(), apply=True)
    assert result["deleted"] == [old.name] and not old.exists() and recent.exists()
    files = [path for path in session.rglob("*") if path.is_file()]
    assert len(files) == 5
    assert all(path.read_text() == "preserve" for path in files)
    assert (old.parent / (old.name + ".lock")).is_file()


def test_cache_quota_evicts_oldest_first_and_state_pressure_preserves_work(tmp_path, monkeypatch):
    # Byte-scale limits exercise real files without creating multi-GiB fixtures.
    monkeypatch.setattr(storage, "GIB", 10)
    a, b = entry(tmp_path, "a", 2), entry(tmp_path, "b", 1)
    result = storage.maintain(tmp_path, storage.Policy(cache_max_gib=2), apply=True)
    assert result["deleted"] == [a.name] and b.exists() and result["ready"]
    session = tmp_path / ("c" * 32)
    session.mkdir()
    (session / "unfinished").write_bytes(b"x" * 1200)
    result = storage.maintain(tmp_path, storage.Policy(), apply=True)
    assert result["deleted"] == [b.name] and not result["ready"]
    assert (session / "unfinished").stat().st_size == 1200


def test_live_cache_lock_is_never_stolen_and_successful_use_refreshes_age(tmp_path):
    async def run():
        path = entry(tmp_path, "a", 20)
        async with dependency_cache.acquire(path.parent, path.name, asyncio.Event()):
            used = time.time() - 20 * 86400
            os.utime(path, (used, used))
            report = await asyncio.to_thread(storage.maintain, tmp_path, policy(), apply=True)
            assert report["busy"] == [path.name] and path.exists()
        assert time.time() - path.stat().st_mtime < 2
        assert storage.maintain(tmp_path, policy(), apply=True)["deleted"] == []

    asyncio.run(run())


def test_symlinks_do_not_escape_cleanup_or_usage_scan(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    (external / "keep").write_text("safe")
    state = tmp_path / "state"
    state.mkdir()
    path = entry(state, "a", 20)
    (path / "link").symlink_to(external, target_is_directory=True)
    storage.maintain(state, policy(), apply=True)
    assert (external / "keep").read_text() == "safe"
    (state / "dependency-cache" / ("b" * 64)).symlink_to(external, target_is_directory=True)
    with pytest.raises(RuntimeError, match="Unsafe"):
        storage.maintain(state, policy(), apply=True)


@pytest.mark.parametrize("value", [0, -1, True, "20", 10001])
def test_invalid_policy_is_rejected(value):
    with pytest.raises(ValueError):
        storage.Policy(cache_max_gib=value)


def build_cache(root, name, workspace=None):
    path = root / name
    path.mkdir(parents=True)
    (path / "Build").mkdir()
    (path / "Build/product").write_bytes(b"rebuildable")
    if workspace is not None:
        (path / "info.plist").write_bytes(plistlib.dumps({"WorkspacePath": str(workspace)}))
    return path


def test_expired_worktree_caches_include_project_and_package_but_not_other_sessions(tmp_path):
    source = tmp_path / "state/session/source"
    root = tmp_path / "DerivedData"
    project = build_cache(root, "App-project", source / "apps/App.xcodeproj")
    package = build_cache(root, "Library-package", source / "libs/Library")
    other = build_cache(root, "App-other", tmp_path / "state/other/source/apps/App.xcodeproj")
    near = build_cache(root, "App-prefix", source.with_name("source-other") / "App.xcodeproj")
    shared = build_cache(root, "ModuleCache.noindex")
    assert set(storage.remove_session_build_caches(source, derived_data=root)) == {
        project.name,
        package.name,
    }
    assert not project.exists() and not package.exists()
    assert all(path.exists() for path in (other, near, shared))
    # Cleanup retries after worktree removal must also be safe and idempotent.
    assert storage.remove_session_build_caches(source, derived_data=root) == []


def test_build_cache_cleanup_preserves_invalid_metadata_and_symlinks(tmp_path):
    source = tmp_path / "state/session/source"
    root = tmp_path / "DerivedData"
    external = build_cache(tmp_path / "elsewhere", "App", source / "App.xcodeproj")
    root.mkdir()
    (root / "linked").symlink_to(external, target_is_directory=True)
    metadata_link = build_cache(root, "metadata-link")
    (metadata_link / "info.plist").symlink_to(external / "info.plist")
    for name, value in (
        ("malformed", b"not a plist"),
        ("broken-xml", b'<?xml version="1.0"?><plist><dict>'),
        ("array", plistlib.dumps([])),
    ):
        path = build_cache(root, name)
        (path / "info.plist").write_bytes(value)
    build_cache(root, "escape", str(source / "../other/App.xcodeproj"))
    assert storage.remove_session_build_caches(source, derived_data=root) == []
    assert (external / "Build/product").exists()
    assert len(list(root.iterdir())) == 6
    linked_root = tmp_path / "linked-root"
    linked_root.symlink_to(root, target_is_directory=True)
    with pytest.raises(RuntimeError, match="Unsafe DerivedData"):
        storage.remove_session_build_caches(source, derived_data=linked_root)


def test_build_cache_cleanup_failure_is_retryable(tmp_path, monkeypatch):
    source = tmp_path / "state/session/source"
    root = tmp_path / "DerivedData"
    path = build_cache(root, "App", source / "App.xcodeproj")
    remove = storage.shutil.rmtree

    def denied(_path):
        raise PermissionError("busy")

    monkeypatch.setattr(storage.shutil, "rmtree", denied)
    with pytest.raises(PermissionError):
        storage.remove_session_build_caches(source, derived_data=root)
    assert path.exists()
    monkeypatch.setattr(storage.shutil, "rmtree", remove)
    assert storage.remove_session_build_caches(source, derived_data=root) == [path.name]


def test_disk_pressure_reclaims_oldest_idle_build_only_until_space_recovers(tmp_path, monkeypatch):
    state, root = tmp_path / "state", tmp_path / "DerivedData"
    state.mkdir()
    caches = []
    for number, age in enumerate((5, 3, 4, 0)):
        session = state / (str(number) * 32)
        source = session / "source"
        source.mkdir(parents=True)
        (source / "uncommitted.swift").write_text("preserve changes")
        workspace = source if number == 0 else source / "App.xcodeproj"
        cache = build_cache(root, "App-" + str(number), workspace)
        used = time.time() - age * 86400
        for path in (session, cache, cache / "info.plist"):
            os.utime(path, (used, used))
        caches.append(cache)
    other = build_cache(root, "Unrelated", tmp_path / "other/App.xcodeproj")
    shared = build_cache(root, "ModuleCache.noindex")
    protected = {"2" * 32}
    monkeypatch.setattr(
        storage.shutil,
        "disk_usage",
        lambda _: type("Usage", (), {"free": 0 if caches[0].exists() else 20 * storage.GIB})(),
    )
    report = storage.maintain(state, policy(), protected=protected, derived_data=root)
    assert report["candidates"] == ["DerivedData/App-0", "DerivedData/App-1"]
    assert all(cache.exists() for cache in caches)
    report = storage.maintain(state, policy(), apply=True, protected=protected, derived_data=root)
    assert report["ready"] and report["deleted"] == ["DerivedData/App-0"]
    assert all(cache.exists() for cache in [*caches[1:], other, shared])
    assert len(list(state.glob("*/source/uncommitted.swift"))) == 4


def test_build_caches_are_preserved_without_pressure_and_after_recent_session_activity(
    tmp_path, monkeypatch
):
    state, root = tmp_path / "state", tmp_path / "DerivedData"
    session = state / ("a" * 32)
    source = session / "source"
    source.mkdir(parents=True)
    cache = build_cache(root, "App", source / "App.xcodeproj")
    old = time.time() - 30 * 86400
    for path in (session, cache, cache / "info.plist"):
        os.utime(path, (old, old))
    monkeypatch.setattr(
        storage.shutil, "disk_usage", lambda _: type("Usage", (), {"free": 20 * storage.GIB})()
    )
    assert storage.maintain(state, policy(), apply=True, derived_data=root)["deleted"] == []
    (session / "latest.log").write_text("resumed today")
    os.utime(session, (old, old))
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: type("Usage", (), {"free": 0})())
    report = storage.maintain(state, policy(), apply=True, derived_data=root)
    assert report["deleted"] == [] and not report["ready"] and cache.exists()


def test_standalone_cleanup_cannot_race_a_running_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["storage", "--state", str(tmp_path), "--apply"])
    with (tmp_path / "worker.lock").open("w") as worker_lock:
        fcntl.flock(worker_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            storage.main()
    assert not (tmp_path / "dependency-cache").exists()


def test_standalone_cleanup_preserves_sessions_awaiting_recovery(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    session = state / ("a" * 32)
    source = session / "source"
    source.mkdir(parents=True)
    home = tmp_path / "home"
    root = home / "Library/Developer/Xcode/DerivedData"
    cache = build_cache(root, "App", source / "App.xcodeproj")
    old = time.time() - 30 * 86400
    for path in (session, cache, cache / "info.plist"):
        os.utime(path, (old, old))
    journal = execution_journal.Journal(state)
    job = {key: "test" for key in execution_journal.IDENTITY}
    job.update(id="b" * 32, session=session.name, state="assigned")
    journal.prepare(job, "c" * 32)
    journal.transition(job, "executing")
    monkeypatch.setattr(storage.Path, "home", lambda: home)
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: type("Usage", (), {"free": 0})())
    monkeypatch.setattr(sys, "argv", ["storage", "--state", str(state), "--apply"])
    storage.main()
    report = json.loads(capsys.readouterr().out)
    assert report["deleted"] == [] and not report["ready"]
    assert cache.exists() and journal.protected_sessions() == {session.name}
