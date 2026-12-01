"""Stop a command's process group even when its owner disappears unexpectedly."""

import json
import os
import signal
import subprocess
import sys
import time

import psutil


def live_group(pgid):
    """Exited, unreaped members do not need signals and can cause EPERM on macOS."""
    for member in psutil.process_iter():
        try:
            if os.getpgid(member.pid) == pgid and member.status() not in (
                psutil.STATUS_ZOMBIE,
                psutil.STATUS_DEAD,
            ):
                return True
        except (ProcessLookupError, psutil.NoSuchProcess):
            continue
    return False


def signal_group(process, signum):
    # Reap the direct child before signalling any surviving descendants.
    process.poll()
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        return False
    except PermissionError:
        if live_group(process.pid):
            raise
        print(
            json.dumps(
                {
                    "event": "command_cleanup_race",
                    "pid": process.pid,
                    "signal": int(signum),
                    "error_type": "PermissionError",
                }
            ),
            file=sys.stderr,
            flush=True,
        )
        return False
    return True


def cleanup(process):
    if signal_group(process, signal.SIGTERM):
        time.sleep(0.3)
        signal_group(process, signal.SIGKILL)
    process.wait()


def main():
    parent = int(sys.argv[1])
    # The owner can die before this interpreter finishes starting. Do not adopt
    # PID 1 or start work on behalf of an already-dead process.
    if os.getppid() != parent:
        return 130
    stopping = False

    def stop(_signal, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    process = subprocess.Popen(json.loads(sys.argv[2]), start_new_session=True)
    try:
        while process.poll() is None and not stopping and os.getppid() == parent:
            time.sleep(0.1)
    finally:
        # Descendants can outlive the command leader, including on a normal exit.
        cleanup(process)
    return process.returncode if not stopping and os.getppid() == parent else 130


if __name__ == "__main__":
    sys.exit(main())
