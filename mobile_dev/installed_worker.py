"""Launch the current worker release without placing secrets in its launchd plist."""

import argparse
import json
import logging
import os
import pwd
import subprocess
import uuid
from pathlib import Path

from mobile_dev import repository_config, runtime_logs, skills, storage
from mobile_dev.bootstrap import runtime_environment
from mobile_dev.private_files import read_private


def login_shell_path():
    """Read only PATH from the Mac user's interactive login shell, once at startup."""
    account = pwd.getpwuid(os.getuid())
    marker = "mobile-dev-path-" + uuid.uuid4().hex
    try:
        result = subprocess.run(
            [account.pw_shell, "-ilc", f"printf '\\n{marker}%s\\n' \"$PATH\""],
            cwd=account.pw_dir,
            env={
                "HOME": account.pw_dir,
                "USER": account.pw_name,
                "LOGNAME": account.pw_name,
                "SHELL": account.pw_shell,
                "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "LANG": "en_US.UTF-8",
                "TERM": "dumb",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
            check=True,
        )
        for line in result.stdout.splitlines():
            if line.startswith(marker):
                value = line[len(marker) :]
                if value and "\0" not in value:
                    return value
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    logging.getLogger(__name__).warning("Could not read login shell PATH; using worker defaults")
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    root = args.root.resolve()
    runtime_logs.redirect(root / "logs")
    release = (root / "current").resolve(strict=True)
    if release.parent != root / "releases":
        raise RuntimeError("Current worker release is outside its installation")
    record = json.loads(read_private(release / "installation.json"))
    profile = record["profile"]
    environment = runtime_environment(
        root, release, profile, record["uv"], record["manifest"], shell_path=login_shell_path()
    )
    environment["PYTHONUNBUFFERED"] = "1"
    python = release / ".venv/bin/python"
    command = [
        str(python),
        "-m",
        "mobile_dev.worker",
        "--repo",
        str(repository_config.load().checkout_path(root)),
        "--bootstrap",
        "--server",
        profile["server"],
        "--worker",
        profile["worker"],
        "--state",
        str(root / "state"),
        "--ref",
        profile["source_ref"],
        "--build-and-audit-skill",
        profile["build_and_audit_skill"],
        "--skills-directory",
        str(skills.directory_path(profile.get("skills_directory"))),
        "--runtime",
        profile["runtime"],
        "--device-type",
        profile["device_type"],
        "--max-active-sessions",
        str(profile.get("max_active_sessions", 1)),
    ]
    for name in skills.required_names(profile.get("required_skills")):
        command.extend(["--required-skill", name])
    for key, default in storage.DEFAULTS.items():
        command.extend(["--" + key.replace("_", "-"), str(profile.get(key, default))])
    os.chdir(release)
    os.execve(python, command, environment)


if __name__ == "__main__":
    main()
