"""Stop a command's process group even when its owner disappears unexpectedly."""

import json
import os
import signal
import subprocess
import sys
import time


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
        try:
            os.killpg(process.pid, signal.SIGTERM)
            time.sleep(0.3)
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
    return process.returncode if not stopping and os.getppid() == parent else 130


if __name__ == "__main__":
    sys.exit(main())
