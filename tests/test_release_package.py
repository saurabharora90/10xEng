"""Exercise the actual generic archives built for CI and release publication."""

import json
import os
import re
import subprocess
import sys
import tarfile

import pytest


def unpack(variable, directory):
    path = os.environ.get(variable)
    if not path:
        pytest.skip(f"Set {variable} to the distribution archive")
    with tarfile.open(path) as archive:
        archive.extractall(directory, filter="data")


def test_worker_archive_can_bootstrap_its_python_environment(tmp_path):
    unpack("MOBILE_DEV_TEST_WORKER_ARCHIVE", tmp_path)
    assert not (tmp_path / "bootstrap-defaults.json").exists()
    assert (
        json.loads((tmp_path / "repository-config.json").read_text())["repository"]
        == "example/mobile-app"
    )
    assert (tmp_path / "bootstrap-mac.sh").stat().st_mode & 0o111
    for path in (
        ".agents/skills/build-and-audit/SKILL.md",
        ".agents/skills/xcodebuildmcp-cli/SKILL.md",
        "native/readiness-app.swift",
        "native/build-audio.sh",
        "bootstrap-defaults.example.json",
    ):
        assert (tmp_path / path).is_file()
    environment = dict(os.environ)
    environment.pop("UV_PROJECT_ENVIRONMENT", None)
    environment.pop("PYTHONPATH", None)
    result = subprocess.run(
        [
            "uv",
            "run",
            "--frozen",
            "--no-dev",
            "--python",
            sys.executable,
            "python",
            "-m",
            "mobile_dev.bootstrap",
            "--help",
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "package" in result.stdout and "install" in result.stdout


def test_setup_archive_can_resolve_the_released_compose_image(tmp_path):
    unpack("MOBILE_DEV_TEST_SETUP_ARCHIVE", tmp_path)
    assert not any(path.name.startswith("._") for path in tmp_path.rglob("*"))
    for path in ("README.md", "RUNBOOK.md", "docs/SETUP.md", "repository-config.json"):
        assert (tmp_path / path).is_file()
    for document in [
        tmp_path / "README.md",
        tmp_path / "RUNBOOK.md",
        *(tmp_path / "docs").glob("*.md"),
    ]:
        for target in re.findall(r"\]\(([^)]+)\)", document.read_text()):
            if not target.startswith(("https://", "http://", "#")):
                assert (document.parent / target.split("#")[0]).exists(), (document.name, target)
    assert not list(tmp_path.rglob(".env"))
    (tmp_path / ".env").write_text("MOBILE_DEV_UI_TOKEN=synthetic-release-test\n")
    image = "ghcr.io/example/10xeng@sha256:" + "a" * 64
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            "compose.yaml",
            "-f",
            "compose.release.yaml",
            "config",
            "--images",
        ],
        cwd=tmp_path,
        env=dict(os.environ, TENXENG_IMAGE=image),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert image in result.stdout.splitlines()
