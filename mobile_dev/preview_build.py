"""Retain an immutable simulator app independently of worktrees and build caches."""

import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import stat
import tempfile
from pathlib import Path


def checksum(app):
    digest = hashlib.sha256()
    total = 0
    for path in sorted(app.rglob("*")):
        relative = path.relative_to(app).as_posix()
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            if not path.resolve().is_relative_to(app.resolve()):
                raise ValueError("Preview app contains an external symlink")
            record = (relative, stat.S_IMODE(info.st_mode), "link", os.readlink(path))
        elif stat.S_ISREG(info.st_mode):
            total += info.st_size
            if total > 4 * 1024**3:
                raise ValueError("Preview build exceeds 4 GiB")
            with path.open("rb") as stream:
                value = hashlib.file_digest(stream, "sha256").hexdigest()
            record = (relative, stat.S_IMODE(info.st_mode), "file", value)
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("Unsupported preview app entry")
        else:
            record = (relative, stat.S_IMODE(info.st_mode), "directory", "")
        digest.update(json.dumps(record, separators=(",", ":")).encode() + b"\0")
    return digest.hexdigest()


def save(root, session, app, *, revision, runtime, device_type, source_dirty=False):
    app = Path(app)
    if app.is_symlink() or not app.is_dir() or app.suffix != ".app":
        raise ValueError("Installed simulator app required")
    with (app / "Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    bundle = info.get("CFBundleIdentifier", "")
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,255}", bundle) or "iPhoneSimulator" not in info.get(
        "CFBundleSupportedPlatforms", []
    ):
        raise ValueError("Simulator bundle identity required")
    if not re.fullmatch(r"[a-f0-9]{40,64}", revision):
        raise ValueError("Committed revision required")
    parent = root / "preview-builds" / session
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = Path(tempfile.mkdtemp(prefix="build-", dir=parent))
    try:
        copied = temporary / "App.app"
        before = checksum(app)
        shutil.copytree(app, copied, symlinks=True)
        if checksum(copied) != before or checksum(app) != before:
            raise ValueError("Preview build changed while saving")
        metadata = dict(
            revision=revision,
            source_dirty=source_dirty,
            verification="not_verified",
            bundle_id=bundle,
            runtime=runtime,
            device_type=device_type,
            architecture=platform.machine(),
            minimum_os=info.get("MinimumOSVersion", ""),
            sha256=before,
            path=str(copied.relative_to(root)),
        )
        (temporary / "manifest.json").write_text(json.dumps(metadata))
        return metadata
    except BaseException:
        shutil.rmtree(temporary)
        raise


def prune(root, session, metadata):
    """Remove superseded snapshots after the retained build metadata is committed."""
    if not re.fullmatch(r"[a-f0-9]{32}", session):
        raise ValueError("Invalid preview session")
    root = root.resolve()
    parent = root / "preview-builds" / session
    app = root / metadata["path"]
    current = app.parent
    if (
        parent.resolve() != parent
        or current.parent != parent
        or not current.name.startswith("build-")
        or current.is_symlink()
        or app.name != "App.app"
        or not app.is_dir()
        or app.is_symlink()
    ):
        raise ValueError("Preview build path is outside its session or unavailable")
    for directory in parent.glob("build-*"):
        if directory != current and directory.is_dir() and not directory.is_symlink():
            shutil.rmtree(directory)


def load(root, session, metadata, *, runtime, device_type):
    app = root / metadata["path"]
    parent = root / "preview-builds" / session
    if not app.resolve().is_relative_to(parent.resolve()) or app.is_symlink():
        raise ValueError("Preview build path is outside its session")
    if any(
        metadata.get(key) != value
        for key, value in (
            ("runtime", runtime),
            ("device_type", device_type),
            ("architecture", platform.machine()),
        )
    ):
        raise ValueError("Saved preview is incompatible with this Mac")
    if checksum(app) != metadata.get("sha256"):
        raise ValueError("Saved preview checksum mismatch")
    return app
