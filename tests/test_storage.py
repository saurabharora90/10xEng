"""Real cache eviction boundaries, retention, locking, and preservation of user data."""

import asyncio
import os
import time

import pytest

from mobile_dev import dependency_cache, storage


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
