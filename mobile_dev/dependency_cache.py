"""Versioned SwiftPM downloads shared by worktrees, with crash-safe writer locks."""

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import platform
import re
import stat
import subprocess
from pathlib import Path


def cache_key(source, toolchain, sdk, repository_environment=None):
    """Exclude application source; dependency and toolchain changes get a new cache."""
    source = source.resolve()
    environment = {
        key: value for key, value in os.environ.items() if key in ("PATH", "HOME", "TMPDIR", "LANG")
    }
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        names = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
                "-z",
            ],
            cwd=source,
            env=environment,
            check=True,
            capture_output=True,
            timeout=30,
        ).stdout
    except (subprocess.SubprocessError, OSError) as error:
        raise RuntimeError("Cannot discover repository dependency inputs") from error
    inputs = {}
    total = 0
    for name in sorted(set(names.split(b"\0")) - {b""}):
        relative = Path(os.fsdecode(name))
        if not (
            relative.name == "Package.resolved"
            or (relative.name.startswith("Package") and relative.suffix == ".swift")
            or (relative.name == "project.pbxproj" and relative.parent.suffix == ".xcodeproj")
        ):
            continue
        path = source / relative
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or any(
                (source / Path(*relative.parts[:index])).is_symlink()
                for index in range(1, len(relative.parts) + 1)
            )
        ):
            raise RuntimeError("Dependency manifests and lockfiles cannot use symlinks")
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                raise RuntimeError("Dependency inputs must be regular files")
            with path.open("rb") as stream:
                data = stream.read(1024 * 1024 + 1)
        except FileNotFoundError:
            continue
        total += len(data)
        if len(data) > 1024 * 1024 or total > 16 * 1024 * 1024:
            raise RuntimeError("Dependency input size exceeds cache identity limits")
        inputs[str(relative)] = hashlib.sha256(data).hexdigest()
    identity = {
        "version": 3,
        "platform": "iphonesimulator",
        "architecture": platform.machine(),
        "toolchain": toolchain.strip(),
        "sdk": sdk.strip(),
        "dependencies": inputs,
        "repository_environment": repository_environment or {},
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("Dependency cache directories must be owned, private, and not symlinks")


@contextlib.asynccontextmanager
async def acquire(root, key, stop):
    """Keep the descriptor inherited by build supervisors until their children stop."""
    if not re.fullmatch(r"[a-f0-9]{64}", key):
        raise ValueError("Invalid dependency cache identity")
    private_directory(root)
    descriptor = os.open(root / f"{key}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("Dependency cache lock must be owned, private, and regular")
        while True:
            if stop.is_set():
                raise RuntimeError("Execution stopped while waiting for dependency cache")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.1)
        directory = root / key
        private_directory(directory)
        os.utime(directory, None, follow_symlinks=False)
        try:
            yield directory, lock.fileno()
        finally:
            os.utime(directory, None, follow_symlinks=False)
