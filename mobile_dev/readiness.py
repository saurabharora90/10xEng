"""Observable setup checks, including native input/audio under a GUI LaunchAgent.

Native checks use a dedicated simulator and a bundled test app to verify input, video and audio.
"""

import argparse
import ctypes
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from mobile_dev import cloud_read, private_files

FIXTURE_BUNDLE = "dev.bongballe.10xEng.readiness"
CHECKS = ("build", "launch", "video", "touch", "keyboard", "audio")


def configuration(value):
    """Optionally verify an administrator-selected cloud object; no repository commands."""
    if value is None:
        return {}
    if not isinstance(value, dict) or set(value) - {"artifact_uri"}:
        raise RuntimeError("Readiness accepts only an optional artifact_uri")
    uri = value.get("artifact_uri")
    if uri is not None and (not isinstance(uri, str) or not uri.startswith("gs://") or "\0" in uri):
        raise RuntimeError("Readiness artifact_uri must be a gs:// object URI")
    return value.copy()


def verify(bootstrap):
    """Build and exercise the generic native fixture, independent of repository setup."""
    config = configuration(bootstrap.profile.get("readiness"))
    root = bootstrap.root
    directory = root / "state/readiness"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    (directory / "verified.json").unlink(missing_ok=True)
    report = {}

    def progress(stage, message):
        print(message, flush=True)
        callback = getattr(bootstrap, "progress", None)
        if callback is not None:
            callback(stage, detail=message)

    if config.get("artifact_uri"):
        progress("artifact", "Checking the configured live, uncached cloud-object read")
        cloud_read.object_read(
            config["artifact_uri"],
            verify=True,
            request=lambda payload: bootstrap.client.request(
                "/worker/cloud/bootstrap-object",
                body={"worker": bootstrap.profile["worker"], **payload},
            ),
        )
        report["artifact"] = True
    name = "10XEng Setup " + uuid.uuid4().hex[:12]
    simulator = bootstrap.run(
        [
            "xcrun",
            "simctl",
            "create",
            name,
            bootstrap.profile["device_type"],
            bootstrap.profile["runtime"],
        ]
    )
    try:
        simulator = str(uuid.UUID(simulator.strip())).upper()
    except ValueError:
        raise RuntimeError("Simulator creation returned an invalid device identity") from None
    try:
        bootstrap.run(["xcrun", "simctl", "boot", simulator])
        bootstrap.run(["xcrun", "simctl", "bootstatus", simulator, "-b"], timeout=300)
        progress("build", "Building the bundled native readiness fixture")
        fixture = build_fixture(bootstrap, directory)
        report["build"] = True
        progress("launch", "Installing and launching the native readiness fixture")
        bootstrap.run(["xcrun", "simctl", "install", simulator, fixture])
        launched = bootstrap.run(["xcrun", "simctl", "launch", simulator, FIXTURE_BUNDLE])
        if not launched.strip().startswith(FIXTURE_BUNDLE + ": "):
            raise RuntimeError("Native readiness fixture launch was not confirmed")
        report["launch"] = True
        progress(
            "native",
            "Checking video, touch, keyboard and audible simulator capture. "
            "Approve requested Accessibility/System Audio Recording access; the installer will wait.",
        )
        container = bootstrap.run(
            ["xcrun", "simctl", "get_app_container", simulator, FIXTURE_BUNDLE, "data"]
        ).strip()
        native = managed_native(bootstrap, simulator, name, container, directory)
        for key in ("video", "touch", "keyboard", "audio"):
            if native.get(key) is not True:
                raise RuntimeError(f"Native readiness did not verify {key}")
            report[key] = True
        private_files.save_private(directory / "verified.json", json.dumps(report), replace=True)
        return report
    finally:
        # Only touch the simulator created by this invocation, never session simulators.
        subprocess.run(
            ["xcrun", "simctl", "shutdown", simulator],
            env=bootstrap.env,
            capture_output=True,
            timeout=30,
            check=False,
        )
        subprocess.run(
            ["xcrun", "simctl", "delete", simulator],
            env=bootstrap.env,
            capture_output=True,
            timeout=30,
            check=False,
        )


def build_fixture(bootstrap, directory):
    native = bootstrap.release / "native"
    app = directory / "Readiness.app"
    app.mkdir(exist_ok=True)
    shutil.copyfile(native / "readiness-app-info.plist", app / "Info.plist")
    sdk = bootstrap.run(["xcrun", "--sdk", "iphonesimulator", "--show-sdk-path"])
    bootstrap.run(
        [
            "xcrun",
            "swiftc",
            "-O",
            "-parse-as-library",
            "-swift-version",
            "5",
            "-module-name",
            "MobileDevReadiness",
            "-sdk",
            sdk.strip(),
            "-target",
            platform.machine() + "-apple-ios18.0-simulator",
            "-module-cache-path",
            directory / "module-cache",
            native / "readiness-app.swift",
            "-o",
            app / "Readiness",
        ],
        timeout=300,
    )
    bootstrap.run(["codesign", "--force", "--sign", "-", app])
    return app


def managed_native(bootstrap, simulator, name, container, directory):
    """Use the same Python executable and GUI launch context as the installed worker."""
    label = (
        "dev.bongballe.10xEng.readiness."
        + hashlib.sha256(str(bootstrap.root).encode()).hexdigest()[:16]
    )
    plist = directory / "native-check.plist"
    result = directory / "native-result.json"
    domain = f"gui/{os.getuid()}"
    service = domain + "/" + label
    previous = retire_native_service(bootstrap, plist, service)
    if previous is not None and previous[7] != simulator:
        for action in ("shutdown", "delete"):
            subprocess.run(
                ["xcrun", "simctl", action, previous[7]],
                env=bootstrap.env,
                capture_output=True,
                timeout=30,
                check=False,
            )
    result.unlink(missing_ok=True)
    # No worker/coordinator credential is needed by a device-local fixture check.
    environment = {
        key: value
        for key, value in bootstrap.env.items()
        if key in ("PATH", "HOME", "DEVELOPER_DIR", "TMPDIR", "LANG")
    }
    data = {
        "Label": label,
        "ProgramArguments": [
            str(bootstrap.release / ".venv/bin/python"),
            "-m",
            "mobile_dev.readiness",
            "native",
            "--release",
            str(bootstrap.release),
            "--simulator",
            simulator,
            "--name",
            name,
            "--container",
            container,
            "--result",
            str(result),
        ],
        "WorkingDirectory": str(bootstrap.release),
        "EnvironmentVariables": environment,
        "RunAtLoad": True,
        "ProcessType": "Interactive",
        "LimitLoadToSessionType": "Aqua",
        "StandardOutPath": str(directory / "native-check.log"),
        "StandardErrorPath": str(directory / "native-check.log"),
    }
    private_files.save_private(plist, plistlib.dumps(data).decode(), replace=True)
    try:
        bootstrap.run(["launchctl", "bootstrap", domain, plist])
        # Covers first-run Accessibility approval, window activation, and all JS stage deadlines.
        end = time.monotonic() + 900
        while time.monotonic() < end:
            if result.exists():
                report = json.loads(private_files.read_private(result))
                if report.get("ok") is not True:
                    raise RuntimeError(
                        "Native setup check failed: " + report.get("error", "unknown error")
                    )
                return report
            time.sleep(1)
        raise RuntimeError(
            "Native setup checks timed out; inspect state/readiness/native-check.log"
        )
    finally:
        retire_native_service(bootstrap, plist, service)


def retire_native_service(bootstrap, plist, service):
    def loaded():
        state = subprocess.run(
            ["launchctl", "print", service],
            env=bootstrap.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return state.stdout if state.returncode == 0 else None

    output = loaded()
    if output is None:
        return None
    try:
        record = plistlib.loads(private_files.read_private(plist).encode())
        arguments = record["ProgramArguments"]
        program = Path(arguments[0])
        relative = program.relative_to(bootstrap.root / "releases")
        source = re.search(r"^\s*path = (.+)$", output, re.MULTILINE)
        executable = re.search(r"^\s*program = (.+)$", output, re.MULTILINE)
        printed = re.search(r"^\s*arguments = \{\n(.*?)^\s*\}", output, re.MULTILINE | re.DOTALL)
        if (
            len(relative.parts) != 4
            or relative.parts[1:] != (".venv", "bin", "python")
            or arguments[1:4] != ["-m", "mobile_dev.readiness", "native"]
            or len(arguments) != 14
            or arguments[4::2] != ["--release", "--simulator", "--name", "--container", "--result"]
            or arguments[5] != str(program.parents[2])
            or str(uuid.UUID(arguments[7])).upper() != arguments[7]
            or not arguments[9].startswith("10XEng Setup ")
            or arguments[13] != str(plist.parent / "native-result.json")
            or record["Label"] != service.rsplit("/", 1)[1]
            or record.get("WorkingDirectory") != arguments[5]
            or source is None
            or source[1] != str(plist)
            or executable is None
            or executable[1] != str(program)
            or printed is None
            or [line.strip() for line in printed[1].splitlines() if line.strip()] != arguments
        ):
            raise ValueError()
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        plistlib.InvalidFileException,
    ):
        raise RuntimeError("Readiness LaunchAgent label belongs to another installation") from None
    subprocess.run(
        ["launchctl", "bootout", service],
        env=bootstrap.env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    deadline = time.monotonic() + 30
    while loaded() is not None:
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "Previous readiness LaunchAgent is still stopping; retry installation"
            )
        time.sleep(0.5)
    return arguments


def native_check(args):
    """Entry point called only in the temporary GUI LaunchAgent, never via Terminal."""
    os.umask(0o077)
    native = args.release / "native"
    try:
        version = subprocess.run(
            ["xcodebuild", "-version"], check=True, capture_output=True, text=True, timeout=30
        ).stdout.splitlines()[0]
        if int(version.split()[1].split(".")[0]) >= 27:
            permission = ctypes.CDLL(str(native / ".build/permission-check.dylib"))
            permission.mobile_dev_accessibility_allowed.restype = ctypes.c_int32
            if not permission.mobile_dev_accessibility_allowed():
                permission.mobile_dev_request_accessibility()
                subprocess.run(
                    [
                        "open",
                        "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
                    ],
                    check=True,
                    timeout=30,
                )
            deadline = time.monotonic() + 300
            while not permission.mobile_dev_accessibility_allowed():
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        "Accessibility approval was not granted to the managed worker"
                    )
                time.sleep(1)
            hub = Path(os.environ["DEVELOPER_DIR"]).parent / "Applications/DeviceHub.app"
            # Device Hub's device URL is also used by WebKit's simulator launcher.
            subprocess.run(
                ["open", "-a", str(hub), "devices://device/open?id=" + args.simulator],
                check=True,
                timeout=30,
            )
            permission.mobile_dev_focus_device.argtypes = [ctypes.c_char_p]
            deadline = time.monotonic() + 30
            while not permission.mobile_dev_focus_device(args.name.encode()):
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        "Open the setup simulator in Device Hub; its window could not be focused"
                    )
                time.sleep(1)
        command = [
            "node",
            str(native / "readiness.cjs"),
            args.simulator,
            str(args.container / "Documents/readiness.json"),
            str(args.result),
        ]
        # Three 30-second video/input checks, startup, and a five-minute audio consent window.
        subprocess.run(command, check=True, timeout=420)
    except Exception as error:
        # Keep an existing detailed native report if the JS test already wrote one.
        if not args.result.exists():
            private_files.save_private(args.result, json.dumps({"ok": False, "error": str(error)}))
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["native"])
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--simulator", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--container", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    native_check(args)


if __name__ == "__main__":
    main()
