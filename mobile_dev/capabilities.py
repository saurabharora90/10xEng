"""Exact capability labels for trusted worker discovery and job assignment."""

import json
import os
import platform
import re
import shutil
import sys

from mobile_dev.execution import CommandTimeout

PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.:+-]{0,119}"


def normalize(values):
    if not isinstance(values, (list, tuple)) or len(values) > 64:
        raise ValueError("Capabilities must be a list of at most 64 labels")
    if any(not isinstance(value, str) or not re.fullmatch(PATTERN, value) for value in values):
        raise ValueError("Invalid capability label")
    return sorted(set(values))


async def discover(worker):
    labels = [f"platform:{sys.platform}", f"arch:{platform.machine()}"]
    if os.cpu_count():
        labels.append(f"cpu-cores:{os.cpu_count()}")
    agent = "claude"
    if shutil.which(agent):
        try:
            output = await worker.command([agent, "--version"], timeout=30)
            if output.strip():
                labels.append(f"agent:{agent}")
                version = re.search(r"\b([0-9]+\.[0-9]+\.[0-9]+)\b", output)
                if version:
                    labels.append(f"agent-version:{agent}:{version[1]}")
        except (RuntimeError, OSError, CommandTimeout):
            pass
    if sys.platform == "darwin":
        os_version = platform.mac_ver()[0]
        if os_version:
            labels.append("os:macos:" + os_version)
        try:
            memory = int(await worker.command(["sysctl", "-n", "hw.memsize"], timeout=10))
            if memory > 0:
                labels.append(f"memory-gib:{memory // 1024**3}")
        except (RuntimeError, OSError, ValueError, CommandTimeout):
            pass
        try:
            version = await worker.command(["xcodebuild", "-version"], timeout=30)
            sdk = await worker.command(
                ["xcrun", "--sdk", "iphonesimulator", "--show-sdk-version"], timeout=30
            )
            runtimes = json.loads(
                await worker.command(["xcrun", "simctl", "list", "runtimes", "--json"], timeout=30)
            )
            xcode = re.search(r"^Xcode ([0-9.]+)$", version, re.MULTILINE)
            if xcode and re.fullmatch(r"[0-9.]+", sdk.strip()):
                labels += [f"xcode:{xcode[1]}", f"sdk:iphonesimulator:{sdk.strip()}"]
                runtime = getattr(worker.args, "runtime", "")
                if any(
                    isinstance(r, dict)
                    and r.get("identifier") == runtime
                    and r.get("isAvailable") is True
                    for r in runtimes["runtimes"]
                ):
                    labels += ["simulator:ios", "runtime:" + runtime]
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, CommandTimeout):
            pass
    return normalize(labels)
