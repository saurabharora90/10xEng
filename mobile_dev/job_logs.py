"""Bounded recent execution output; never used for agent history or proof files."""

import argparse
import json
import os
import re
import stat
import threading
import time
from pathlib import Path

from mobile_dev import private_files

MAX_BYTES = 16 * 1024 * 1024
BACKUPS = 2
LOCK = threading.Lock()
RETENTION_DAYS = 21
IDENTIFIER = re.compile(r"[a-f0-9]{32}")


def completed(root, session, job, state):
    """Mark execution output eligible only after the coordinator confirms finish."""
    if not IDENTIFIER.fullmatch(session) or not IDENTIFIER.fullmatch(job):
        raise ValueError("Invalid completed-job identifier")
    if state not in ("succeeded", "failed", "cancelled"):
        raise ValueError("Only terminal jobs have expiring execution logs")
    private_files.save_private(
        root / session / (job + ".log.complete"),
        json.dumps({"finished_at": time.time(), "state": state}),
        replace=True,
    )


def prune(root, *, now=None):
    """Remove only confirmed completed-job logs older than 21 days.

    Unmarked legacy logs, interrupted/unconfirmed jobs, conversation files,
    recordings and worktrees are deliberately outside this policy.
    """
    now = time.time() if now is None else now
    removed = 0
    for directory in root.iterdir():
        if not IDENTIFIER.fullmatch(directory.name) or directory.is_symlink():
            continue
        if not directory.is_dir() or directory.stat().st_uid != os.getuid():
            continue
        for marker in directory.glob("*.log.complete"):
            job = marker.name.removesuffix(".log.complete")
            if not IDENTIFIER.fullmatch(job):
                continue
            try:
                info = marker.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024:
                    continue
                record = json.loads(private_files.read_private(marker))
                finished = record.get("finished_at")
                if (
                    record.get("state") not in ("succeeded", "failed", "cancelled")
                    or type(finished) not in (int, float)
                    or not 0 < finished <= now - RETENTION_DAYS * 86400
                ):
                    continue
                paths = [
                    directory / (job + ".log" + (f".{index}" if index else ""))
                    for index in range(BACKUPS + 1)
                ]
                existing = []
                for path in paths:
                    try:
                        info = path.lstat()
                    except FileNotFoundError:
                        continue
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_uid != os.getuid()
                        or info.st_nlink != 1
                        or info.st_mtime > finished
                    ):
                        break
                    existing.append(path)
                else:
                    for path in existing:
                        path.unlink()
                        removed += 1
                    marker.unlink()
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
                # Unknown or unsafe state is preserved, never guessed disposable.
                continue
    return removed


def append(path, text, *, max_bytes=MAX_BYTES):
    """Keep at most three UTF-8 log segments under the worker's single-writer lock.

    Oversized legacy segments and individual writes retain their most recent
    bytes. Errors propagate to callers, which decide whether output is best effort.
    Call only for worker-owned execution logs, never conversation/proof files.
    """
    if max_bytes < 128:
        raise ValueError("Log segment limit must be at least 128 bytes")
    data = text.encode("utf-8", errors="replace")
    if not data:
        return
    marker = b"[earlier execution output omitted]\n"

    def tail(value):
        return marker + value[-(max_bytes - len(marker)) :].decode("utf-8", errors="ignore").encode(
            "utf-8"
        )

    if len(data) > max_bytes:
        data = tail(data)
    paths = [path, *(path.with_name(f"{path.name}.{index}") for index in range(1, BACKUPS + 1))]

    def validate(info):
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise RuntimeError("Execution logs must be owned regular files without links")

    with LOCK:
        # Inspect every destination before rotating or writing any file. In
        # particular, never follow a symlink or truncate a hard-linked file.
        for candidate in paths:
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                continue
            validate(info)
        for candidate in paths:
            if not candidate.exists():
                continue
            descriptor = os.open(candidate, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "r+b") as stream:
                validate(os.fstat(stream.fileno()))
                os.fchmod(stream.fileno(), 0o600)
                if os.fstat(stream.fileno()).st_size > max_bytes:
                    stream.seek(-(max_bytes - len(marker)), os.SEEK_END)
                    recent = tail(stream.read())
                    stream.seek(0)
                    stream.write(recent)
                    stream.truncate()
        if path.exists() and path.stat().st_size + len(data) > max_bytes:
            for index in range(BACKUPS, 0, -1):
                if paths[index - 1].exists():
                    paths[index - 1].replace(paths[index])
        descriptor = os.open(
            path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
        with os.fdopen(descriptor, "ab") as stream:
            validate(os.fstat(stream.fileno()))
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--log-directory", type=Path)
    args = parser.parse_args()
    if args.log_directory:
        # Optional startup dependency: the sink itself imports the rotation code above.
        from mobile_dev import runtime_logs

        runtime_logs.redirect(args.log_directory)
    if args.state.is_symlink():
        parser.error("State directory cannot be a symlink")
    with private_files.private_lock(args.state):
        print(json.dumps({"removed_log_segments": prune(args.state)}))


if __name__ == "__main__":
    main()
