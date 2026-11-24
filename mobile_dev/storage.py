"""Reclaim rebuildable caches; preserve worktrees and recoverable session data."""

import argparse
import dataclasses
import fcntl
import json
import os
import plistlib
import re
import shutil
import stat
import time
import xml.parsers.expat
from pathlib import Path

from mobile_dev import dependency_cache, execution_journal

GIB = 1024**3


@dataclasses.dataclass(frozen=True)
class Policy:
    cache_max_gib: int = 20
    cache_ttl_days: int = 14
    state_max_gib: int = 100
    min_free_gib: int = 10
    build_cache_idle_days: int = 1

    def __post_init__(self):
        for field in dataclasses.fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or not 1 <= value <= 10000:
                raise ValueError(f"{field.name} must be an integer from 1 to 10000")


DEFAULTS = dataclasses.asdict(Policy())


def session_build_caches(*, derived_data=None):
    """Yield cache directories and recorded project/package paths, never following links."""
    root = (
        derived_data
        if derived_data is not None
        else Path.home() / "Library/Developer/Xcode/DerivedData"
    )
    if not root.exists():
        return
    if root.resolve() != root.absolute() or not root.is_dir():
        raise RuntimeError("Unsafe DerivedData cleanup path")
    for entry in root.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            continue
        info = entry / "info.plist"
        if info.is_symlink() or not info.is_file():
            continue
        try:
            metadata = plistlib.loads(info.read_bytes())
        except (
            plistlib.InvalidFileException,
            ValueError,
            OverflowError,
            xml.parsers.expat.ExpatError,
        ):
            continue
        if not isinstance(metadata, dict):
            continue
        workspace = metadata.get("WorkspacePath")
        if not isinstance(workspace, str):
            continue
        project = Path(workspace)
        if ".." in project.parts or not project.is_absolute():
            continue
        yield entry, project


def remove_session_build_caches(source, *, derived_data=None):
    """Remove only an expired worktree's Xcode project and Swift package build caches."""
    deleted = []
    for entry, project in session_build_caches(derived_data=derived_data):
        if project.is_relative_to(source.absolute()):
            shutil.rmtree(entry)
            deleted.append(entry.name)
    return deleted


def idle_build_caches(state, policy, protected, *, derived_data=None):
    """Oldest-first caches belonging to older idle sessions in this installation only."""
    entries = []
    for entry, project in session_build_caches(derived_data=derived_data):
        if not project.is_relative_to(state):
            continue
        relative = project.relative_to(state)
        if (
            len(relative.parts) < 2
            or not re.fullmatch(r"[a-f0-9]{32}", relative.parts[0])
            or relative.parts[1] != "source"
            or relative.parts[0] in protected
        ):
            continue
        session = state / relative.parts[0]
        if session.is_symlink() or not session.is_dir() or (session / "source").is_symlink():
            continue
        # Job logs and metadata refresh on resumed turns, even when a task does not build.
        used = max(
            entry.stat().st_mtime,
            (entry / "info.plist").stat().st_mtime,
            session.stat().st_mtime,
            *(p.lstat().st_mtime for p in session.iterdir() if p.is_file()),
        )
        if time.time() - used >= policy.build_cache_idle_days * 86400:
            entries.append((used, entry))
    return sorted(entries)


def tree_bytes(path):
    """Logical file bytes, including links themselves but never their targets."""
    total = 0

    def failed(error):
        raise error

    for directory, names, files in os.walk(path, followlinks=False, onerror=failed):
        for name in [*names, *files]:
            item = Path(directory) / name
            try:
                info = item.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(info.st_mode):
                total += info.st_size
    return total


def maintain(state, policy, *, apply=False, protected=(), derived_data=None) -> dict:
    """Run only between jobs; cache locks exclude live builds and other maintenance."""
    root = state / "dependency-cache"
    dependency_cache.private_directory(root)
    entries = []
    for entry in root.iterdir():
        if re.fullmatch("[a-f0-9]{64}", entry.name):
            info = entry.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise RuntimeError("Unsafe dependency cache entry; storage maintenance stopped")
            entries.append((info.st_mtime, entry, (info.st_dev, info.st_ino)))
    cache_bytes = tree_bytes(root)
    state_bytes = tree_bytes(state)
    free = shutil.disk_usage(state).free
    deleted, candidates, busy = [], [], []
    for used, entry, identity in sorted(entries):
        expired = time.time() - used > policy.cache_ttl_days * 86400
        pressure = (
            cache_bytes > policy.cache_max_gib * GIB
            or state_bytes > policy.state_max_gib * GIB
            or free < policy.min_free_gib * GIB
        )
        if not expired and not pressure:
            continue
        candidates.append(entry.name)
        if not apply:
            continue
        descriptor = os.open(
            root / (entry.name + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "a") as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise RuntimeError("Unsafe dependency cache lock; storage maintenance stopped")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                busy.append(entry.name)
                continue
            # A build may have used this entry while the size scan was running.
            try:
                current = entry.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != identity:
                raise RuntimeError("Dependency cache changed during maintenance")
            pressure = (
                cache_bytes > policy.cache_max_gib * GIB
                or state_bytes > policy.state_max_gib * GIB
                or free < policy.min_free_gib * GIB
            )
            if not pressure and time.time() - current.st_mtime <= policy.cache_ttl_days * 86400:
                continue
            shutil.rmtree(entry)
            deleted.append(entry.name)
            cache_bytes = tree_bytes(root)
            state_bytes = tree_bytes(state)
            free = shutil.disk_usage(state).free
    if free < policy.min_free_gib * GIB:
        for _used, entry in idle_build_caches(state, policy, protected, derived_data=derived_data):
            candidates.append("DerivedData/" + entry.name)
            if not apply:
                continue
            shutil.rmtree(entry)
            deleted.append("DerivedData/" + entry.name)
            free = shutil.disk_usage(state).free
            if free >= policy.min_free_gib * GIB:
                break
    ready = (
        cache_bytes <= policy.cache_max_gib * GIB
        and state_bytes <= policy.state_max_gib * GIB
        and free >= policy.min_free_gib * GIB
    )
    return dict(
        ready=ready,
        state_bytes=state_bytes,
        cache_bytes=cache_bytes,
        free_bytes=free,
        candidates=candidates,
        deleted=deleted,
        busy=busy,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument(
        "--apply", action="store_true", help="Delete inactive dependency and older build caches"
    )
    args = parser.parse_args()
    # The worker already holds this lock while calling maintain() between jobs. Standalone
    # cleanup must not race a running worker's builds, previews or session expiry.
    with (args.state / "worker.lock").open("a") as lock:
        if args.apply:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = args.state.resolve()
        protected = execution_journal.Journal(state).protected_sessions()
        print(
            json.dumps(maintain(state, Policy(), apply=args.apply, protected=protected), indent=2)
        )


if __name__ == "__main__":
    main()
