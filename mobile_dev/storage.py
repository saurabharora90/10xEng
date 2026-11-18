"""Reclaim only rebuildable dependency caches; preserve all recoverable session data."""

import argparse
import dataclasses
import fcntl
import json
import os
import re
import shutil
import stat
import time
from pathlib import Path

from mobile_dev import dependency_cache

GIB = 1024**3


@dataclasses.dataclass(frozen=True)
class Policy:
    cache_max_gib: int = 20
    cache_ttl_days: int = 14
    state_max_gib: int = 100
    min_free_gib: int = 10

    def __post_init__(self):
        for field in dataclasses.fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or not 1 <= value <= 10000:
                raise ValueError(f"{field.name} must be an integer from 1 to 10000")


DEFAULTS = dataclasses.asdict(Policy())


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


def maintain(state, policy, *, apply=False) -> dict:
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
        "--apply", action="store_true", help="Delete only inactive dependency caches"
    )
    args = parser.parse_args()
    print(json.dumps(maintain(args.state.resolve(), Policy(), apply=args.apply), indent=2))


if __name__ == "__main__":
    main()
