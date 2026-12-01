"""Process-group cleanup preserves command outcomes and stops surviving descendants."""

import json
import os
import signal
import subprocess
import sys
import time
from unittest.mock import Mock

import psutil
import pytest

from mobile_dev import supervisor


@pytest.mark.parametrize("code", [0, 7])
def test_supervisor_preserves_command_exit_code(code):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mobile_dev.supervisor",
            str(os.getpid()),
            json.dumps([sys.executable, "-c", f"raise SystemExit({code})"]),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == code, result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("ignore_term", [False, True])
def test_normal_command_exit_stops_surviving_descendant(ignore_term):
    child = (
        "import signal,time; "
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
        + "print('ready',flush=True); time.sleep(30)"
    )
    leader = (
        "import subprocess,sys; "
        f"p=subprocess.Popen([sys.executable,'-c',{child!r}],stdout=subprocess.PIPE,text=True); "
        "p.stdout.readline(); print(p.pid,flush=True)"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mobile_dev.supervisor",
            str(os.getpid()),
            json.dumps([sys.executable, "-c", leader]),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    pid = int(result.stdout.strip())
    try:
        assert result.returncode == 0, result.stderr
        # Signal delivery is asynchronous, especially for orphaned descendants.
        deadline = time.monotonic() + 3
        while True:
            try:
                status = psutil.Process(pid).status()
            except psutil.NoSuchProcess:
                break
            if status in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                break
            assert time.monotonic() < deadline, status
            time.sleep(0.01)
    finally:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_cleanup_reaps_terminated_leader_before_further_signals(monkeypatch):
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    signals = []
    original = os.killpg

    def send(pgid, signum):
        signals.append(signum)
        if signum == signal.SIGKILL:
            assert process.returncode == -signal.SIGTERM
        original(pgid, signum)

    monkeypatch.setattr(supervisor.os, "killpg", send)
    try:
        supervisor.cleanup(process)
        assert process.returncode == -signal.SIGTERM
        assert signals == [signal.SIGTERM, signal.SIGKILL]
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


@pytest.mark.parametrize("live", [False, True])
def test_permission_error_only_ignored_after_group_has_exited(monkeypatch, capsys, live):
    process = Mock(pid=123)
    monkeypatch.setattr(supervisor.os, "killpg", Mock(side_effect=PermissionError(1, "denied")))
    monkeypatch.setattr(supervisor, "live_group", lambda pgid: live)
    if live:
        with pytest.raises(PermissionError):
            supervisor.signal_group(process, signal.SIGKILL)
        assert not capsys.readouterr().err
    else:
        assert not supervisor.signal_group(process, signal.SIGKILL)
        assert json.loads(capsys.readouterr().err)["event"] == "command_cleanup_race"
    process.poll.assert_called_once()


def test_disappearing_group_is_already_clean(monkeypatch):
    monkeypatch.setattr(supervisor.os, "killpg", Mock(side_effect=ProcessLookupError))
    assert not supervisor.signal_group(Mock(pid=123), signal.SIGTERM)


def test_zombie_only_group_needs_no_signals(monkeypatch):
    member = Mock(pid=123)
    member.status.return_value = psutil.STATUS_ZOMBIE
    monkeypatch.setattr(supervisor.psutil, "process_iter", lambda: [member])
    monkeypatch.setattr(supervisor.os, "getpgid", lambda pid: 123)
    assert not supervisor.live_group(123)
