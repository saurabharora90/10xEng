"""Fetch the configured source repository using a fresh coordinator-issued read token."""

import argparse
import contextlib
import datetime
import ipaddress
import os
import re
import stat
import subprocess
import tempfile
import urllib.parse
from pathlib import Path

import httpx

from mobile_dev import repository_config, worker_credentials


class GitAccessError(Exception):
    """A credential-safe bootstrap failure."""


def validate_server(server):
    url = urllib.parse.urlsplit(server)
    try:
        loopback = (
            url.hostname == "localhost" or ipaddress.ip_address(url.hostname or "").is_loopback
        )
    except ValueError:
        loopback = False
    if (
        not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or url.path not in ("", "/")
        or (url.scheme != "https" and not (url.scheme == "http" and loopback))
    ):
        raise GitAccessError("Coordinator must be HTTPS, or HTTP on a loopback address")
    return server.rstrip("/")


def sync_repository(repo, server, *, transport=None):
    """Clone once, then fetch the configured base without resetting local branches or session worktrees."""
    config = repository_config.load()
    server = validate_server(server)
    try:
        with httpx.Client(
            timeout=20,
            transport=transport,
            trust_env=False,
            auth=worker_credentials.from_env(),
        ) as client:
            response = client.post(
                server + "/worker/github-token",
                headers=(
                    {"X-Mobile-Dev-Worker": os.environ["MOBILE_DEV_WORKER_NAME"]}
                    if os.environ.get("MOBILE_DEV_WORKER_NAME")
                    else {}
                ),
            )
        if response.status_code != 200:
            raise GitAccessError(
                f"Coordinator token request rejected (HTTP {response.status_code})"
            )
        body = response.json()
        token = body["token"]
        expiry = datetime.datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
        if (
            body["repository"] != config.repository
            or not isinstance(token, str)
            or not re.fullmatch(r"[A-Za-z0-9._~+/-]+={0,2}", token)
            or expiry.tzinfo is None
            or expiry <= datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=60)
        ):
            raise ValueError("Invalid credential response")
    except httpx.HTTPError:
        raise GitAccessError("Coordinator is unavailable; source was not modified") from None
    except (KeyError, ValueError, TypeError, AttributeError):
        raise GitAccessError("Coordinator returned an invalid source credential") from None

    destination = Path(repo).expanduser().resolve()
    if destination.exists() and not (destination / ".git").is_dir():
        raise GitAccessError("Source destination exists but is not a standalone Git clone")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        with authenticated_git("") as local:
            if local("-C", destination, "remote", "get-url", "origin") != config.remote:
                raise GitAccessError("Existing clone origin does not match the allowed repository")
            common = common_directory(local, destination)
            known = local(
                "-C",
                destination,
                "for-each-ref",
                "--format=%(objectname)",
                f"refs/remotes/{config.tracking_ref}",
            )
            if not known:
                known = local("-C", destination, "rev-parse", "--verify", "HEAD^{commit}")
            if not re.fullmatch(r"[a-f0-9]{40}", known):
                raise GitAccessError("Source tracking ref did not resolve to a commit")
            with transport_repository(token, common) as remote:
                # Advertise the existing tip so a warm fetch does not request the
                # whole history just because its transport refs are temporary.
                remote("update-ref", f"refs/remotes/{config.tracking_ref}", known)
                remote(
                    "fetch",
                    "--no-auto-gc",
                    "--no-tags",
                    config.remote,
                    f"+refs/heads/{config.base_branch}:refs/remotes/{config.tracking_ref}",
                )
                head = remote(
                    "rev-parse", "--verify", f"refs/remotes/{config.tracking_ref}^{{commit}}"
                )
            if not re.fullmatch(r"[a-f0-9]{40}", head):
                raise GitAccessError("Fetched base branch did not resolve to a commit")
            local("-C", destination, "update-ref", f"refs/remotes/{config.tracking_ref}", head)
    else:
        with authenticated_git(token) as git:
            # A temporary sibling avoids mistaking an interrupted clone for a usable checkout.
            with tempfile.TemporaryDirectory(
                prefix=".mobile-dev-clone-", dir=destination.parent
            ) as stage:
                staged = Path(stage) / "source"
                git(
                    "clone",
                    "--template=",
                    "--depth",
                    "1",
                    "--single-branch",
                    "--branch",
                    config.base_branch,
                    config.remote,
                    staged,
                )
                staged.rename(destination)
    return {"repository": config.repository, "path": str(destination), "ready": True}


def common_directory(git, repo):
    """Inspect source metadata without giving that Git process a credential."""
    if git("-C", repo, "rev-parse", "--show-object-format") != "sha1":
        raise GitAccessError("Only the fixed repository's SHA-1 object format is supported")
    value = git("-C", repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = Path(value).resolve()
    objects = common / "objects"
    if not objects.is_dir() or objects.is_symlink() or (common / "shallow").is_symlink():
        raise GitAccessError("Source object storage is unavailable or unsafe")
    return common


@contextlib.contextmanager
def transport_repository(token, common):
    """Use source objects/shallow data, never its config, hooks, remotes or refs."""
    with tempfile.TemporaryDirectory(prefix="mobile-dev-transport-") as directory:
        repository = Path(directory) / "repository.git"
        with authenticated_git(token) as git:
            git("init", "--bare", "--template=", repository)
            shallow = read_shallow(common)
            if shallow is not None:
                (repository / "shallow").write_bytes(shallow)

            def remote(*args):
                return git(
                    "--git-dir",
                    repository,
                    *args,
                    object_directory=common / "objects",
                )

            yield remote
            if read_shallow(repository) != shallow or read_shallow(common) != shallow:
                raise GitAccessError(
                    "Shallow boundaries changed during transport; preserve source and retry after maintenance"
                )


def read_shallow(repository):
    """Copy only bounded Git object names, never arbitrary linked or special files."""
    try:
        descriptor = os.open(repository / "shallow", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise GitAccessError("Shallow repository metadata is unavailable") from None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4 * 1024 * 1024:
            raise GitAccessError("Shallow repository metadata is unsafe")
        data = stream.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024 or any(
        not re.fullmatch(rb"[a-f0-9]{40}", line) for line in data.splitlines()
    ):
        raise GitAccessError("Shallow repository metadata is invalid")
    return data or None


@contextlib.contextmanager
def authenticated_git(token):
    with tempfile.TemporaryDirectory(prefix="mobile-dev-git-") as directory:
        askpass = Path(directory) / "askpass"
        askpass.write_text(
            """#!/bin/sh
case "$1" in
"Username for 'https://github.com': ") printf '%s\\n' x-access-token ;;
"Password for 'https://x-access-token@github.com': ") printf '%s\\n' "$MOBILE_DEV_GIT_TOKEN" ;;
*) exit 1 ;;
esac
"""
        )
        askpass.chmod(0o700)
        # Do not forward worker/model/SDK credentials or arbitrary Git environment.
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            in (
                "PATH",
                "USER",
                "LOGNAME",
                "SYSTEMROOT",
                "TMPDIR",
                "TMP",
                "TEMP",
                "LANG",
                "LC_ALL",
                "LC_CTYPE",
                "SSL_CERT_FILE",
                "SSL_CERT_DIR",
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "NO_PROXY",
                "http_proxy",
                "https_proxy",
                "all_proxy",
                "no_proxy",
            )
        }
        env.update(
            HOME=directory,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CEILING_DIRECTORIES=str(Path(directory).resolve()),
            GIT_TERMINAL_PROMPT="0",
            GIT_ASKPASS=str(askpass),
            MOBILE_DEV_GIT_TOKEN=token,
        )

        def git(*args, object_directory=None):
            child_env = dict(env)
            if object_directory is not None:
                child_env["GIT_OBJECT_DIRECTORY"] = str(object_directory)
            try:
                result = subprocess.run(
                    [
                        "git",
                        "--no-pager",
                        "-c",
                        "credential.helper=",
                        "-c",
                        "credential.useHttpPath=false",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "-c",
                        "core.fsmonitor=false",
                        "-c",
                        "gc.auto=0",
                        "-c",
                        "protocol.allow=never",
                        "-c",
                        "protocol.https.allow=always",
                        "-c",
                        "http.sslVerify=true",
                        "-c",
                        "http.followRedirects=false",
                        *map(str, args),
                    ],
                    cwd=directory,
                    env=child_env,
                    capture_output=True,
                    text=True,
                    timeout=900,
                )
            except (OSError, subprocess.TimeoutExpired):
                raise GitAccessError("Git source operation failed or timed out") from None
            if result.returncode:
                # Git may quote server errors; do not pass arbitrary output into job logs.
                raise GitAccessError(f"Git source operation failed (exit {result.returncode})")
            return result.stdout.strip()

        yield git


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--server", required=True)
    args = parser.parse_args()
    try:
        result = sync_repository(args.repo, args.server)
    except GitAccessError as error:
        raise SystemExit(str(error)) from None
    print(f"Git operation ready: {result['repository']}")


if __name__ == "__main__":
    main()
