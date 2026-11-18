"""Login-shell tool discovery without inheriting the operator's other environment values."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mobile_dev import installed_worker


def test_login_shell_path_reads_zprofile_and_zshrc(tmp_path, monkeypatch):
    if not Path("/bin/zsh").exists():
        pytest.skip("Requires zsh")
    monkeypatch.setattr(
        installed_worker.pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_shell="/bin/zsh", pw_dir=str(tmp_path), pw_name="operator"),
    )
    monkeypatch.setenv("MOBILE_DEV_UI_TOKEN", "must-not-reach-shell")
    (tmp_path / ".zprofile").write_text('export PATH="/profile-tools:/usr/bin:/bin"\n')
    (tmp_path / ".zshrc").write_text(
        'echo "startup noise"\n'
        'test -z "$MOBILE_DEV_UI_TOKEN" || exit 1\n'
        'export PATH="/interactive-tools:$PATH"\n'
        'export OTHER_SETTING="not-imported"\n'
    )
    assert installed_worker.login_shell_path() == "/interactive-tools:/profile-tools:/usr/bin:/bin"
    assert "OTHER_SETTING" not in installed_worker.os.environ


@pytest.mark.parametrize(
    "failure",
    [
        OSError("missing shell"),
        subprocess.TimeoutExpired("shell", 10),
        subprocess.CalledProcessError(1, "shell"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid shell startup output"),
    ],
)
def test_login_shell_failure_falls_back(monkeypatch, caplog, failure):
    def run(*args, **kwargs):
        assert kwargs["timeout"] == 10
        assert kwargs["stdin"] == subprocess.DEVNULL
        raise failure

    monkeypatch.setattr(installed_worker.subprocess, "run", run)
    assert installed_worker.login_shell_path() is None
    assert "using worker defaults" in caplog.text


def test_login_shell_without_path_marker_falls_back(monkeypatch):
    monkeypatch.setattr(
        installed_worker.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout="startup output only\n"),
    )
    assert installed_worker.login_shell_path() is None
