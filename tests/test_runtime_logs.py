"""Exercise real descriptor redirection, rotation, and logging-failure isolation."""

import functools
import json
import os
import subprocess
import sys
import threading
import time

import pytest

from mobile_dev import job_logs, runtime_logs


def test_runtime_rotation_bounds_legacy_and_new_output(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir(mode=0o700)
    (logs / "worker.log").write_text("old" * 1000)
    monkeypatch.setattr(job_logs, "append", functools.partial(job_logs.append, max_bytes=256))
    for number in range(20):
        runtime_logs.append(logs, "é" * 140 + str(number))
    segments = sorted(logs.glob("worker.log*"))
    assert len(segments) == 4  # Three bounded segments and their lock.
    for path in segments:
        assert path.stat().st_mode & 0o777 == 0o600
        if path.suffix != ".lock":
            assert path.stat().st_size <= 256
            path.read_text(encoding="utf-8")
    assert "19" in (logs / "worker.log").read_text()


def test_sink_discards_on_write_failure_and_preserves_split_utf8(tmp_path, monkeypatch):
    reader, writer = os.pipe()
    records = []

    def append(_directory, text):
        records.append(text)
        raise OSError("disk full")

    monkeypatch.setattr(runtime_logs, "append", append)
    thread = threading.Thread(
        target=runtime_logs.consume,
        args=(tmp_path, os.getppid()),
        kwargs={"descriptor": reader},
    )
    thread.start()
    try:
        os.write(writer, b"\xc3")
        time.sleep(0.02)
        os.write(writer, b"\xa9" + "é".encode() * 100_000)
    finally:
        os.close(writer)
    thread.join(timeout=5)
    os.close(reader)
    assert not thread.is_alive()
    assert "".join(records) == "é" * 100_001


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_runtime_writer_rejects_links_without_changing_target(tmp_path, link):
    logs = tmp_path / "logs"
    logs.mkdir(mode=0o700)
    target = tmp_path / "preserved"
    target.write_text("preserve")
    path = logs / "worker.log.lock"
    if link == "symlink":
        path.symlink_to(target)
    else:
        os.link(target, path)
    with pytest.raises((OSError, RuntimeError)):
        runtime_logs.append(logs, "new output")
    assert target.read_text() == "preserve"


def test_exec_preserves_pid_and_captures_raw_stdout_stderr_and_traceback(tmp_path):
    logs = tmp_path / "logs"
    expected = tmp_path / "pid"
    code = r"""
import os,sys
from pathlib import Path
from mobile_dev import runtime_logs
logs, expected = sys.argv[1:]
Path(expected).write_text(str(os.getpid()))
runtime_logs.redirect(Path(logs))
program = 'import os; print(os.getpid(), flush=True); os.write(1,b"raw stdout\\n"); os.write(2,b"raw stderr\\n"); raise RuntimeError("startup probe")'
os.execve(sys.executable,[sys.executable,'-c',program],os.environ)
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(logs), str(expected)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1 and result.stdout == result.stderr == ""
    deadline = time.monotonic() + 5
    text = ""
    while time.monotonic() < deadline:
        text = (logs / "worker.log").read_text()
        if "RuntimeError: startup probe" in text:
            break
        time.sleep(0.02)
    assert expected.read_text() in text
    assert "raw stdout\nraw stderr\n" in text
    assert "RuntimeError: startup probe" in text


def test_redirect_sink_receives_no_service_environment(tmp_path, monkeypatch):
    calls = []
    original = subprocess.Popen
    monkeypatch.setenv("MOBILE_DEV_WORKER_TOKEN", "private-worker-token")

    def start(*args, **kwargs):
        calls.append(kwargs["env"])
        # Do not redirect this pytest process's descriptors.
        raise OSError("test launch failure")

    monkeypatch.setattr(runtime_logs.subprocess, "Popen", start)
    with pytest.raises(OSError, match="test launch failure"):
        runtime_logs.redirect(tmp_path / "logs")
    assert len(calls) == 1
    assert set(calls[0]) == {"PATH", "PYTHONPATH"}
    assert "private-worker-token" not in json.dumps(calls)
    monkeypatch.setattr(runtime_logs.subprocess, "Popen", original)


def test_process_writers_serialize_complete_records(tmp_path):
    logs = tmp_path / "logs"
    code = """
import json,sys
from pathlib import Path
from mobile_dev import runtime_logs
for number in range(100):
 runtime_logs.append(Path(sys.argv[1]),json.dumps([sys.argv[2],number])+"\\n")
"""
    children = [
        subprocess.Popen([sys.executable, "-c", code, str(logs), name])
        for name in ("worker", "cleanup")
    ]
    try:
        assert all(child.wait(timeout=10) == 0 for child in children)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
    rows = [tuple(json.loads(line)) for line in (logs / "worker.log").read_text().splitlines()]
    assert len(rows) == 200
    assert set(rows) == {(name, number) for name in ("worker", "cleanup") for number in range(100)}


def test_failed_sink_startup_rejects_redirection_without_hanging(tmp_path, monkeypatch):
    original = subprocess.Popen
    children = []

    def start(_argv, **kwargs):
        child = original([sys.executable, "-c", "raise SystemExit(1)"], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(runtime_logs.subprocess, "Popen", start)
    with pytest.raises(RuntimeError, match="did not start"):
        runtime_logs.redirect(tmp_path / "logs")
    assert children[0].poll() == 1 and children[0].stdin.closed


def test_sink_exits_when_parent_disappears_even_if_pipe_is_held(tmp_path):
    reader, writer = os.pipe()
    thread = threading.Thread(
        target=runtime_logs.consume, args=(tmp_path, -1), kwargs={"descriptor": reader}
    )
    try:
        thread.start()
        thread.join(timeout=2)
        assert not thread.is_alive()
    finally:
        os.close(writer)
        thread.join(timeout=2)
        os.close(reader)


def test_raw_descriptor_output_remains_bounded_and_keeps_latest_tail(tmp_path):
    logs = tmp_path / "logs"
    code = """
import os,sys
from pathlib import Path
from mobile_dev import runtime_logs
runtime_logs.redirect(Path(sys.argv[1]))
chunk=b'x'*65536
for _ in range(900):
 os.write(1,chunk)
os.write(2,b'LATEST_RUNTIME_OUTPUT')
"""
    result = subprocess.run([sys.executable, "-c", code, str(logs)], timeout=30)
    assert result.returncode == 0
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if (logs / "worker.log").read_bytes().endswith(b"LATEST_RUNTIME_OUTPUT"):
            break
        time.sleep(0.02)
    segments = [logs / ("worker.log" + (f".{i}" if i else "")) for i in range(3)]
    assert all(path.stat().st_size <= job_logs.MAX_BYTES for path in segments)
    assert (logs / "worker.log").read_bytes().endswith(b"LATEST_RUNTIME_OUTPUT")
