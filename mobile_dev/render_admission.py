"""Fail-closed local admission for Macs shared with a rendering service."""

import dataclasses
import json
import math
import os
import re
import stat
import time
from pathlib import Path

import psutil


@dataclasses.dataclass(frozen=True)
class Policy:
    activity_file: str | None
    max_age_seconds: int = 10
    min_available_memory_gib: int = 4

    def __post_init__(self):
        if (
            (
                self.activity_file is not None
                and (
                    not isinstance(self.activity_file, str)
                    or not Path(self.activity_file).expanduser().is_absolute()
                    or Path(self.activity_file).name != "render-activity.json"
                )
            )
            or type(self.max_age_seconds) is not int
            or not 3 <= self.max_age_seconds <= 60
            or type(self.min_available_memory_gib) is not int
            or not 0 <= self.min_available_memory_gib <= 128
        ):
            raise ValueError(
                "Configure an absolute render activity file, freshness and memory limits"
            )

    @classmethod
    def from_env(cls):
        try:
            if "MOBILE_DEV_RENDER_ACTIVITY_FILE" not in os.environ:
                raise ValueError()
            return cls(
                os.environ["MOBILE_DEV_RENDER_ACTIVITY_FILE"] or None,
                int(os.environ.get("MOBILE_DEV_RENDER_MAX_AGE_SECONDS", "10")),
                int(os.environ.get("MOBILE_DEV_MIN_AVAILABLE_MEMORY_GIB", "4")),
            )
        except ValueError:
            raise RuntimeError("Configure shared-Mac rendering admission") from None

    def environment(self):
        return {
            "MOBILE_DEV_RENDER_ACTIVITY_FILE": str(Path(self.activity_file).expanduser())
            if self.activity_file is not None
            else "",
            "MOBILE_DEV_RENDER_MAX_AGE_SECONDS": str(self.max_age_seconds),
            "MOBILE_DEV_MIN_AVAILABLE_MEMORY_GIB": str(self.min_available_memory_gib),
        }


def check(policy):
    """Return a bounded reason, never user data or an exception containing file contents."""
    try:
        if psutil.virtual_memory().available < policy.min_available_memory_gib * 1024**3:
            return "memory_pressure"
        if policy.activity_file is None:
            return "ready"
        descriptor = os.open(
            Path(policy.activity_file).expanduser(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
        with os.fdopen(descriptor, "r") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
                or info.st_size > 4096
            ):
                return "render_signal_invalid"
            data = json.loads(stream.read(4097))
        if (
            not isinstance(data, dict)
            or data.get("kind") != "render-activity"
            or type(data.get("version")) is not int
            or data["version"] != 1
            or not isinstance(data.get("writer"), str)
            or not re.fullmatch(r"[a-f0-9]{32}", data["writer"])
            or type(data.get("pid")) is not int
            or data["pid"] <= 0
            or type(data.get("at")) not in (int, float)
            or not math.isfinite(data["at"])
            or type(data.get("ready")) is not bool
            or type(data.get("active")) is not int
            or data["active"] < 0
            or type(data.get("capacity")) is not int
            or not 1 <= data["capacity"] <= 256
            or data["active"] > data["capacity"]
            or type(data.get("pending_uploads")) is not int
            or not 0 <= data["pending_uploads"] < 2**31
        ):
            return "render_signal_invalid"
        if not 0 <= time.time() - data["at"] <= policy.max_age_seconds:
            return "render_signal_stale"
        os.kill(data["pid"], 0)
        if not data["ready"]:
            return "render_service_not_ready"
        if data["active"] or data["pending_uploads"]:
            return "rendering_busy"
        return "ready"
    except FileNotFoundError:
        return "render_signal_missing"
    except ProcessLookupError:
        return "render_service_stopped"
    except (OSError, ValueError, TypeError, OverflowError):
        return "render_signal_invalid"
