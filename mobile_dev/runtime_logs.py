"""Bound managed process output without changing the worker's PID or signals."""

import argparse
import codecs
import contextlib
import fcntl
import os
import select
import selectors
import stat
import subprocess
import sys
from pathlib import Path

from mobile_dev import job_logs, private_files


@contextlib.contextmanager
def writer(directory):
    """Serialize worker and scheduled-maintenance writers across processes."""
    private_files.private_directory(directory)
    descriptor = os.open(
        directory / "worker.log.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
    )
    with os.fdopen(descriptor, "ab") as lock:
        info = os.fstat(lock.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise RuntimeError("Runtime log lock must be owned, private, and regular")
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory / "worker.log"


def append(directory, text):
    with writer(directory) as path:
        job_logs.append(path, text)


def redirect(directory):
    """Redirect OS descriptors before exec; the sink never inherits service secrets."""
    directory = Path(directory)
    append(directory, "[managed process output started]\n")
    ready_read, ready_write = os.pipe()
    try:
        sink = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "mobile_dev.runtime_logs",
                "--directory",
                str(directory),
                "--parent",
                str(os.getpid()),
                "--ready",
                str(ready_write),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(ready_write,),
            start_new_session=True,
            cwd=Path(__file__).parents[1],
            env={"PATH": os.defpath, "PYTHONPATH": str(Path(__file__).parents[1])},
        )
    except BaseException:
        os.close(ready_read)
        raise
    finally:
        os.close(ready_write)
    try:
        readable, _, _ = select.select([ready_read], [], [], 5)
        if not readable or os.read(ready_read, 1) != b"1":
            sink.terminate()
            sink.wait(timeout=5)
            if sink.stdin:
                sink.stdin.close()
            raise RuntimeError("Runtime log writer did not start")
    finally:
        os.close(ready_read)
    assert sink.stdin is not None
    sys.stdout.flush()
    sys.stderr.flush()
    os.dup2(sink.stdin.fileno(), 1)
    os.dup2(sink.stdin.fileno(), 2)
    sink.stdin.close()


def consume(directory, parent, *, descriptor=0):
    """Drain bounded chunks; disk failures discard output rather than stop jobs."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    orphan_chunks = 16
    with selectors.DefaultSelector() as selector:
        selector.register(descriptor, selectors.EVENT_READ)
        while True:
            ready = selector.select(timeout=0.25)
            if ready:
                data = os.read(descriptor, 64 * 1024)
                text = decoder.decode(data, final=not data)
                try:
                    append(directory, text)
                except (OSError, RuntimeError, ValueError):
                    # Keep consuming even when storage is full or the path is unsafe.
                    pass
                if not data:
                    return
            if os.getppid() != parent:
                # Drain already-buffered output after a normal exit, but do not
                # live forever if a descendant kept the pipe open or keeps writing.
                orphan_chunks -= 1
                if not ready or orphan_chunks == 0:
                    return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--parent", type=int, required=True)
    parser.add_argument("--ready", type=int, required=True)
    args = parser.parse_args()
    if os.getppid() == args.parent:
        os.write(args.ready, b"1")
        os.close(args.ready)
        consume(args.directory, args.parent)


if __name__ == "__main__":
    main()
