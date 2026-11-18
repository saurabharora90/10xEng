"""Operator-owned repository preparation inputs and non-secret build settings."""

import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

from mobile_dev import supervisor

RESERVED = {
    "HOME",
    "PATH",
    "TMPDIR",
    "LANG",
    "DEVELOPER_DIR",
    "SDKROOT",
    "PYTHONPATH",
    "PYTHONHOME",
    "DISABLE_AUTOUPDATER",
    "XCODEBUILDMCP_AXE_PATH",
}
RESERVED_PREFIXES = (
    "MOBILE_DEV_",
    "GOOGLE_",
    "CLOUDSDK_",
    "GH_",
    "GITHUB_",
    "GIT_",
    "CLAUDE_",
    "ANTHROPIC_",
    "CODEX_",
    "OPENAI_",
    "UV_",
    "NPM_",
    "DYLD_",
    "LD_",
)


@contextlib.contextmanager
def artifact_environment(env):
    """Route preparation-only GCS downloads through the existing artifact reader."""
    with tempfile.TemporaryDirectory(prefix="mobile-dev-preparation-") as directory:
        adapter = Path(directory) / "gcloud"
        adapter.write_text(
            "#!/bin/sh\n"
            'if [ "$#" -ne 4 ] || [ "$1" != storage ] || [ "$2" != cp ]; then\n'
            '  echo "Repository preparation supports only gcloud storage cp URI FILE" >&2\n'
            "  exit 2\n"
            "fi\n"
            f'exec {shlex.quote(sys.executable)} -m mobile_dev.cloud_read "$3" "$4"\n'
        )
        adapter.chmod(0o700)
        yield {
            **env,
            "PATH": directory + os.pathsep + env.get("PATH", os.defpath),
            "PYTHONPATH": str(Path(__file__).parent.parent),
        }


def files(value):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 64:
        raise RuntimeError("Repository setup must list at most 64 input files")
    for name in value:
        if not isinstance(name, str) or not name or any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise RuntimeError("Repository setup inputs must be relative file paths")
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or str(path) != name or name == ".":
            raise RuntimeError("Repository setup inputs must be relative file paths")
    if len(set(value)) != len(value):
        raise RuntimeError("Repository setup inputs must not repeat")
    return value.copy()


def environment(value, root, *, reserved=()):
    value = {} if value is None else value
    if not isinstance(value, dict) or len(value) > 64:
        raise RuntimeError("Repository environment must be a non-secret settings object")
    result = {}
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", key)
            or key in RESERVED
            or key in reserved
            or key.startswith(RESERVED_PREFIXES)
        ):
            raise RuntimeError("Repository environment cannot replace managed worker settings")
        if not isinstance(item, str) or len(item) > 4096 or any(c in item for c in "\0\r\n"):
            raise RuntimeError("Repository environment values must be single-line strings")
        item = item.replace("{root}", str(root))
        result[key] = os.path.expanduser(item) if item == "~" or item.startswith("~/") else item
    if len(json.dumps(result).encode()) > 32768:
        raise RuntimeError("Repository environment exceeds the 32 KiB transport limit")
    return result


def materialize(repo, revision, inputs, destination, env):
    """Read regular Git blobs without checking out or executing the working tree."""
    total = 0
    for name in files(inputs):
        try:
            metadata = subprocess.run(
                ["git", "-C", str(repo), "ls-tree", "-lz", revision, "--", ":(literal)" + name],
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            ).stdout
            mode, kind, digest, size = metadata.split("\t", 1)[0].split()
            size = int(size)
            total += size
            if (
                mode not in ("100644", "100755")
                or kind != "blob"
                or not re.fullmatch(r"[a-f0-9]{40,64}", digest)
                or not 0 <= size <= 16 * 1024 * 1024
                or total > 64 * 1024 * 1024
            ):
                raise ValueError("Invalid preparation blob")
            content = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "blob", digest],
                env=env,
                check=True,
                capture_output=True,
                timeout=30,
            ).stdout
            if len(content) != size:
                raise ValueError("Incomplete preparation blob")
        except (ValueError, subprocess.SubprocessError, OSError):
            raise RuntimeError(
                f"Cannot read regular repository preparation input: {name}"
            ) from None
        target = Path(destination) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(0o755 if mode == "100755" else 0o644)


def execute(helper, directory, env, *, timeout=600):
    process = subprocess.Popen(
        [sys.executable, supervisor.__file__, str(os.getpid()), json.dumps([str(helper)])],
        cwd=directory,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        output, _ = process.communicate(timeout=timeout)
    except BaseException as error:
        if process.poll() is None:
            process.terminate()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if isinstance(error, subprocess.TimeoutExpired):
            raise RuntimeError("Repository preparation timed out") from None
        raise
    if process.returncode:
        raise RuntimeError(f"Repository preparation failed: {output[-4000:]}")
